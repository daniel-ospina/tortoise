"""Tests for tortoise/backup_sweep.py — the per-team knowledge-graph sweep."""

from __future__ import annotations  # noqa: I001

import json
import hashlib
import os
import tempfile
from datetime import datetime, timedelta, UTC

from tests._freshness import fresh_iso

import pytest

import tortoise.backup_sweep as backup_sweep

from tortoise.backup_config import BackupConfig
from tortoise.backup_sweep import (
    OPS_STATE_KEY,
    _backup_id_from_object_key,
    _check_per_label_drift,
    _drop_purged_graphs_from_ops_state,
    _explain_repair_stamped_breaches,
    _graph_state_key,
    _noop_ops_state_write,
    _pins_key,
    _stamp_purged,
    _write_flat_index_filtered,
    pin_backup_id,
    read_pinned_backup_ids,
    read_purge_flat_ghosts,
    resolve_active_graph,
    enumerate_eligible_orgs,
    enumerate_orgs,
    enumerate_org_tombstones,
    list_drill_candidates,
    read_graph_state,
    read_ops_state,
    read_org_state,
    run_backup_sweep,
    run_graph_purge,
    org_graph_name,
)
from tortoise.onboarding.state import (
    count_stamped_repairs,
    remove_decide_completed_edge,
)
from tortoise.backup_ledger import BACKUP_OBJECT_SUFFIXES, verify_ledger
from tortoise.hosted_backup import MemoryStorage, list_backups, source_dialect
from tests._embedded import _wipe_or as wipe  # noqa: E402, RUF100
from tortoise.projection import FalkorProjection

# ── Epic #1647 Task 2 Step 6b (cycle-2 P0-1a): per-test config seam ────────
# The backup fixtures seed non-test-prefixed graphs (registry_control_plane,
# team_*) on the SHARED projection, relying on per-test wipe() (all-graphs)
# to clear them. On the docker lane _wipe_or → wipe_server SKIPS non-test_
# graphs by design (fail-closed) — the seeded nodes would survive into later
# tests (order-dependent breaks). The seam routes every registry/team graph
# name through guard-passing per-session-unique test_* names under a URI;
# the embedded lane keeps the historical literals byte-for-byte (P1
# zero-change). test_team_graph_name_reads_from_teams keeps real-function
# semantics: its registry-branch assert (org_graph_name(reg, "team_x") ==
# "team_team_x") is deterministic org_{id} — lane-independent — and its
# supabase-branch assert follows the SEAMED row (_BETA_GRAPH), so the row
# literal is replaced by the constant (a literal would leak a non-test graph
# on the server).
from tortoise.config import is_db_uri as _is_db_uri_seam

_DOCKER_LANE = _is_db_uri_seam(os.environ.get("TORTOISE_DB_URI"))
_REGISTRY_GRAPH = (f"test_registry_{os.urandom(4).hex()}" if _DOCKER_LANE
                   else "registry_control_plane")
_TEAM_SEAM_HEX = os.urandom(4).hex() if _DOCKER_LANE else None
# Supabase-mode graphs: the teams ROW names the graph (the sweep reads
# teams.graph_name). The rows + seeds + manifest asserts all route through
# these constants so the docker lane never mints a non-test graph (a literal
# team_myapp/team_beta would leak across runs — non-test-prefixed graphs are
# never wiped).
_MYAPP_GRAPH = (f"test_myapp_{os.urandom(4).hex()}_tortoise" if _DOCKER_LANE
                else "team_myapp")
_BETA_GRAPH = (f"test_beta_{os.urandom(4).hex()}_tortoise" if _DOCKER_LANE
               else "team_beta")
_GAMMA_GRAPH = (f"test_gamma_{os.urandom(4).hex()}_tortoise" if _DOCKER_LANE
                else "team_gamma")
_GHOST_GRAPH = (f"test_ghostapp_{os.urandom(4).hex()}_tortoise" if _DOCKER_LANE
                else "team_ghost_app")


def _team_graph(org_id: str) -> str:
    """Seam-resolved registry-mode team graph name: org_{id} → a guard-
    passing per-team test_* name under URI; historical org_{id} embedded."""
    if _DOCKER_LANE:
        return f"test_org_{org_id}_{_TEAM_SEAM_HEX}_tortoise"
    return f"org_{org_id}"


@pytest.fixture(autouse=True)
def _route_sweep_team_graph_consumption(monkeypatch, request):
    """Cycle-3 P1-1 / cycle-4 P1-5: route registry-mode CONSUMPTION file-
    wide — run_backup_sweep's internal org_graph_name (backup_sweep.py:514)
    resolves via the module globals, so patching tortoise.backup_sweep's
    attribute routes every registry-mode dump to the seam names (seed and
    consumption agree). FUNCTION-scoped so request.node.name is the TEST
    function (cycle-5 P1-3: a module-scoped autouse's node is the Module and
    the exemption below can never fire). URI-gated: on the embedded lane the
    REAL function stays (seeds + asserts stay real). Exemption: the one test
    that exercises the REAL function's registry branch keeps it — the real
    function is deterministic (org_{id}) so its L745 assert
    (org_graph_name(reg, "team_x") == "team_team_x") holds on both lanes.
    The file's own direct imports of org_graph_name are unaffected by the
    module-attr patch (import-time binding), so the real-function tests
    (test_team_graph_name_reads_from_teams, ..._supabase_fail_closed) keep
    real semantics without extra exemptions.
    """
    if not _DOCKER_LANE:
        return
    if request.node.name == "test_team_graph_name_reads_from_teams":
        return
    import tortoise.backup_sweep as bs
    from tortoise.hosted_backup import _is_supabase_source
    _real_team_graph_name = bs.org_graph_name

    def _seam_team_graph_name(source, org_id):
        # Supabase-mode consumption reads graph_name from the teams ROW (the
        # rows are already seamed to _MYAPP_GRAPH etc.) — the real function
        # must stay for that dialect, or the supabase tests would dump the
        # registry-mode seam name (empty graph → no_work). Registry-mode
        # consumption (the deterministic org_{id}) routes to the seam names
        # so seed and consumption agree.
        if _is_supabase_source(source):
            return _real_team_graph_name(source, org_id)
        return _team_graph(org_id)

    monkeypatch.setattr(bs, "org_graph_name", _seam_team_graph_name)


@pytest.fixture(autouse=True)
def _journal_backup_seam_graphs():
    """Cycle-2 P0-1a / cycle-8 P2-2: journal the seam graph names so the
    per-test _wipe_or delta (created-since-last-wipe, FILE journal) includes
    them — raw select_graph sites are invisible to the session journal
    otherwise, and the per-test wipe must clear the seam graphs on the server
    lane (the embedded lane's all-graphs wipe() needs nothing).
    """
    if not _DOCKER_LANE:
        return
    from tests._embedded import _journal_append
    _journal_append(_REGISTRY_GRAPH)
    for _tid in ("team_x", "pro_x", "free_y", "free_a", "free_b", "team_e"):
        _journal_append(_team_graph(_tid))
    for _g in (_MYAPP_GRAPH, _BETA_GRAPH, _GAMMA_GRAPH, _GHOST_GRAPH):
        _journal_append(_g)

_STREAM_KEY = b"r" * 32  # registry_stream_key (Fly-only, #661)
_BACKUP_KEY = b"k" * 32  # TORTOISE_BACKUP_KEY (GH-secret)


def _config(**over) -> BackupConfig:
    base = {
        "enabled": True,
        "backup_key": _BACKUP_KEY,
        "registry_stream_key": _STREAM_KEY,
        "r2_account_id": "a", "r2_access_key_id": "b", "r2_secret_access_key": "c",
        "r2_bucket": "tortoise-backups",
        "telegram_bot_token": "t", "telegram_chat_id": "c",
        "github_issues_pat": "pat", "alert_assignee": "u",
        "gh_repo": "daniel-ospina/tortoise",
    }
    base.update(over)
    return BackupConfig(**base)


def _stamp(reg, *, eligible: bool = False) -> str:
    """The `census_peak_source` a run against THIS registry/config stamps.

    #8040: the stamp is `dialect:predicate` (see `_census_source`), so a seed
    that hard-codes the predicate alone would look like a DEFINITION CHANGE to
    every run and silently exercise the re-seed branch instead of the guard.
    """
    return backup_sweep._census_source(
        _config(org_sweep_enabled=eligible), source_dialect(reg))


def _seed_flat_for_sweep(storage, team: str, graph_name: str,
                          hours_ago: float) -> str:
    """Seed a pre-#2313 legacy FLAT dump (backups/{org_id}/{key}/…) — the flat
    pool the sweep classifies (#2370). Returns its backup_id (team/key)."""
    import secrets as _secrets
    from datetime import timedelta
    ts = datetime.now(UTC) - timedelta(hours=hours_ago)
    key = (f"{ts.strftime('%Y%m%dT%H%M%S')}"
           f"{ts.microsecond // 1000:03d}Z_{_secrets.token_hex(4)}")
    backup_id = f"{team}/{key}"
    m = {"backup_id": backup_id, "org_id": team, "graph_name": graph_name,
         "created_at": ts.isoformat(), "node_count": 1, "edge_count": 0,
         "sha256": "0" * 64}
    storage.upload(f"backups/{backup_id}/manifest.json",
                   json.dumps(m).encode())
    storage.upload(f"backups/{backup_id}/dump.enc", b"x")
    return backup_id


def _make_env(monkeypatch, proj, *, seed_point: bool = True,
              extra_orgs: tuple[str, ...] = ()) -> FalkorProjection:
    """Seed the (shared) projection with a registry Team node + team graph.

    `seed_point=False` leaves the team graph EMPTY (and without any baseline),
    which is the shape of a brand-new org and of a graph that lost everything.
    It exists so those two tests need no `DETACH DELETE` of their own: the
    untyped-receiver ratchet counts `.query(` sites per source line, so a fixture
    that reuses this one is free while a hand-rolled wipe is not.

    `extra_orgs` adds further registry Team nodes for the SAME reason: the
    ratchet counts `.query(` SOURCE LINES, so a caller's `for` loop that creates
    24 orgs is one more site, and a test that needs N orgs at all would add one.
    Routing every org through the single `registry.query` below is what keeps
    such a test at ZERO net new sites. Graphs are not created here — call
    `_seed_team_graph` for any org whose graph must exist.
    """
    if _DOCKER_LANE:
        # A previous setup in this test may already have consumed the journal.
        from tests._embedded import _journal_append

        _journal_append(_REGISTRY_GRAPH)
        _journal_append(_team_graph("team_x"))
    wipe(proj)
    registry = proj.db.select_graph(_REGISTRY_GRAPH)
    # ONE call site for every org, batched: `team_x` alone is the historical
    # shape, and `UNWIND` over a one-element list is the same query.
    registry.query(
        "UNWIND $ids AS oid CREATE (t:Team {id: oid, tier:'pro'})",
        params={"ids": ["team_x", *extra_orgs]},
    )
    team_g = proj.db.select_graph(_team_graph("team_x"))
    if seed_point:
        team_g.query(
            "CREATE (p:Point {id:'pt-0', content:'c', pointKind:'claim'})"
        )
    return proj


def _seed_team_graph(proj, org_id: str, n: int = 5) -> None:
    g = proj.db.select_graph(_team_graph(org_id))
    for i in range(n):
        g.query(
            "CREATE (p:Point {id:$id, content:$c, pointKind:'claim'})",
            params={"id": f"pt-{i}", "c": f"content {i}"},
        )


def test_enumerate_teams_returns_registry_ids(shared_proj):
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'a'})")
        reg.query("CREATE (t:Team {id:'b'})")
        assert sorted(enumerate_orgs(reg)) == ["a", "b"]


def test_enumerate_teams_fail_closed_on_query_error(shared_proj):
    """Enum-source failure must raise (never be classified as chronic NO_TEAMS)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)

        def _boom(*a, **k):
            raise RuntimeError("connection died")

        reg.query = _boom
        with pytest.raises(RuntimeError, match="enumeration failed"):
            enumerate_orgs(reg)


def test_sweep_no_teams_is_signal_not_incident(shared_proj):
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        assert res["status"] == "no_teams"
        assert res["incidents"] == []
        assert read_ops_state(store).get("last_team_count") == 0


def test_sweep_noop_run_preserves_previous_rollup(shared_proj):
    """#2412: a no-op run (0 eligible teams) must NOT erase the previous
    real run's per-graph roll-up from ops/state.json — /status last_sweep
    must keep showing the last REAL sweep and the error-streak bookkeeping
    survives no-op runs (pre-#2412 the early-return wrote a bare 2-key
    object, rendering last_sweep: None right after a healthy run)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        prior = {
            "last_team_count": 2,
            "last_sweep_at": "2026-09-06T10:00:00+00:00",
            "graph_totals": {"attempted": 3, "backed_up": 2, "errors": 1},
            "graph_failures": [{"org_id": "team_x", "graph_id": "g_a",
                                "error": "boom", "streak": 2}],
            "graph_error_streaks": {"team_x:g_a": 2},
            "updated_at": "2026-09-06T10:00:00+00:00",
        }
        store.upload(OPS_STATE_KEY, json.dumps(prior).encode())
        # no eligible Pro teams -> no-op run (no_teams branch)
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(
                org_sweep_enabled=False),
        )
        assert res["status"] == "no_teams"
        state = read_ops_state(store)
        # the previous real sweep's roll-up SURVIVES the no-op run
        assert state["last_sweep_at"] == prior["last_sweep_at"]
        assert state["graph_totals"] == prior["graph_totals"]
        assert state["graph_failures"] == prior["graph_failures"]
        assert state["graph_error_streaks"] == prior["graph_error_streaks"]
        assert state["last_team_count"] == 0


def test_sweep_enum_delta_fires_incident(shared_proj):
    """A prior team count > 0 → 0 is an incident, not chronic NO_TEAMS."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        store.upload(OPS_STATE_KEY, json.dumps({"last_team_count": 3}).encode())
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        assert res["status"] == "no_teams"
        kinds = [i["kind"] for i in res["incidents"]]
        assert "ENUM_DELTA" in kinds


def test_sweep_enum_delta_suppressed_during_flip_window(monkeypatch, shared_proj):
    """#669 flip window (P3-4, #771): TORTOISE_SUPPRESS_ENUM_DELTA=1 stops
    the spurious ENUM_DELTA incident when the registry is deleted at the
    flip (team universe legitimately drops to 0 — the pre-deploy gate
    asserts both stores are empty first). The state is still persisted and
    the guard returns as soon as the flag is unset."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        store.upload(OPS_STATE_KEY, json.dumps({"last_team_count": 3}).encode())
        monkeypatch.setenv("TORTOISE_SUPPRESS_ENUM_DELTA", "1")
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        assert res["status"] == "no_teams"
        assert not any(i["kind"] == "ENUM_DELTA" for i in res["incidents"])
        assert read_ops_state(store).get("last_team_count") == 0
        # Guard restored once the flag is gone.
        monkeypatch.delenv("TORTOISE_SUPPRESS_ENUM_DELTA")
        store.upload(OPS_STATE_KEY, json.dumps({"last_team_count": 2}).encode())
        res2 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        assert any(i["kind"] == "ENUM_DELTA" for i in res2["incidents"])


def test_enumeration_collapse_boundary_is_half_the_peak():
    """#8040: the collapse predicate is `half OR MORE of the peak gone`.

    Pinned as a BOUNDARY, not prose: exactly half FIRES (half the DR fleet gone
    is never churn — and note this is the OPPOSITE side from the sibling
    overall-loss arm, `node_count < prev_node_count * 0.5`, which does not fire
    at exactly half), one org above half does NOT (a fleet of ~100 orgs moves by
    single digits on ordinary signup/downgrade traffic), and a peak below the
    absolute floor never fires at all (a 3-org fleet must not page on one org's
    tier change).
    """
    collapse = backup_sweep._enumeration_collapse(112, 25)
    assert collapse is not None
    assert (collapse["previous"], collapse["now"]) == (112, 25)
    assert collapse["drop_pct"] == 77.7
    assert backup_sweep._enumeration_collapse(12, 7) is None       # more than half remains
    assert backup_sweep._enumeration_collapse(12, 6) is not None   # exactly half
    assert backup_sweep._enumeration_collapse(12, 1) is not None
    assert backup_sweep._enumeration_collapse(1, 1) is None
    assert backup_sweep._enumeration_collapse(0, 1) is None        # no peak yet
    assert backup_sweep._enumeration_collapse(0, 0) is None
    # The absolute floor: below `_ENUM_COLLAPSE_MIN_PEAK` the ratio alone would
    # page on one org's tier change, so the per-org POOL_STALE/STALE coverage is
    # the signal instead (the same absolute-count-aware trade the #661 per-label
    # guard makes with REGISTRY_LABEL_FLOOR).
    assert backup_sweep._ENUM_COLLAPSE_MIN_PEAK == 10
    assert backup_sweep._enumeration_collapse(3, 1) is None
    assert backup_sweep._enumeration_collapse(9, 1) is None
    assert backup_sweep._enumeration_collapse(10, 5) is not None   # floor is inclusive
    # `now == 0` belongs to the pre-existing no-orgs arm (its own status AND its
    # own incident), so this helper never claims it — one condition, one record.
    assert backup_sweep._enumeration_collapse(112, 0) is None


def test_sweep_partial_census_collapse_files_enum_delta(shared_proj):
    """#8040: a census that loses most of its orgs files ENUM_DELTA.

    The measured shape this exists for — two ADJACENT hourly runs:
    `last_team_count=112` at 2026-11-29T20:22Z, `25` at 21:22Z. The guard fired
    only on the `>0 → 0` edge, so 87 orgs (and every graph under them) left the
    DR surface with no incident at all.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112,
        "census_peak": 112,
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=["team_a"],
    )
    delta = [i for i in res["incidents"] if i["kind"] == "ENUM_DELTA"]
    assert len(delta) == 1, res["incidents"]
    assert delta[0]["detail"]["previous"] == 112
    assert delta[0]["detail"]["now"] == 1
    assert delta[0]["org_id"] == ""  # platform-scoped, like the 0-org arm
    # ⛔ `previous` is the PEAK while the sibling zero arm fills the same key
    # from the previous run's count, so the detail carries both baselines and
    # says which one `previous` is. Unpinned, an incident reading
    # "previous: 112, now: 50" is read as a 62-org one-run loss when it may be
    # months of attrition — inside the artefact this change exists to make
    # accurate.
    assert delta[0]["detail"]["last_run_count"] == 112, delta[0]["detail"]
    assert "census_peak" in delta[0]["detail"]["basis"], delta[0]["detail"]


def test_sweep_collapse_guard_uses_the_previous_count_on_a_pre_8040_state(shared_proj):
    """#8040: deploy day works — the state file has NO `census_peak` yet.

    `census_peak = max(_census_peak(ops_state), prev_team_count)` is the only
    line that makes the guard see history on the state written by any pre-#8040
    build. Without it, the FIRST post-deploy run reads a peak of 0, files
    nothing, and then writes the collapsed size as the new peak — silently
    re-baselining the watermark so the collapse is never reported. Pinned here
    because every other run-level test seeds `census_peak` too, so a mutant that
    drops `prev_team_count` from that `max()` passes all of them.

    Also pins the `now == 0` hand-off END TO END: a 0-org run over the same state
    emits exactly ONE `ENUM_DELTA` (from the pre-existing no-orgs arm), never two.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    # A PRE-#8040 state file: `last_team_count` only.
    store.upload(OPS_STATE_KEY, json.dumps({"last_team_count": 112}).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=["team_a"],
    )
    delta = [i for i in res["incidents"] if i["kind"] == "ENUM_DELTA"]
    assert len(delta) == 1, res["incidents"]
    assert delta[0]["detail"]["previous"] == 112
    # …and the watermark is seeded from that legacy count, not from the collapse.
    assert read_ops_state(store)["census_peak"] == 112

    # The zero form: same state, no orgs — one incident, not two.
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
    }).encode())
    res0 = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=[],
    )
    delta0 = [i for i in res0["incidents"] if i["kind"] == "ENUM_DELTA"]
    assert len(delta0) == 1, res0["incidents"]
    # ⛔ Pin the EXACT zero-arm detail, not only the count. The collapse arm sits
    # inside `if org_ids:` above, so a 0-org run cannot reach it, and a bare
    # `len(...) == 1` is reddened by no mutant of this diff (forward-looking
    # prose, agent-infra#3442 rule 3) — the reachable behaviour here is what the
    # zero arm itself publishes. It is exactly `{"previous", "now"}`, while the
    # collapse arm's detail also carries `last_run_count` and `basis`, so a drift
    # in either shape reds this line (verified: adding `basis` here fails it).
    assert delta0[0]["detail"] == {"previous": 112, "now": 0}, delta0[0]["detail"]


def test_sweep_noop_maintains_the_floor_for_an_unusable_census_peak(shared_proj):
    """#8040: an UNUSABLE peak is "no peak" to every reader, so the floor must seed.

    `_census_peak` coerces a non-numeric / `null` / negative value to 0, so
    `{"census_peak": "112abc"}` reads as "no peak" everywhere — but the no-op
    write's floor gate used to test KEY PRESENCE, which called that same value a
    peak and preserved it verbatim while zeroing `last_team_count`. The next run
    then computed `max(0, 0)` = 0, filed nothing, and wrote the COLLAPSED
    population as its own watermark: the guard disarmed, silently end-to-end
    (the object parses, so `_read_ops_state_probed` says `unparsable=False` and
    neither the warning nor `census_baseline_unparsable` fires).

    Measured before the fix: `{'census_peak': '112abc'}` survived the 0-org run
    and read back as 0. `"112abc"` is not hypothetical — `_census_peak` catches
    `TypeError/ValueError/OverflowError` for exactly this class, and
    `test_sweep_non_numeric_last_team_count_does_not_raise` seeds one.
    """
    proj = shared_proj
    if proj is None:
        return
    for bad in ("112abc", None, -5):
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        store.upload(OPS_STATE_KEY, json.dumps({
            "last_team_count": 112, "census_peak": bad,
        }).encode())
        res0 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
            org_ids=[],
        )
        assert res0["status"] == "no_teams"
        assert read_ops_state(store)["census_peak"] == 112, (bad, read_ops_state(store))
        # …and the next real run over the collapsed population still files.
        res1 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
            org_ids=["team_a"],
        )
        delta = [i for i in res1["incidents"] if i["kind"] == "ENUM_DELTA"]
        assert len(delta) == 1, (bad, res1["incidents"])
        assert delta[0]["detail"]["previous"] == 112, (bad, delta[0]["detail"])


def test_sweep_collapse_guard_is_level_triggered_not_edge(shared_proj):
    """#8040: the guard survives the state write that records the collapse.

    `last_team_count` is rewritten by EVERY run (and zeroed by a no-op run), so
    an edge test against it would fire once and then be reset by its own run —
    and `sweep_resolutions` clears ENUM_DELTA on the next conclusive run that
    does not emit it, closing the incident an hour later while the orgs are
    still missing. The high-water mark is what makes the condition persist.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
    }).encode())
    run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=["team_a"],
    )
    # The watermark is preserved, and last_team_count now records the collapse.
    state = read_ops_state(store)
    assert state["census_peak"] == 112, state
    assert state["last_team_count"] == 1, state
    # Second run on the SAME collapsed population: still an incident.
    res2 = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=["team_a"],
    )
    assert any(i["kind"] == "ENUM_DELTA" for i in res2["incidents"]), res2["incidents"]


def test_sweep_noop_run_preserves_the_census_watermark(shared_proj):
    """#8040: a 0-org run must not erase the high-water mark.

    `_noop_ops_state` writes a FIXED key set, so a key it does not name is
    dropped. One no-op run (a lock-held or 0-org hour) would then un-baseline
    the guard and silence it for every run after — the self-erasing shape the
    merge-preserving write already prevents for the roll-up fields.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=[],
    )
    assert res["status"] == "no_teams"
    assert read_ops_state(store).get("census_peak") == 112


def test_sweep_collapse_suppressed_by_the_documented_lever(monkeypatch, shared_proj):
    """#8040: a DELIBERATELY smaller population is accepted, not a red forever.

    `TORTOISE_SUPPRESS_ENUM_DELTA=1` is the existing operator lever; without it
    a deliberate 112 → 25 deletion would keep the incident open BY DESIGN.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
    }).encode())
    monkeypatch.setenv("TORTOISE_SUPPRESS_ENUM_DELTA", "1")
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=["team_a"],
    )
    assert not any(i["kind"] == "ENUM_DELTA" for i in res["incidents"])
    # The lever is an ACCEPTANCE, not only a silence: it re-baselines the
    # watermark, so the guard does not simply re-fire on the next unflagged run
    # (which would leave a level-triggered red with no supported close path —
    # the rot `sweep_resolutions` exists to prevent).
    state = read_ops_state(store)
    assert state["census_peak"] == 1, state
    monkeypatch.delenv("TORTOISE_SUPPRESS_ENUM_DELTA")
    res2 = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=["team_a"],
    )
    assert not any(i["kind"] == "ENUM_DELTA" for i in res2["incidents"]), res2["incidents"]


def test_sweep_zero_org_acceptance_rebaselines_the_watermark(monkeypatch, shared_proj):
    """#8040: the operator lever must work for the ZERO form too.

    The zero form is the lever's OLDEST use (#669 flip window). It never reaches
    the collapse arm (`_enumeration_collapse` declines `current <= 0`) and its
    state write merge-PRESERVES the watermark — so an acceptance that only ran
    inside `if org_ids:` would leave the pre-flip peak on disk and fire a FALSE
    collapse on the first unflagged run after the flip.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
        "census_peak_source": _stamp(reg),
    }).encode())
    monkeypatch.setenv("TORTOISE_SUPPRESS_ENUM_DELTA", "1")
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=[],
    )
    assert res["status"] == "no_teams"
    assert not any(i["kind"] == "ENUM_DELTA" for i in res["incidents"])
    # The no-op write PRESERVES the key by default; acceptance must override it.
    assert read_ops_state(store)["census_peak"] == 0, read_ops_state(store)
    # …so a later unflagged run at the (smaller) real population is not a collapse.
    monkeypatch.delenv("TORTOISE_SUPPRESS_ENUM_DELTA")
    res2 = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=[f"team_{i}" for i in range(10)],
    )
    assert not any(i["kind"] == "ENUM_DELTA" for i in res2["incidents"]), res2["incidents"]


def test_sweep_census_peak_is_reseeded_on_a_population_definition_change(shared_proj):
    """#8040: a different ENUMERATOR is not a collapse.

    `census_peak` is written from `len(org_ids)`, whose meaning depends on
    `BACKUP_TEAM_SWEEP_ENABLED` (Builder-only vs all orgs). Enabling that filter
    on a fleet of 112 turns the next run into 112 -> 28, which the ratio would
    read as a 75% collapse. The definition is persisted beside the peak and a
    change re-seeds instead of comparing — the same lesson #12136 recorded for
    the per-label baseline's `label_counts_provenance`.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
        "census_peak_source": _stamp(reg),
    }).encode())
    # Same numbers, DIFFERENT population definition: must not fire, and must re-seed.
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store,
        config=_config(org_sweep_enabled=True),
        org_ids=["team_a"],
    )
    assert not any(i["kind"] == "ENUM_DELTA" for i in res["incidents"]), res["incidents"]
    # ⛔ The FLAG is the half that cannot be inferred from the stored peak: this
    # run declined to compare across definitions, so it did not judge the census
    # at all, and `sweep_resolutions` must not read it as recovery evidence for
    # an open ENUM_DELTA. Deleting the emission kept every test green, because
    # this test asserted only the peak (and the resolver test feeds the flag in
    # synthetically).
    assert res.get("census_definition_reseeded") is True, res
    state = read_ops_state(store)
    assert state["census_peak"] == 1, state
    assert state["census_peak_source"] == _stamp(reg, eligible=True), state
    # …and the two 0-org returns publish it on their own paths, which no test
    # reached before. Each is seeded with the OTHER definition's stamp so the arm
    # genuinely re-seeds.
    for cfg, want in ((_config(), "no_teams"),
                      (_config(org_sweep_enabled=True), "no_eligible_teams")):
        store.upload(OPS_STATE_KEY, json.dumps({
            "last_team_count": 112, "census_peak": 112,
            "census_peak_source": _stamp(reg)
            if cfg.org_sweep_enabled else _stamp(reg, eligible=True),
        }).encode())
        res0 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=cfg, org_ids=[],
        )
        assert res0["status"] == want, (want, res0)
        assert res0.get("census_definition_reseeded") is True, (want, res0)
        # ⛔ The re-seed must be PERSISTED, not only reported. The merge-preserve
        # keeps the OLD peak and the OLD stamp unless this run overrides them, so
        # a 0-org run that only sets the flag reports an action it did not take —
        # and every later 0-org run re-detects the same "change", re-logs the
        # warning, and keeps suppressing resolution. Measured before the fix: the
        # peak stayed 112 and the source stayed the other definition's stamp.
        st = read_ops_state(store)
        assert st["census_peak"] == 0, (want, st)
        assert st["census_peak_source"] == _stamp(
            reg, eligible=bool(cfg.org_sweep_enabled)), (want, st)
        # …so a SECOND 0-org run on the same definition sees a matching stamp and
        # does not re-report the re-seed.
        res0b = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=cfg, org_ids=[],
        )
        assert not res0b.get("census_definition_reseeded"), (want, res0b)


def test_sweep_suppression_above_half_does_not_rebaseline(monkeypatch, shared_proj):
    """#8040: the lever only accepts a COLLAPSE, not every suppressed run.

    The acceptance arm re-states the ratio on purpose (it runs before the split,
    so it cannot simply reuse `_enumeration_collapse`'s None). Without that
    clause, a suppressed run at 60 of a 112 peak — ordinary churn, not a
    collapse — would permanently lower the watermark to 60 and blunt every later
    reading.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
        "census_peak_source": _stamp(reg),
    }).encode())
    monkeypatch.setenv("TORTOISE_SUPPRESS_ENUM_DELTA", "1")
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=[f"team_{i}" for i in range(60)],
    )
    assert not any(i["kind"] == "ENUM_DELTA" for i in res["incidents"])
    assert read_ops_state(store)["census_peak"] == 112, read_ops_state(store)


def test_census_source_stamp_carries_the_dialect_and_the_predicate():
    """#8040: a population definition is `dialect + predicate`, not the predicate alone.

    Both enumerators are dialect-branched (`enumerate_orgs` reads the Supabase
    `organizations` table or the graph's `Team` nodes), and a wrong-dialect read
    is already a first-class hazard here (`_refuse_wrong_dialect`, the #2823
    class). A stamp that omitted the dialect would let a dialect flip that
    enumerates a subset read as a COLLAPSE — and an operator ACCEPT would then
    permanently lower the watermark, which is the failure the stamp exists to
    prevent.
    """
    all_pred = backup_sweep._CENSUS_POPULATIONS["all"]
    eligible_pred = backup_sweep._CENSUS_POPULATIONS["eligible"]
    assert backup_sweep._census_source(_config(), "registry") == f"registry:{all_pred}"
    assert backup_sweep._census_source(
        _config(org_sweep_enabled=True), "registry") == f"registry:{eligible_pred}"
    # Same predicate, different dialect -> a DIFFERENT definition (re-seed, not a
    # collapse), which is the whole point of composing the two.
    assert backup_sweep._census_source(
        _config(), "registry") != backup_sweep._census_source(_config(), "supabase")


def test_sweep_unparsable_ops_state_is_loud_not_silent(shared_proj, caplog):
    """#8040: a corrupt roll-up must not silently disarm the collapse guard.

    `read_ops_state` collapses an unparsable object to `{}`, so the guard would
    read a peak of 0, fire nothing, and WRITE today's population as the new
    watermark — permanently disarming itself with no signal. The module's own
    rule for a baseline (`_state_object_present_but_unparsable`) is that a
    present-but-corrupt object is a finding, so this arm warns and reports it on
    the run result. It deliberately does NOT file an `ENUM_DELTA`: incidents are
    keyed per (kind, subject) and a subject-less collapse would share its dedup
    record, masking whichever body landed first.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, b'{"last_team_count": 112, "census_p')
    with caplog.at_level("WARNING"):
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
            org_ids=["team_a"],
        )
    assert res.get("census_baseline_unparsable") is True, res
    assert any("does not parse as a JSON object" in r.getMessage()
               for r in caplog.records), [r.getMessage() for r in caplog.records]
    # The (unreadable) 112 is gone — this is the documented cost, not a silence.
    assert read_ops_state(store)["census_peak"] == 1, read_ops_state(store)


def test_sweep_storage_fault_does_not_lower_the_watermark(shared_proj):
    """#8040: a transient storage FAULT is not "absent" — it must not re-seed.

    `R2Storage.download` raises `KeyError` only for a MISSING object and
    `RuntimeError` for every other failure (`hosted_backup.py:1883-1888`), and
    `_read_json` has always let that through (it catches `KeyError`/`ValueError`
    and nothing else). A probe that folded a fault into
    the absent case would hand the run `({}, False)` — indistinguishable from a
    first-ever run — and the run would then WRITE today's population as
    `census_peak`, silently lowering the "monotone" high-water mark and
    disarming the collapse guard for good with no warning and no
    `census_baseline_unparsable`. Pre-#8040 this leg raised and the caller
    answered `503 Sweep failed` with nothing written, so a fault must keep
    propagating: the corrupt-JSON arm is the one that re-seeds loudly, and a
    transport failure is neither corruption nor absence.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
    }).encode())

    class _FaultyStorage(MemoryStorage):
        """A store whose roll-up read fails the way `R2Storage` fails."""

        def download(self, key):
            if key == OPS_STATE_KEY:
                raise RuntimeError(
                    f"R2 download failed for {key}: An error occurred (503)")
            return super().download(key)

    faulty = _FaultyStorage()
    faulty._objects = store._objects
    with pytest.raises(RuntimeError, match="R2 download failed"):
        run_backup_sweep(
            db=proj.db, registry=reg, storage=faulty, config=_config(),
            org_ids=["team_a"],
        )
    # Nothing was written, so the 112 peak survives and the next healthy run
    # compares against history instead of against today's population.
    assert read_ops_state(store)["census_peak"] == 112, read_ops_state(store)


def test_sweep_non_numeric_last_team_count_does_not_raise(shared_proj):
    """#8040 R4-P3: a roll-up that PARSES can still carry a bad count.

    `_object_is_unparsable` is False for a valid JSON object, so
    `{"last_team_count": "112abc"}` reached `int(...)` and raised out of the
    sweep — past the endpoint's `RuntimeError`-only catch, i.e. a 500 on every
    hourly run until someone hand-fixed the object. Zero backups, not a degraded
    guard. It now fails toward silence, like `_census_peak` beside it, and the
    real watermark still governs.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        # BOTH numeric fields are untrusted: `_census_peak` has its own coercion
        # for exactly this reason, and one bare `int()` on either is a 500 on
        # every hourly run, past the endpoint's `RuntimeError`-only catch.
        "last_team_count": "112abc", "census_peak": "112abc",
        "census_peak_source": _stamp(reg, eligible=True),
    }).encode())
    res = run_backup_sweep(  # must not raise — that is the whole test
        db=proj.db, registry=reg, storage=store,
        config=_config(org_sweep_enabled=True), org_ids=["team_a"],
    )
    assert res["status"] != "error", res
    # Both garbage fields fall back to 0, so this run has no baseline and files
    # no phantom collapse; what matters is that it COMPLETED and that the
    # watermark is written back for the next run to compare against.
    assert not any(i["kind"] == "ENUM_DELTA" for i in res["incidents"]), res["incidents"]
    assert read_ops_state(store)["census_peak"] == 1, read_ops_state(store)

    # ⛔ NOT silent (review R6-P3). The re-seed this run performs is the same
    # damage as a corrupt object — the real 112 is gone and a later collapse is
    # measured against the wrong bar — so it is reported the same way, under a
    # distinct key because the operator action differs (fix the FIELD, not the
    # object's syntax).
    assert res.get("census_baseline_unusable") is True, res
    assert "census_baseline_unparsable" not in res, res


def test_a_negative_count_is_unusable_like_census_peak_reads_it():
    """#8040 R8-P3: `_int_field_usable` must agree with `_census_peak` on NEGATIVES.

    A count is never negative, and both consumers clamp with `max(0, int(...))`,
    so `-5` READS as 0 everywhere. Grading it "usable" left exactly the silent
    re-seed the predicate exists to make loud: `{"census_peak": -5}` set no
    flag, logged nothing, seeded `peak = 0`, and the next real run persisted the
    collapsed population as the new monotone mark — the damage the docstring at
    `_int_field_usable` describes, reached through the one value class it did not
    reject.
    """
    from tortoise.backup_sweep import _census_peak, _int_field_usable

    for bad in (-5, "-1", -99999):
        assert _int_field_usable(bad) is False, bad
        assert _census_peak({"census_peak": bad}) == 0, bad
    # …and every non-negative shape keeps its old answer, so the two predicates
    # agree in BOTH directions (a usable value must read as itself).
    for ok, reads_as in ((None, 0), ("", 0), (0, 0), ("0", 0), (112, 112), ("112", 112)):
        assert _int_field_usable(ok) is True, ok
        assert _census_peak({"census_peak": ok}) == reads_as, ok


def test_a_bad_count_beside_a_good_peak_is_not_census_blind(shared_proj):
    """#8040 R7-P3: blindness is about the PEAK, not about any numeric field.

    `census_peak = max(_census_peak(state), prev_team_count)` means an unusable
    `last_team_count` beside a usable peak re-seeds NOTHING: the peak still
    governs the guard, so this run DID judge the census. Flagging it blind would
    suppress `ENUM_DELTA` resolution for a run that measured the population — and
    the warning would name a re-seed that never happened. Only the peak's own
    usability sets the flag; the count gets its own warning naming what actually
    degrades (`last_run_count`/`basis` read 0).
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": "112abc", "census_peak": 112,
        "census_peak_source": _stamp(reg, eligible=True),
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store,
        config=_config(org_sweep_enabled=True), org_ids=["team_a"],
    )
    assert res["status"] != "error", res
    # The peak still governs: 112 -> 1 is a collapse, filed off the real peak.
    enum = [i for i in res["incidents"] if i["kind"] == "ENUM_DELTA"]
    assert enum and enum[0]["detail"]["previous"] == 112, res["incidents"]
    # …and the run is NOT blind, because it read the peak it compared.
    assert "census_baseline_unusable" not in res, res
    assert read_ops_state(store)["census_peak"] == 112, read_ops_state(store)


def test_a_bad_peak_beside_a_good_count_is_not_census_blind(shared_proj):
    """#8040 R8-P3: the MIRROR of R7-P3 — a bad PEAK with a usable count.

    `census_peak = max(_census_peak(state), prev_team_count)` rebuilds the
    baseline from `last_team_count` when the WATERMARK is unreadable, so this run
    still compares against real history (the previous run's count) and files a
    collapse off it. Flagging it blind suppressed `ENUM_DELTA` resolution for a
    run that DID judge the census, under a warning naming a re-seed that never
    happened — the same defect R7-P3 fixed in the other direction. Blindness is
    therefore decided by the BASIS (both fields unusable), never by the peak
    alone.
    """
    proj = shared_proj
    if proj is None:
        return
    for bad in ("112abc", -5):
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        store.upload(OPS_STATE_KEY, json.dumps({
            "last_team_count": 112, "census_peak": bad,
            "census_peak_source": _stamp(reg, eligible=True),
        }).encode())
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(org_sweep_enabled=True), org_ids=["team_a"],
        )
        assert res["status"] != "error", (bad, res)
        # The floor rebuilt the baseline: 112 -> 1 is a collapse off the count.
        enum = [i for i in res["incidents"] if i["kind"] == "ENUM_DELTA"]
        assert enum and enum[0]["detail"]["previous"] == 112, (bad, res["incidents"])
        # …and the run is NOT blind: it had a real baseline to compare against.
        assert "census_baseline_unusable" not in res, (bad, res)


def test_negative_counts_are_unusable_not_a_silent_re_seed(shared_proj):
    """#8040 R8-P3: a NEGATIVE count is "no baseline" to every reader.

    `_census_peak`/`prev_team_count` both coerce with `max(0, …)`, so `-5` reads
    exactly as an absent field — and a run over it re-seeds the watermark from
    today's population. `_int_field_usable` called that "usable" because
    `int(-5)` succeeds, so the re-seed was silent end-to-end (the object parses,
    both fields are ints, no warning and no flag) and the resolver counted the
    run as recovery evidence for an open `ENUM_DELTA`.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": -5, "census_peak": -5,
        "census_peak_source": _stamp(reg, eligible=True),
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store,
        config=_config(org_sweep_enabled=True), org_ids=["team_a"],
    )
    assert res["status"] != "error", res
    # Neither field could rebuild the baseline, so the mark WAS re-seeded — and
    # that loss is reported instead of passing as a healthy run.
    assert res.get("census_baseline_unusable") is True, res
    assert read_ops_state(store)["census_peak"] == 1, read_ops_state(store)


def test_int_field_usable_treats_negative_and_garbage_as_unusable():
    """#8040 R8-P3: the helper's contract, pinned without a database.

    Absent (`None`/`""`) is a legitimate "no baseline yet"; a non-numeric value
    and a NEGATIVE one both read as 0 through `max(0, int(...))` and therefore
    both mean "the mark will be re-seeded" to the caller.
    """
    for good in (None, "", 0, 1, 112, "112"):
        assert backup_sweep._int_field_usable(good) is True, good
    for bad in ("112abc", -1, -112, 1.5j, object()):
        assert backup_sweep._int_field_usable(bad) is False, bad


def test_sweep_backs_up_team_and_writes_state(shared_proj):
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        assert res["status"] == "backed_up"
        assert res["teams_backed_up"] == 1
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up"
        assert org_res["node_count"] == 1
        # P0-guard: manifest names the right graph with data.
        keys = [k for k in store.list("backups/team_x/") if k.endswith("manifest.json")]
        assert len(keys) == 1
        manifest = json.loads(store.download(keys[0]))
        assert manifest["graph_name"] == _team_graph("team_x")
        assert manifest["node_count"] >= 1
        # Team state persisted for the transition guard.
        state = read_org_state(store, "team_x")
        assert state["node_count"] == 1


def test_sweep_size_guard_aborts_before_upload(shared_proj):
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(size_guard_max_bytes=1),
        )
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "aborted_size_guard"
        assert any(i["kind"] == "SIZE_GUARD_ABORT" for i in res["incidents"])
        assert not [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")]


def test_sweep_data_loss_candidate_on_transition(shared_proj):
    """>0 → 0 nodes fires DATA_LOSS_CANDIDATE; steady-0 never does."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()

        # First sweep: 1 node → backed up, state written.
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
        assert res["results"]["team_x"]["status"] == "backed_up"

        # Wipe the graph → second sweep: transition fires, NO state write.
        proj.db.select_graph(_team_graph("team_x")).query("MATCH (n) DETACH DELETE n")
        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
        org_res = res2["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate"
        assert any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res2["incidents"])
        # ⛔ The HEALTHY side of the `previous is None ⟺ previous_unreadable`
        # invariant (#12136 review round 8): a readable >0 prior reports the real
        # total and must NOT carry the "unknown prior" flag, or the operator is
        # sent to re-baseline an incident whose prior total was measured.
        inc = next(i for i in res2["incidents"] if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"] == {"previous": 1, "now": 0, "drop_pct": 100}, \
            inc["detail"]
        # state.json NOT updated on fire (guard ordering).
        assert read_org_state(store, "team_x")["node_count"] == 1


def test_sweep_overall_loss_guard_names_a_definition_change(shared_proj):
    """#14951: the overall `>50%` / `>0 → 0` guards keep firing across a content
    definition change (no reprieve — the total-wipe line stays absolute), but
    when the baseline's stamp carries a DIFFERENT digest the incident detail
    and the sweep response NAME it (`definition_changed: {baseline, now}`), so
    the class is distinguishable from a real loss without the app log.

    A matching digest carries no such key, and the fire behaviour is unchanged:
    the archive is deleted and the baseline does not advance.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        _seed_team_graph(proj, "team_x", 4)  # 1 from _make_env -> 5 Point nodes
        other = dict(backup_sweep._label_counts_provenance())
        other["digest"] = "0" * 32
        current = backup_sweep._label_counts_provenance()["digest"]

        # (a) >50% drop (11 -> 5) across a definition change.
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 11,
                "label_counts": {"Point": 11},
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: other,
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["definition_changed"] == {
            "baseline": other["digest"], "now": current}, inc["detail"]
        assert inc["detail"]["drop_pct"] == 54.5, inc["detail"]
        assert org_res["definition_changed"] == {
            "baseline": other["digest"], "now": current}
        assert list_backups(store, "team_x") == []
        assert read_graph_state(store, "team_x", "default")["node_count"] == 11

        # (b) The SAME drop with a matching digest: no definition-change claim.
        matching = dict(backup_sweep._label_counts_provenance())
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 11,
                "label_counts": {"Point": 11},
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: matching,
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        inc2 = next(i for i in res2["incidents"]
                    if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert "definition_changed" not in inc2["detail"], inc2["detail"]
        assert "definition_changed" not in res2["results"]["team_x"]

        # (c) >0 -> 0 across a definition change.
        proj = _make_env(None, shared_proj, seed_point=False)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 5,
                "label_counts": {"Point": 5},
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: other,
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res3 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org3 = res3["results"]["team_x"]
        assert org3["status"] == "data_loss_candidate", org3
        inc3 = next(i for i in res3["incidents"]
                    if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc3["detail"] == {
            "previous": 5, "now": 0, "drop_pct": 100,
            "definition_changed": {
                "baseline": other["digest"], "now": current},
        }, inc3["detail"]
        assert org3["definition_changed"] == {
            "baseline": other["digest"], "now": current}


def test_sweep_steady_zero_never_fires(shared_proj):
    """A chronically-empty team graph is a signal, not an incident."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_e', tier:'pro'})")
        proj.db.select_graph(_team_graph("team_e"))  # exists, empty
        store = MemoryStorage()
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
        org_res = res["results"]["team_e"]
        # Steady-0 is skipped (empty archives never stand) — no incident.
        assert org_res["status"] == "empty_skipped"
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res["incidents"])


def test_sweep_p0_guard_deletes_wrong_graph_upload(shared_proj):
    """A backup whose manifest names the wrong graph is deleted, not kept."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        # Force a wrong graph_name via a stub create_backup path: call the sweep
        # against a graph that exists but seed the manifest mismatch by backing
        # up under a mismatched id is internal — instead verify the guard by
        # corrupting create_backup's output via monkeypatch.
        import tortoise.backup_sweep as bs

        real = bs.create_backup

        def _mismatched(*a, **k):
            m = real(*a, **k)
            m["graph_name"] = "team_other"
            return m

        bs.create_backup = _mismatched
        try:
            res = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
        finally:
            bs.create_backup = real
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "p0_guard_failed"
        assert any(i["kind"] == "P0_GUARD_FAIL" for i in res["incidents"])
        assert not [k for k in store.list("backups/team_x/") if k.endswith("dump.enc")]


# ── #655 team-sweep tests ────────────────────────────────────────────────────


def test_enumerate_eligible_teams_filters_by_tier_and_backup_enabled(shared_proj):
    """Only teams with tier != 'free' AND backup_enabled = true are returned."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        # Free team — excluded
        reg.query("CREATE (t:Team {id:'free_a', tier:'free', backup_enabled:false})")
        # Pro tier but backup not enabled — excluded
        reg.query("CREATE (t:Team {id:'pro_no_backup', tier:'pro', backup_enabled:false})")
        # Pro tier with backup enabled — included
        reg.query("CREATE (t:Team {id:'pro_x', tier:'pro', backup_enabled:true})")
        # Another eligible team
        reg.query("CREATE (t:Team {id:'pro_y', tier:'enterprise', backup_enabled:true})")
        result = enumerate_eligible_orgs(reg)
        assert sorted(result) == ["pro_x", "pro_y"]


def test_enumerate_eligible_teams_empty_when_no_pro_teams(shared_proj):
    """Returns [] when every team is free-tier or backup_disabled."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'free_a', tier:'free', backup_enabled:false})")
        reg.query("CREATE (t:Team {id:'free_b', tier:'free', backup_enabled:true})")
        reg.query("CREATE (t:Team {id:'pro_disabled', tier:'pro', backup_enabled:false})")
        assert enumerate_eligible_orgs(reg) == []


def test_enumerate_eligible_teams_fail_closed(shared_proj):
    """Query failure raises RuntimeError — never silent []."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)

        def _boom(*a, **k):
            raise RuntimeError("connection died")

        reg.query = _boom
        with pytest.raises(RuntimeError, match="eligible-team enumeration failed"):
            enumerate_eligible_orgs(reg)


def test_team_sweep_backs_up_pro_team_and_prunes(shared_proj):
    """(a) With team_sweep_enabled=True and a Pro team → backup + prune runs."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        # Eligible Pro team
        reg.query(
            "CREATE (t:Team {id:'pro_x', tier:'pro', backup_enabled:true})"
        )
        # Free team — should be SKIPPED when team sweep is enabled
        reg.query(
            "CREATE (t:Team {id:'free_y', tier:'free', backup_enabled:false})"
        )
        _seed_team_graph(proj, "pro_x", n=3)
        _seed_team_graph(proj, "free_y", n=10)
        store = MemoryStorage()

        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(org_sweep_enabled=True),
        )
        assert res["status"] == "backed_up"
        assert res["teams_backed_up"] == 1
        # Only pro_x was backed up.
        assert "pro_x" in res["results"]
        assert res["results"]["pro_x"]["status"] == "backed_up"
        assert res["results"]["pro_x"]["node_count"] == 3
        # free_y was NOT enumerated — not in results.
        assert "free_y" not in res["results"]
        # No incidents.
        assert res["incidents"] == []
        # R2 objects created for pro_x.
        manifests = [
            k for k in store.list("backups/pro_x/")
            if k.endswith("manifest.json")
        ]
        assert len(manifests) == 1
        # free_y has no backup objects.
        assert store.list("backups/free_y/") == []


def test_team_sweep_no_eligible_teams_fires_alert(shared_proj):
    """(b) team_sweep_enabled=True + 0 eligible teams → NO_ELIGIBLE_TEAMS incident."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        # Only free teams — none eligible.
        reg.query(
            "CREATE (t:Team {id:'free_a', tier:'free', backup_enabled:false})"
        )
        reg.query(
            "CREATE (t:Team {id:'free_b', tier:'free', backup_enabled:false})"
        )
        store = MemoryStorage()

        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(org_sweep_enabled=True),
        )
        assert res["status"] == "no_eligible_teams"
        assert res["teams_backed_up"] == 0
        # #2823: every run result names the dialect it enumerated — including
        # the eligible-team branch, which resolves the source through the same
        # seam as the legacy all-teams branch.
        assert res["source"] == "registry"
        # NO_ELIGIBLE_TEAMS incident is present.
        kinds = [i["kind"] for i in res["incidents"]]
        assert "NO_ELIGIBLE_TEAMS" in kinds
        # Verify dedup characteristics: org_id is empty (platform-level alert).
        noop = [i for i in res["incidents"] if i["kind"] == "NO_ELIGIBLE_TEAMS"][0]  # noqa: RUF015
        assert noop["org_id"] == ""
        assert "0 eligible" in noop["detail"]["message"]
        # Re-run: incident is returned again (dedup is the alert store's job).
        res2 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(org_sweep_enabled=True),
        )
        assert any(
            i["kind"] == "NO_ELIGIBLE_TEAMS" for i in res2["incidents"]
        )
        # #2823: the no-op roll-up preserves the dialect across runs.
        assert res2["source"] == "registry"


def test_team_sweep_flag_off_backs_up_all_teams(shared_proj):
    """(c) team_sweep_enabled=False → all teams backed up (existing behavior)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query(
            "CREATE (t:Team {id:'free_a', tier:'free', backup_enabled:false})"
        )
        reg.query(
            "CREATE (t:Team {id:'free_b', tier:'free', backup_enabled:false})"
        )
        _seed_team_graph(proj, "free_a", n=1)
        _seed_team_graph(proj, "free_b", n=2)
        store = MemoryStorage()

        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(org_sweep_enabled=False),
        )
        # Both free teams backed up (legacy behavior preserved).
        assert res["status"] == "backed_up"
        assert res["teams_backed_up"] == 2
        assert "free_a" in res["results"]
        assert "free_b" in res["results"]
        assert res["incidents"] == []
        # NO_ELIGIBLE_TEAMS must NOT fire when flag is off.
        kinds = [i["kind"] for i in res["incidents"]]
        assert "NO_ELIGIBLE_TEAMS" not in kinds


def test_team_sweep_enum_failure_when_enabled(shared_proj):
    """Fail-closed: eligible-team query failure returns enum_failed status."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)

        def _boom(*a, **k):
            raise RuntimeError("connection died")

        reg.query = _boom
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(org_sweep_enabled=True),
        )
        assert res["status"] == "enum_failed"
        assert "eligible-team enumeration failed" in res["error"]
        # #2823: the ELIGIBLE branch returns `source` too — a regression here
        # would surface as `source: unknown` for exactly the misconfigured
        # team-sweep case the field exists to diagnose.
        assert res["source"] == "registry"
        assert res["teams_backed_up"] == 0

# ── #661: registry-stream key separation + per-label DATA_LOSS thresholds ───


def test_sweep_uses_registry_stream_key_not_backup_key(shared_proj):
    """#661: sweep archives use REGISTRY_STREAM_KEY, not TORTOISE_BACKUP_KEY."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()

        import tortoise.backup_sweep as bs

        real_create = bs.create_backup
        captured_key: list[bytes | None] = []

        def _capture(*a, **k):
            captured_key.append(k.get("key"))
            return real_create(*a, **k)

        bs.create_backup = _capture
        try:
            res = run_backup_sweep(
                db=proj.db, registry=reg, storage=store,
                config=_config(
                    registry_stream_key=b"s" * 32,
                    backup_key=b"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                ),
            )
        finally:
            bs.create_backup = real_create
        assert res["status"] == "backed_up"
        assert len(captured_key) == 1
        assert captured_key[0] == b"s" * 32  # registry_stream_key, not backup_key
        assert captured_key[0] != b"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def test_sweep_missing_registry_stream_key_fail_closed(shared_proj):
    """#661: empty registry_stream_key → fail-closed error."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(registry_stream_key=b"", backup_key=b"k" * 32),
        )
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "error"
        assert "REGISTRY_STREAM_KEY" in org_res["error"]
        # No backup objects were uploaded.
        assert not [
            k for k in store.list("backups/team_x/") if k.endswith("dump.enc")
        ]


def test_sweep_per_label_drift_catches_small_label_wipe(shared_proj):
    """#661: a 40% invitation-label wipe fires DATA_LOSS_CANDIDATE while the
    overall node count drops <50% — proving the per-label guard catches what
    the flat ratio misses."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()

        # Seed a team graph with mixed labels: many Point nodes, a few
        # Invitation nodes. Total count: 50 Point + 5 Invitation = 55.
        team_g = proj.db.select_graph(_team_graph("team_x"))
        # Wipe the default seed (1 Point) and replace with our controlled dataset.
        team_g.query("MATCH (n) DETACH DELETE n")
        for i in range(50):
            team_g.query(
                "CREATE (p:Point {id:$id, content:$c})",
                params={"id": f"pt-{i}", "c": f"content {i}"},
            )
        for i in range(5):
            team_g.query(
                "CREATE (i:Invitation {id:$id, email:$e})",
                params={"id": f"inv-{i}", "e": f"user{i}@example.com"},
            )
        # Also seed a couple of edges to exercise the edge-count path.
        team_g.query(
            "MATCH (a:Point {id:'pt-0'}), (b:Point {id:'pt-1'}) "
            "CREATE (a)-[:RELATES {kind:'ref'}]->(b)"
        )

        # First sweep: establishes baseline (55 nodes).
        res1 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(),
        )
        assert res1["results"]["team_x"]["status"] == "backed_up"
        state1 = read_org_state(store, "team_x")
        assert state1["node_count"] == 55
        assert state1["label_counts"] == {"Invitation": 5, "Point": 50}

        # Wipe 2 of 5 Invitation nodes (40% of Invitation, ~3.6% of total).
        # Overall drop: 55 → 53 (~3.6%) — passes the old >50% flat guard.
        team_g.query("MATCH (i:Invitation {id:'inv-0'}) DETACH DELETE i")
        team_g.query("MATCH (i:Invitation {id:'inv-1'}) DETACH DELETE i")

        res2 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store,
            config=_config(),
        )
        org_res = res2["results"]["team_x"]

        # The per-label guard fires: 5→3 Invitation nodes (40% drop, 5 < floor=10
        # → absolute floor — any drop fires).
        assert org_res["status"] == "data_loss_candidate"
        assert any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res2["incidents"])

        # The incident detail must name the breached label.
        inc = next(i for i in res2["incidents"] if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert "label_breaches" in inc["detail"]
        assert "Invitation" in inc["detail"]["label_breaches"]
        breach = inc["detail"]["label_breaches"]["Invitation"]
        assert breach["previous"] == 5
        assert breach["now"] == 3
        assert breach["drop_pct"] == 40.0

        # State was NOT updated (guard ordering — no write on fire).
        state2 = read_org_state(store, "team_x")
        assert state2["node_count"] == 55  # still the first-sweep baseline


def test_sweep_per_label_drift_ignores_steady_labels(shared_proj):
    """Labels that stay the same or grow are not flagged as breaches."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()

        team_g = proj.db.select_graph(_team_graph("team_x"))
        team_g.query("MATCH (n) DETACH DELETE n")
        # Seed: 20 Point + 5 Invitation = 25.
        for i in range(20):
            team_g.query(
                "CREATE (p:Point {id:$id})", params={"id": f"pt-{i}"},
            )
        for i in range(5):
            team_g.query(
                "CREATE (i:Invitation {id:$id})", params={"id": f"inv-{i}"},
            )

        # Baseline.
        res1 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        assert res1["results"]["team_x"]["status"] == "backed_up"

        # Add 5 more Points, keep Invitations the same.
        for i in range(20, 25):
            team_g.query(
                "CREATE (p:Point {id:$id})", params={"id": f"pt-{i}"},
            )

        res2 = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        # No breach: Invitations didn't change, Points grew.
        assert res2["results"]["team_x"]["status"] == "backed_up"
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res2["incidents"])


def test_check_per_label_drift_unit():
    """Unit test for the _check_per_label_drift helper."""
    # Small label (< floor=10): any drop fires.
    breaches = _check_per_label_drift(
        prev_counts={"Invitation": 5, "Point": 100},
        current_counts={"Invitation": 3, "Point": 100},
        floor=10, drift_pct=0.4,
    )
    assert breaches is not None
    assert "Invitation" in breaches
    assert breaches["Invitation"]["drop_pct"] == 40.0
    assert "Point" not in breaches  # stayed the same

    # Large label (>= floor): only fires at >= drift_pct.
    breaches = _check_per_label_drift(
        prev_counts={"Point": 100},
        current_counts={"Point": 80},  # 20% drop — under 40% threshold
        floor=10, drift_pct=0.4,
    )
    assert breaches is None  # 20% < 40%, no breach

    # Large label with >= drift_pct drop fires.
    breaches = _check_per_label_drift(
        prev_counts={"Point": 100},
        current_counts={"Point": 50},  # 50% drop — over 40% threshold
        floor=10, drift_pct=0.4,
    )
    assert breaches is not None
    assert breaches["Point"]["drop_pct"] == 50.0

    # Label not in current counts → drop to 0 (100% drop) fires.
    breaches = _check_per_label_drift(
        prev_counts={"Invitation": 3},
        current_counts={},
        floor=10, drift_pct=0.4,
    )
    assert breaches is not None
    assert breaches["Invitation"]["drop_pct"] == 100.0

    # No previous counts → no breaches.
    breaches = _check_per_label_drift(
        prev_counts={},
        current_counts={"Point": 100},
    )
    assert breaches is None

    # Label grew → no breach.
    breaches = _check_per_label_drift(
        prev_counts={"Invitation": 3},
        current_counts={"Invitation": 5},
        floor=10, drift_pct=0.4,
    )
    assert breaches is None


# ── #8660: the per-label guard reads the #3912 repair stamp ─────────────────


def test_explain_repair_stamped_breaches_unit():
    """The attribution rule: a repair explains ONLY an `OnboardingStep` drop no
    larger than the number of repairs that COMPLETED since the baseline —
    nothing else.

    Pure unit pin on the rule, so the integration tests below can be read as
    end-to-end evidence for it rather than as the rule's only statement.
    """
    step_drop = {"OnboardingStep": {"previous": 4, "now": 3, "drop_pct": 25.0}}

    # The production shape: 4 → 3 OnboardingStep, one repair landed since the
    # baseline.
    assert _explain_repair_stamped_breaches(
        step_drop, repairs_since_baseline=1) == step_drop

    # A label the repair says NOTHING about is never explained, however equal
    # the numbers look — the rule is scoped to the repair's own datum.
    assert _explain_repair_stamped_breaches(
        {"Invitation": {"previous": 4, "now": 3}},
        repairs_since_baseline=1) == {}

    # A drop LARGER than the repairs that landed stays unexplained, so the
    # guard fires on the residual.
    assert _explain_repair_stamped_breaches(
        {"OnboardingStep": {"previous": 6, "now": 3}},
        repairs_since_baseline=1) == {}

    # NO repair has landed since the baseline → nothing is explained. This is
    # the #8660 permanent-free-pass guard: once the baseline absorbs a repair,
    # the count window closes and the next one-node loss fires.
    assert _explain_repair_stamped_breaches(
        step_drop, repairs_since_baseline=0) == {}

    # A drop SMALLER than the count is still explained: the census is a NET
    # count, so a coincident `OnboardingStep` addition (or a repair whose prune
    # took only one node where several landed) leaves a smaller delta. An
    # equality rule here would re-fire #8660.
    assert _explain_repair_stamped_breaches(
        {"OnboardingStep": {"previous": 5, "now": 4}},
        repairs_since_baseline=2) == {
            "OnboardingStep": {"previous": 5, "now": 4}}

    # Mixed breaches split: the repaired label explains, the other still fires.
    explained = _explain_repair_stamped_breaches(
        {**step_drop, "Invitation": {"previous": 5, "now": 3}},
        repairs_since_baseline=1)
    assert set(explained) == {"OnboardingStep"}


def test_count_stamped_repairs_reads_the_stamp(shared_proj):
    """`count_stamped_repairs` counts COMPLETED #3912 repairs: an
    OnboardingState node that both carries the repair stamp AND whose
    `decide-completed` step node is GONE. A write-ahead stamp whose step node is
    still present removed nothing and is not counted."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        g = proj.db.select_graph(_team_graph("team_x"))
        g.query("MATCH (n) DETACH DELETE n")
        g.query("CREATE (s:OnboardingState {org_id:'team_x', status:'active'})")
        # The stamp's exact property name comes from the repair writer; a node
        # with OTHER repair properties set is not a stamped repair.
        g.query(
            "MATCH (s:OnboardingState {org_id:'team_x'}) "
            "SET s.decide_completed_removed_reason = 'false-decide-completion'")
        assert count_stamped_repairs(g, "team_x") == 0
        assert count_stamped_repairs(g) == 0

        # A write-ahead stamp with the step node STILL PRESENT (a crash between
        # the edge DELETE and the orphan prune) removed nothing → not counted.
        g.query(
            "MATCH (s:OnboardingState {org_id:'team_x'}) "
            "SET s.decide_completed_removed_at = '2026-09-19T05:31:29Z'")
        g.query(
            "MATCH (s:OnboardingState {org_id:'team_x'}) "
            "CREATE (s)-[:COMPLETED_STEP]->(o:OnboardingStep "
            "{org_id:'team_x', step_id:'decide-completed'})")
        assert count_stamped_repairs(g, "team_x") == 0

        # The prune lands — the repair is now complete and counts.
        g.query(
            "MATCH (o:OnboardingStep "
            "{org_id:'team_x', step_id:'decide-completed'}) DELETE o")
        assert count_stamped_repairs(g, "team_x") == 1
        assert count_stamped_repairs(g) == 1
        # Scoping: a stamp on another org's node is not this org's repair.
        assert count_stamped_repairs(g, "team_other") == 0

        # `newer_than` — the #8660 migration fallback for a baseline written
        # before the count was recorded: only a stamp STRICTLY after the bound
        # counts, and an unparseable bound counts nothing (fail-closed).
        assert count_stamped_repairs(
            g, "team_x", newer_than="2026-09-19T05:00:00+00:00") == 1
        assert count_stamped_repairs(
            g, "team_x", newer_than="2026-09-19T06:00:00+00:00") == 0
        assert count_stamped_repairs(
            g, "team_x", newer_than="not-a-timestamp") == 0


def _seed_repair_shape(proj) -> tuple:
    """Seed the #4132–#4135 production shape: 20 Point + 1 OnboardingState +
    a 4-node `OnboardingStep` set whose `decide-completed` step the repair can
    target, and return (registry handle, team graph handle).

    The baseline is taken BEFORE the repair, so the sweep sees the audited
    deletion as the cross-run drift it is in production.
    """
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    team_g = proj.db.select_graph(_team_graph("team_x"))
    team_g.query("MATCH (n) DETACH DELETE n")
    for i in range(20):
        team_g.query("CREATE (p:Point {id:$id})", params={"id": f"pt-{i}"})
    team_g.query(
        "CREATE (s:OnboardingState {org_id:'team_x', status:'active'})")
    for i in range(3):
        team_g.query(
            "CREATE (o:OnboardingStep {org_id:'team_x', step_id:$sid})",
            params={"sid": f"step-{i}"})
    # The decide-completed step, reachable by the COMPLETED_STEP edge the
    # repair matches on — otherwise `remove_decide_completed_edge` has nothing
    # to remove and writes no stamp.
    team_g.query(
        "MATCH (s:OnboardingState {org_id:'team_x'}) "
        "CREATE (s)-[:COMPLETED_STEP]->(o:OnboardingStep "
        "{org_id:'team_x', step_id:'decide-completed'})")
    return reg, team_g


def _apply_stamped_repair(team_g) -> None:
    """Apply the REAL audited #3912 repair — ``remove_decide_completed_edge``,
    the function PR #4152 runs — so the stamp is written by its writer, in its
    write-ahead order, with its own timestamp."""
    assert remove_decide_completed_edge(
        team_g, "team_x", reason="false-decide-completion") is True


def test_sweep_stamped_repair_explains_label_drop(shared_proj):
    """#8660: a STAMPED `OnboardingStep` removal is reported as explained, the
    just-uploaded archive is kept, and the baseline ADVANCES.

    This is the production shape of #4132–#4135: PR #4152 deleted unearned
    `decide-completed` OnboardingStep nodes and stamped the removal on the
    OnboardingState node, precisely so a later reader could tell a repaired org
    from one that never reached the step. The drift guard counted labels only,
    so it fired DATA_LOSS_CANDIDATE, deleted the just-uploaded archive, and —
    because a fire returns before the state write — re-fired on every sweep,
    deleting each sweep's archive until a human re-baselined by hand.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, _g = _seed_repair_shape(proj)

        res1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res1["results"]["team_x"]["status"] == "backed_up"
        assert read_org_state(store, "team_x")["label_counts"]["OnboardingStep"] == 4
        baseline_archives = list_backups(store, "team_x", "default")

        # Apply the audited repair on top of the baseline.
        _apply_stamped_repair(proj.db.select_graph(_team_graph("team_x")))

        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org_res = res2["results"]["team_x"]

        # (1) ATTRIBUTED, not loss.
        assert org_res["status"] == "backed_up", org_res
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE"
                       for i in res2["incidents"])
        explained = org_res["label_drift_explained"]["OnboardingStep"]
        assert (explained["previous"], explained["now"]) == (4, 3)

        # (2) NO destructive re-fire: this sweep's archive survives.
        after = list_backups(store, "team_x", "default")
        assert len(after) == len(baseline_archives) + 1, (
            "the accepted archive was deleted — the destructive re-fire is back")

        # (3) The baseline ADVANCED, so the same explained drop cannot re-fire
        #     on the next sweep — and it now records the repair count, which is
        #     what closes the count window.
        state3 = read_org_state(store, "team_x")
        assert state3["label_counts"]["OnboardingStep"] == 3
        assert state3["completed_repairs"] == 1

        # (4) …and the guard is NOT blinded: a drop LARGER than the repairs
        #     that landed since the baseline still fires. The baseline already
        #     absorbed the repair (`completed_repairs` = 1 at the baseline), so
        #     a two-node loss measured from it is data loss, not a repair.
        q = proj.db.select_graph(_team_graph("team_x")).query
        q("MATCH (o:OnboardingStep {org_id:'team_x', step_id:'step-1'}) DELETE o")
        q("MATCH (o:OnboardingStep {org_id:'team_x', step_id:'step-2'}) DELETE o")
        res3 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org_res3 = res3["results"]["team_x"]
        assert org_res3["status"] == "data_loss_candidate", org_res3
        inc = next(i for i in res3["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert "OnboardingStep" in inc["detail"]["label_breaches"]


def test_sweep_half_repaired_org_prune_is_explained(shared_proj):
    """#8660: a repair that was interrupted BETWEEN its stamp and its orphan
    prune, and whose prune lands after an intervening baseline, is still
    explained when the label does drop.

    The stamp is write-ahead; the edge DELETE and the orphan prune are separate
    round trips, so a crash between them leaves a stamped org whose
    `decide-completed` step node is STILL PRESENT (a sweep in that state sees
    no drop and advances the baseline), and a later retry
    (`repair_false_decide_completion` → `_prune_orphan_decide_step`) finishes
    the prune WITHOUT touching the stamp. The attribution must still explain
    that drop — it is the repair's own removal — or the guard re-fires forever
    on a half-repaired org, which is the #8660 failure mode. This is WHY the
    window is the completed-repair COUNT delta and not a stamp/newer-than-
    baseline TIMESTAMP: the stamp here is older than the intervening baseline,
    so a timestamp window would exclude it and re-fire.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, _g = _seed_repair_shape(proj)

        res1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res1["results"]["team_x"]["status"] == "backed_up"

        # The repair's write-ahead stamp + edge removal, then a crash BEFORE
        # the orphan prune — the step node survives.
        team_g = proj.db.select_graph(_team_graph("team_x"))
        team_g.query(
            "MATCH (s:OnboardingState {org_id:'team_x'})"
            "-[e:COMPLETED_STEP]->(o:OnboardingStep "
            "{org_id:'team_x', step_id:'decide-completed'}) "
            "SET s.decide_completed_removed_at = '2026-09-19T05:31:29Z' "
            "DELETE e")

        # The intervening sweep sees NO label drop (the node is still there) and
        # advances the baseline past the stamp.
        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res2["results"]["team_x"]["status"] == "backed_up"
        state2 = read_org_state(store, "team_x")
        assert state2["label_counts"]["OnboardingStep"] == 4
        # The stamp is write-ahead: with the step node still present the repair
        # has NOT completed and is not in the baseline.
        assert state2["completed_repairs"] == 0

        # The retry's prune lands, with no re-stamp.
        team_g.query(
            "MATCH (o:OnboardingStep {org_id:'team_x', step_id:'decide-completed'}) "
            "DELETE o")
        res3 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org_res3 = res3["results"]["team_x"]
        assert org_res3["status"] == "backed_up", org_res3
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res3["incidents"])
        state3 = read_org_state(store, "team_x")
        assert state3["label_counts"]["OnboardingStep"] == 3
        assert state3["completed_repairs"] == 1


def test_sweep_recurring_single_node_loss_fires(shared_proj):
    """#8660: a completed repair must NOT become a permanent free pass for the
    `OnboardingStep` label.

    Once a sweep absorbs a repair's drop and advances the baseline, the
    completed-repair count is part of that baseline. A LATER one-node loss is a
    fresh drop with `repairs_since_baseline == 0`, so it fires — otherwise a
    repaired org could be drained one node per sweep with no incident and no
    archive to restore from. This is the exact case a bare (unwindowed) count
    gets wrong.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, _g = _seed_repair_shape(proj)

        res1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res1["results"]["team_x"]["status"] == "backed_up"

        # The real audited repair lands between the two sweeps and is absorbed.
        _apply_stamped_repair(proj.db.select_graph(_team_graph("team_x")))
        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res2["results"]["team_x"]["status"] == "backed_up"
        assert read_org_state(store, "team_x")["completed_repairs"] == 1

        # A NEW one-node loss, measured from the post-repair baseline, is data
        # loss — the window is closed, so it is NOT re-explained.
        proj.db.select_graph(_team_graph("team_x")).query(
            "MATCH (o:OnboardingStep {org_id:'team_x', step_id:'step-1'}) "
            "DELETE o")
        res3 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org_res3 = res3["results"]["team_x"]
        assert org_res3["status"] == "data_loss_candidate", org_res3
        assert "label_drift_explained" not in org_res3
        inc = next(i for i in res3["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert (inc["detail"]["label_breaches"]["OnboardingStep"]
                ["previous"], inc["detail"]["label_breaches"]
                ["OnboardingStep"]["now"]) == (3, 2)


def test_sweep_legacy_baseline_explains_a_repair_completed_after_it(shared_proj):
    """#8660 migration: the #4132–#4135 shape — a baseline written BEFORE the
    repair, with no `completed_repairs` field (every production baseline at
    deploy time). The repair's drop must be EXPLAINED (this pins the OUTCOME:
    the alternative — treating an absent count as "unknown" and failing closed
    — would re-fire the very incident the fix targets) and the field recorded,
    so the fallback is not consulted again.

    The no-over-explanation half of the fallback is pinned by
    `..._does_not_mask_a_later_loss` and `..._without_updated_at_closes_the_window`.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, team_g = _seed_repair_shape(proj)
        _apply_stamped_repair(team_g)  # node gone; stamp = now
        # A pre-#8660 baseline: count 4 (the repair had not landed) and a stamp
        # FORWARD of the repair — the baseline predates it.
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 25,
                "label_counts": {"Point": 20, "OnboardingState": 1,
                                  "OnboardingStep": 4},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res["incidents"])
        state = read_graph_state(store, "team_x", "default")
        assert state["completed_repairs"] == 1
        assert state["label_counts"]["OnboardingStep"] == 3


def test_sweep_legacy_baseline_does_not_mask_a_later_loss(shared_proj):
    """#8660 migration, the OTHER direction: a pre-#8660 baseline whose
    `updated_at` is AFTER the repair's stamp already reflects that repair, so
    the count must NOT be credited to this sweep. A fresh one-node loss fires.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, team_g = _seed_repair_shape(proj)
        _apply_stamped_repair(team_g)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 24,
                "label_counts": {"Point": 20, "OnboardingState": 1,
                                  "OnboardingStep": 3},
                "updated_at": "2999-01-01T00:00:00+00:00",  # after the stamp
            }).encode(),
        )
        team_g.query(
            "MATCH (o:OnboardingStep {org_id:'team_x', step_id:'step-1'}) "
            "DELETE o")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res["results"]["team_x"]["status"] == "data_loss_candidate", \
            res["results"]["team_x"]
        assert "completed_repairs" not in read_graph_state(
            store, "team_x", "default"), (
            "a fire must not advance the baseline")


def test_sweep_legacy_baseline_without_updated_at_closes_the_window(shared_proj):
    """#8660 migration: a baseline with NEITHER a repair count NOR a usable
    `updated_at` has no reference for the window, so the window is CLOSED and a
    drop fires (fail-closed) rather than being explained by every historical
    repair.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, team_g = _seed_repair_shape(proj)
        _apply_stamped_repair(team_g)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 24,
                "label_counts": {"Point": 20, "OnboardingState": 1,
                                  "OnboardingStep": 3},
            }).encode(),
        )
        team_g.query(
            "MATCH (o:OnboardingStep {org_id:'team_x', step_id:'step-1'}) "
            "DELETE o")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res["results"]["team_x"]["status"] == "data_loss_candidate", \
            res["results"]["team_x"]


def test_split_structural_label_breaches_unit():
    """#12136 (1): only LABEL-WIDE skip labels are structurally excluded.

    The migration is limited to what the CURRENT predicate PROVES. A label in
    `_EXPORT_SKIP_LABELS` can never appear in the census (the predicate excludes
    any node carrying it), so a baseline that has one is provably pre-#8595 and
    its `n → 0` is an artefact of the baseline's definition, not a loss. A
    MIXED label such as `Meta` is NOT structural: the predicate drops `Meta`
    only when its `key` is a skip key, so a legacy `Meta: 1` may have been real
    content and must still fire.
    """
    structural, content = backup_sweep._split_structural_label_breaches({
        "EpMeta": {"previous": 1, "now": 0},
        "GraphEventMeta": {"previous": 2, "now": 0},
        "TeamMeta": {"previous": 1, "now": 0},
        "Meta": {"previous": 1, "now": 0},
        "Point": {"previous": 5, "now": 1},
    })
    assert set(structural) == {"EpMeta", "GraphEventMeta", "TeamMeta"}
    # `Meta` rides with the CONTENT labels — the withdrawn measurement is not
    # resurrected by a migration rule (#12136 §1–§3).
    assert set(content) == {"Meta", "Point"}
    assert backup_sweep._split_structural_label_breaches({}) == ({}, {})


def test_label_counts_provenance_digest_is_a_function_of_the_recorded_fields(
        monkeypatch):
    """#12136 (2): the provenance stamp names the content definition, and its
    digest is reproducible FROM the record — not from process state.

    A salted builtin `hash()` would differ between the writing process (the
    sweep) and a later re-baseline in another worker for the SAME definition,
    so every run would read a false definition change.

    ⛔ The whitespace half is asserted on the IMPLEMENTATION's input (the module
    global), not on a helper that normalises its own argument: that shape is
    identity and would pass just as happily against a raw-hash implementation
    (review P2 — the first version of this test had exactly that defect).
    """
    prov = backup_sweep._label_counts_provenance()
    assert prov["digest"] == backup_sweep._label_counts_provenance()["digest"]
    # Recomputed independently from the PERSISTED fields — the property a
    # consumer relies on: same record ⇒ same digest.
    canonical = json.dumps(
        {"query": " ".join(prov["query"].split()),
         "predicate": " ".join(prov["predicate"].split()),
         "skip_labels": prov["skip_labels"],
         "meta_keys": prov["meta_keys"]},
        sort_keys=True, separators=(",", ":"),
    )
    assert prov["digest"] == hashlib.sha256(canonical.encode()).hexdigest()[:32]
    from tortoise.hosted_api import _EXPORT_SKIP_LABELS, _EXPORT_SKIP_META_KEYS
    assert prov["skip_labels"] == sorted(_EXPORT_SKIP_LABELS)
    assert prov["meta_keys"] == sorted(_EXPORT_SKIP_META_KEYS)
    assert "$skip_labels" in prov["predicate"]
    # The QUERY is a second, independent definition of "content" (its UNWIND /
    # grouping semantics are not in the predicate text) — so it must move the
    # digest, or a filter added there would read as a loss and re-open the
    # forever-firing class (review P3).
    original_query = backup_sweep._LABEL_COUNT_QUERY
    # …and it is hashed WHITESPACE-NORMALISED, like the predicate: a reflow must
    # not buy a definition-change sweep. Asserted on the implementation's OWN
    # input (the module global), so a raw-hash regression on the query half is
    # caught — the query currently normalises to itself, so a helper-based
    # assertion would be identity.
    monkeypatch.setattr(
        backup_sweep, "_LABEL_COUNT_QUERY",
        "\n    " + original_query.replace(" ", "\n    ") + "\n")
    assert backup_sweep._label_counts_provenance()["digest"] == prov["digest"], (
        "a whitespace-only reflow of the census QUERY bought a "
        "definition-change sweep — normalise before hashing")
    monkeypatch.setattr(
        backup_sweep, "_LABEL_COUNT_QUERY",
        original_query.replace(
            "UNWIND labels(n) AS lbl", "UNWIND labels(n) AS lbl WHERE lbl <> 'x'"))
    assert backup_sweep._label_counts_provenance()["digest"] != prov["digest"], (
        "a change to the census QUERY left the digest alone — that definition "
        "change will read as data loss")
    monkeypatch.setattr(backup_sweep, "_LABEL_COUNT_QUERY", original_query)

    # A whitespace-only REFLOW of the multi-line literal is not a definition
    # change, so it must NOT buy a definition-change sweep (which would skip the
    # guard). Mutating the global the helper reads is what makes this a
    # discriminator: a raw-hash implementation yields a different digest here.
    raw = backup_sweep._CONTENT_NODE_PREDICATE
    monkeypatch.setattr(
        backup_sweep, "_CONTENT_NODE_PREDICATE",
        "\n    " + raw.replace(" ", "\n    ") + "\n")
    reflowed = backup_sweep._label_counts_provenance()
    assert reflowed["digest"] == prov["digest"], (
        "a whitespace-only reflow of the predicate bought a definition-change "
        "sweep — normalise before hashing")
    # …while the RECORD keeps the text exactly as declared (it is the
    # human-readable half, and an operator must see what is really in the code).
    assert reflowed["predicate"] == backup_sweep._CONTENT_NODE_PREDICATE
    assert reflowed["predicate"] != raw


def test_sweep_legacy_baseline_structural_label_breach_is_migrated(shared_proj):
    """#12136 (1) — the concrete cause of the red `drive` check.

    A baseline written by the pre-#8595 bare `MATCH (n)` counter carries the
    projection's bookkeeping labels. The current census excludes them, so each
    reads `n → 0` on EVERY sweep: the guard fires, deletes the just-uploaded
    archive, and — because a fire does not write state — re-fires forever. Those
    labels are structurally outside the predicate, so the archive is KEPT and
    the baseline ADVANCES (item 1 of the diagnosis's remedy ordering).
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        # Legacy baseline: the org graph has 1 content node; the baseline
        # additionally counted the projection's own bookkeeping, as the old
        # per-label counter did. `node_count` itself was always the content
        # count (a different query), so it is accurate here — this baseline
        # trips ONLY the per-label guard.
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": 1, "EpMeta": 1,
                                  "GraphEventMeta": 1, "TeamMeta": 1},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]

        # (1) NOT a loss — no incident, no fire.
        assert org_res["status"] == "backed_up", org_res
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE"
                       for i in res["incidents"])

        # (2) The archive SURVIVES — the destructive re-fire is what made the
        #     pool stale (the driver's `newest archive … pool stale`).
        assert len(list_backups(store, "team_x", "default")) == 1

        # (3) The baseline ADVANCED: the structural labels are gone from it, so
        #     the SAME breach cannot re-fire next sweep.
        state = read_graph_state(store, "team_x", "default")
        assert state["label_counts"] == {"Point": 1}
        assert org_res["label_drift_structural_migrated"]["EpMeta"]["now"] == 0

        # (4) …and a SECOND sweep is accepted too (no recurrence).
        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res2["results"]["team_x"]["status"] == "backed_up", \
            res2["results"]["team_x"]
        assert "label_drift_structural_migrated" not in res2["results"]["team_x"]
        assert len(list_backups(store, "team_x", "default")) == 2


def test_sweep_legacy_mixed_structural_breach_still_fires_content_drop(
        shared_proj, caplog):
    """#12136 (1): the migration must not MASK a real drop that lands in the
    same sweep.

    A legacy baseline can carry both a structural label and a content label
    whose count genuinely fell. The fire must still happen, and
    `label_breaches` must name only the content label — a phantom bookkeeping
    entry is never the attributed loss, and its presence never becomes a
    blanket acceptance.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        # `_make_env` leaves ONE content node (`{"Point": 1}`); the baseline
        # below carries TWO, so the sweep sees a genuine 2 -> 1 fall without the
        # test having to mutate the graph (`sdk_privatise`'s untyped-receiver
        # ratchet counts `.query(` sites per source line, so a second cypher
        # site here would red surface-guard for no coverage).
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": 2, "EpMeta": 1},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert set(inc["detail"]["label_breaches"]) == {"Point"}
        assert (inc["detail"]["label_breaches"]["Point"]["previous"],
                inc["detail"]["label_breaches"]["Point"]["now"]) == (2, 1)
        # The migrated part is ATTRIBUTED additively, never left invisible: the
        # triager must be able to see that one of the baseline's entries was
        # pre-#8595 bookkeeping (and that the FIRING set is `Point` alone).
        assert set(inc["detail"]["label_breaches_structural"]) == {"EpMeta"}
        assert "label_breaches_structural" not in inc["detail"]["label_breaches"]
        # A fire still deletes its archive and does NOT advance the baseline.
        assert list_backups(store, "team_x", "default") == []
        # …and the log must not say otherwise: the detection line runs before
        # this outcome is decided, so the "migrated / archive kept / baseline
        # advances" claim belongs to the accept path only (review P2). Without
        # the split, this sweep logged a migration while deleting the archive.
        assert not [r for r in caplog.records
                    if "archive kept, baseline advances" in r.getMessage()]


def test_sweep_legacy_meta_label_breach_still_fires(shared_proj):
    """#12136 (3): the 6 `Meta` breaches are NOT migrated.

    `Meta` is a MIXED label — the predicate excludes it only when the `key` is a
    skip key, so a legacy `Meta: 1` may have been a real content node (a
    `calibration_milestone` marker, or a `Meta` with no key: both CONTENT, per
    the #4233 parity test). Auto-migrating it would advance the baseline past a
    real loss, and the keyed markers the old counter inflated are unprovable
    retroactively. It must keep firing; re-baseline is the operator path.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 2,
                "label_counts": {"Point": 1, "Meta": 1},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert set(inc["detail"]["label_breaches"]) == {"Meta"}
        assert "label_drift_structural_migrated" not in org_res


def test_sweep_stamps_label_counts_provenance(shared_proj):
    """#12136 (2): every accepted write records WHICH content definition
    produced its `label_counts`, so the NEXT definition change is detectable
    instead of being indistinguishable from a 100% loss."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "backed_up"
        state = read_graph_state(store, "team_x", "default")
        assert state[backup_sweep._LABEL_COUNTS_PROVENANCE_KEY] == \
            backup_sweep._label_counts_provenance()
        # The legacy org-level mirror carries the same stamp (same dict).
        assert read_org_state(store, "team_x")[
            backup_sweep._LABEL_COUNTS_PROVENANCE_KEY]["digest"] == \
            state[backup_sweep._LABEL_COUNTS_PROVENANCE_KEY]["digest"]


def test_sweep_unusable_provenance_stamp_reads_as_legacy(shared_proj,
                                                          caplog):
    """#12136 (review P3): a stamp the code cannot USE must read as LEGACY —
    never grant the blanket definition-change reprieve.

    A DICT with no usable digest (`{"digest": None}`, `{"digest": 0}`,
    `{"predicate": …}`) is TRUTHY, so a bare `bool(stamp)` test reads it as a
    DIFFERENT definition and grants the whole-breach-set reprieve: the archive
    is kept but the baseline is re-established OVER a possible real loss. It must
    instead resolve to "no provenance": the breach below is then migrated on the
    STRUCTURAL path (the unstamped route) and `label_drift_provenance_changed` —
    which needs a comparable digest — is absent.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": 1, "EpMeta": 1},
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: {"digest": None},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        assert set(org_res["label_drift_structural_migrated"]) == {"EpMeta"}, org_res
        assert "label_drift_provenance_changed" not in org_res, org_res
        # The counterpart of the mixed-breach assertion: on the ACCEPT path the
        # migration really happened, so the log says so (review P2 — the claim
        # moved here from the detection site, which fires before the outcome).
        assert [r for r in caplog.records
                if "archive kept, baseline advances" in r.getMessage()]


def test_sweep_non_dict_state_fields_do_not_error(shared_proj):
    """#12136 (review P3): a truthy NON-DICT in either state field must not raise
    out of the sweep.

    `state.json` is operator-writable and `read_graph_state` does not type-check,
    so `label_counts_provenance` and `label_counts` can be a string or a list.
    Unhandled they raise BEFORE the dump (`.get` / `.items()`), and per-graph
    isolation turns EVERY sweep of that graph into `status: error` with no state
    write — a graph that never backs up again. Both are normalised instead: the
    stamp to "no provenance", the census to "no baseline census" (so the
    per-label guard has nothing to compare, which is all it can honestly do).
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": [1],
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: "not-a-dict",
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        assert "label_drift_provenance_changed" not in org_res, org_res
        # The accepted sweep still re-stamps, so the defect cannot persist.
        assert read_graph_state(store, "team_x", "default")[
            backup_sweep._LABEL_COUNTS_PROVENANCE_KEY]["digest"] == \
            backup_sweep._label_counts_provenance()["digest"]


def test_sweep_uncoercible_state_fields_do_not_error(shared_proj):
    """#12136 (review P3): corrupt LEAF values in `state.json` must not raise
    either — the container being a dict is not enough.

    `read_graph_state` type-checks nothing, so `node_count` can be `"abc"` or
    `Infinity` (`int()` → ValueError / **OverflowError**, which the first guard
    did not catch — the JSON decoder accepts `Infinity`), and a census can be a
    dict of non-numbers (`_check_per_label_drift`'s `prev_n <= 0` → TypeError).
    Either raise becomes `status: error` through per-graph isolation, with no
    state write, so the corrupt value survives and every later sweep repeats it —
    a graph that never backs up again. Both normalise to "no usable prior
    count/census", and the accepted sweep re-stamps, so the corruption heals.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": float("inf"),
                "label_counts": {"Point": "abc"},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        state = read_graph_state(store, "team_x", "default")
        assert state["node_count"] == 1, state
        assert state["label_counts"] == {"Point": 1}, state


def test_sweep_corrupt_node_count_still_accuses_the_census(shared_proj):
    """#12136 (review P2): an unreadable `node_count` must not turn a real
    per-label finding into a destroyed archive plus an error.

    The prior COUNT and the prior CENSUS are coerced independently, so a
    baseline can yield `prev_node_count = 0` with a perfectly usable census. That
    combination used to divide by zero while building the incident detail —
    AFTER `_delete_uploaded` had already destroyed this run's archive — so the
    finding was swallowed, no incident was filed, no state was written, and the
    next sweep repeated all of it. The archive is now deleted last and
    `overall_drop_pct` is `None` when there is no prior count to divide by: the
    per-label breach is still a breach.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": "abc",
                "label_counts": {"Point": 10},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["overall_drop_pct"] is None, inc["detail"]
        # ⛔ The prior TOTAL was unreadable, so it is reported UNKNOWN, never as
        # the coerced `0` — `previous: 0` beside `now: 1` reads as growth from
        # empty inside a DATA_LOSS_CANDIDATE (#12136 review round 3).
        assert inc["detail"]["previous"] is None, inc["detail"]
        assert inc["detail"]["previous_unreadable"] is True, inc["detail"]
        assert (inc["detail"]["label_breaches"]["Point"]["previous"],
                inc["detail"]["label_breaches"]["Point"]["now"]) == (10, 1)


def test_sweep_unparsable_state_object_with_a_total_wipe_still_fires(shared_proj):
    """#12136 (review round 3): the UNPARSABLE baseline is the shape that looks
    ABSENT, and a total wipe behind it must not be skipped as steady-0.

    `_read_json` collapses a truncated/partial `state.json` to `{}` — the same
    value a graph with no baseline yields — so `node_count_unreadable` (a FIELD
    test) is False for it. The `empty_skipped` arm returns before the state
    write, so without this arm a wiped graph whose baseline is unparsable files
    nothing on THIS sweep or on any later one, and `empty_skipped` is not
    `error`, so `graph_error_streaks` / `status: degraded` do not carry it
    either. `_state_object_present_but_unparsable` already distinguishes the two; the empty arm
    must consult it.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        # EMPTY graph (`seed_point=False`) + a truncated write: PRESENT,
        # non-empty, not JSON — no `DETACH DELETE` needed, and none added, since
        # the untyped-receiver ratchet counts `.query(` sites per source line.
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(_graph_state_key("team_x", "default"), b"{")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["now"] == 0, inc["detail"]
        assert inc["detail"]["previous"] is None, inc["detail"]
        assert inc["detail"]["drop_pct"] is None, inc["detail"]
        assert inc["detail"]["previous_unreadable"] is True, inc["detail"]
        # The corrupt object is left in place (a fire does not write state), so
        # the operator's remedy is a re-baseline — the same contract as every
        # other data-loss candidate.
        assert store.download(_graph_state_key("team_x", "default")) == b"{"


@pytest.mark.parametrize("bad_count", ["abc", None, [1], -3, True])
def test_sweep_corrupt_node_count_with_a_total_wipe_still_fires(
        shared_proj, caplog, bad_count):
    """#12136 (review round 2): an UNREADABLE prior count must not silence a
    total wipe.

    `_coerce_state_count` reads a present-but-unusable value as
    `prev_node_count == 0`, and the `>0 → 0` transition guard is gated on
    `prev_node_count > 0` — so a corrupt count turned a total wipe into the
    benign `empty_skipped` signal. That branch returns BEFORE the `state.json`
    write, so the corrupt value is never replaced and the graph is skipped
    silently on EVERY later sweep: `empty_skipped` is not `error`, so
    `graph_error_streaks` / `status: degraded` do not carry it either.

    PRESENT-but-unusable is not the same condition as ABSENT (a new org with no
    baseline at all, which is legitimately steady-0 and stays silent): the first
    is a possible 100% loss we cannot quantify, the second is a graph that has
    never held anything.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": bad_count,
                "label_counts": {"Point": 1},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        # The graph is EMPTY (`seed_point=False`) against a baseline that says it
        # held a Point: the 100%-loss shape the guard exists for.
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["now"] == 0, inc["detail"]
        assert inc["detail"]["previous_unreadable"] is True, inc["detail"]
        # The prior total is UNKNOWN, so neither a fabricated 0 nor a
        # fabricated 100% drop may be reported as if it were measured.
        assert inc["detail"]["previous"] is None, inc["detail"]
        assert inc["detail"]["drop_pct"] is None, inc["detail"]


def test_sweep_census_only_baseline_counts_as_present(shared_proj):
    """#12136 (review round 4): a census WITHOUT a `node_count` key is a baseline.

    No writer in the tree omits `node_count` (sweep and re-baseline both write
    it), so this is the out-of-band shape the coercion exists for — and it was
    the one silent total wipe left: the count key is absent, so the
    present-but-unreadable arm did not fire, the unparsable-state warning needs
    `not prior`, and `empty_skipped` returns before the state write. Nothing at
    all was reported for a graph whose baseline demonstrably recorded content.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "label_counts": {"Point": 10},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["previous_unreadable"] is True, inc["detail"]
        assert inc["detail"]["previous"] is None, inc["detail"]


def test_sweep_census_only_bookkeeping_baseline_counts_as_present(shared_proj):
    """#12136: a census whose ONLY labels are bookkeeping is still recorded content.

    FAIL VALUE: the `or bool(raw_census)` disjunct of `node_count_unreadable`
    removed (`or False`).

    THE FIXTURE REACHES IT, and it is the ONE shape that disjunct alone covers —
    measured by mutating it. The sibling
    `test_sweep_census_only_baseline_counts_as_present` uses `{"Point": 10}`,
    which the SEPARATE `content_census_without_a_total` arm already reaches (any
    label outside `content_labels` — `{EpMeta, GraphEventMeta, TeamMeta, Meta}` —
    is a content label there), so that test stays green with the disjunct gone.
    A census of ONLY `EpMeta` keeps every label inside `content_labels`, so
    nothing else makes the prior total unreadable: without the disjunct a 0-node
    sweep returns `empty_skipped` with NO incident and NO warning, and because
    that branch returns before the state write the silence repeats forever.

    The intent is the documented one — "ANY recorded census counts as content,
    usable or not" — so the prior total is UNKNOWN (reported `previous: null`),
    never a fabricated 0.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "label_counts": {"EpMeta": 1},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["previous_unreadable"] is True, inc["detail"]
        assert inc["detail"]["previous"] is None, inc["detail"]


@pytest.mark.parametrize("census", [None, [], 0, "", False])
def test_sweep_falsy_census_is_still_a_recorded_baseline(shared_proj, census):
    """#12136 (review round 8): a FALSY but PRESENT census is still a baseline.

    The arm tested `bool(raw_census)`, so `{"label_counts": null | [] | 0 | ""
    | false}` read as "no prior total": an empty graph returned
    `empty_skipped` with no incident, forever (that branch returns before the
    state write). Four of those shapes ALSO fired the `elif unusable_fields`
    warning, whose closing line promises "An unreadable prior COUNT on a 0-node
    sweep is reported as DATA_LOSS_CANDIDATE, never skipped as steady-0" — the
    operator's signal contradicted the outcome, which is what makes this a
    defect rather than a gap. Key presence is the rule the sibling test pins for
    the truthy half.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({"label_counts": census}).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["previous"] is None, inc["detail"]
        assert inc["detail"]["previous_unreadable"] is True, inc["detail"]
        assert inc["detail"]["drop_pct"] is None, inc["detail"]


def test_sweep_empty_census_object_is_silent_not_corrupt(shared_proj, caplog):
    """#12136 (review round 9): `{"label_counts": {}}` is COMPLETE, not corrupt.

    It differs from the falsy shapes above in the one way that matters: the
    coercer returns `({}, [])` — zero usable entries AND zero dropped, i.e. a
    readable census that records no content, exactly like an absent key. Key
    PRESENCE as the test therefore manufactured a `DATA_LOSS_CANDIDATE` (with
    `previous_unreadable`) on a healthy empty graph that re-fired hourly, while
    the corruption warning called a complete census "not readable … dropped:
    none". The shape no writer emits (both persist `node_count` alongside), so
    this pins the out-of-band reading an operator would hand-write for "nothing
    here".
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({"label_counts": {}}).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "empty_skipped", (
            res["results"]["team_x"])
        assert res["incidents"] == [], res["incidents"]
        assert not [r for r in caplog.records if "not readable" in r.getMessage()]


def test_sweep_unusable_census_only_baseline_counts_as_present(shared_proj):
    """#12136 (review round 5): a CORRUPT census is still a recorded baseline.

    `node_count_unreadable` first keyed the census arm on `prev_label_counts`
    (the USABLE census), so `{"label_counts": ["Point"]}` with no `node_count`
    key — a census that is present but uncountable — looked like no baseline at
    all: an empty sweep returned `empty_skipped` with no incident, and, since
    that arm returns before the state write, the corrupt object was never
    replaced, so the graph was skipped on every later sweep as well. The
    `elif unusable_fields` warning DID fire — and its closing line promised
    exactly the incident the code then failed to file, which is what made this
    shape worth a round: the operator's signal contradicted the outcome. `raw_census` (truthy for any recorded census, usable or not)
    is what "the baseline recorded content" means.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({"label_counts": ["Point"]}).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "data_loss_candidate", (
            res["results"]["team_x"])
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["previous"] is None, inc["detail"]
        assert inc["detail"]["previous_unreadable"] is True, inc["detail"]


def test_sweep_empty_graph_with_no_baseline_stays_silent(shared_proj):
    """The ABSENT case must stay `empty_skipped` (the corruption fix must not
    turn every brand-new org into an incident)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)  # EMPTY, no state
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "empty_skipped"
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE"
                       for i in res["incidents"])


def test_sweep_empty_graph_with_a_healthy_zero_baseline_stays_silent(shared_proj):
    """#12136 (review round 5): steady-0 with a READABLE `node_count: 0` is silent.

    The 0-node path has two must-stay-silent shapes, and only the ABSENT one was
    pinned: `test_sweep_empty_graph_with_no_baseline_stays_silent` covers a graph
    with no `state.json`, while `test_sweep_zero_baseline_is_healthy_not_corrupt`
    seeds `node_count: 0` on a graph that HAS a node — so it exits at `backed_up`
    and never reaches the empty branch, pinning the warning's absence rather than
    the silence.

    This is exactly the baseline a re-baseline of an empty graph produces
    (`count_data_nodes` → 0), so the arm that fires for a corrupt count must not
    fire for a healthy zero — and it is the arm every review round of this PR has
    been one edit away from breaking.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)  # EMPTY graph
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 0,
                "label_counts": {},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "empty_skipped"
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE"
                       for i in res["incidents"])
        # A fire would not have touched state; this is the accepted-path check
        # that the sweep did not rewrite it either (empty_skipped returns first).
        assert read_graph_state(store, "team_x", "default")["node_count"] == 0


def test_sweep_meta_beside_a_zero_count_is_flagged_not_accused(shared_proj,
                                                             caplog):
    """#12136 (review round 12, P2): the `Meta` mask is traded for a signal.

    A keyed FTS marker and a CONTENT `Meta` wiped while the census was read are
    indistinguishable beside `node_count: 0` (the count and the census are two
    round trips, count first), so the arm cannot accuse without re-minting an
    hourly false incident on the chronic-empty legacy population. It therefore
    stays silent AND warns, so a possibly-masked loss is greppable.
    """
    with tempfile.TemporaryDirectory():
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({"node_count": 0, "label_counts": {"Meta": 1}}).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "empty_skipped", (
            res["results"]["team_x"])
        assert [r for r in caplog.records
                if "POSSIBLY MASKED" in r.getMessage()], (
            [r.getMessage() for r in caplog.records])

    # ⛔ …and NOT when the sweep accuses: the same baseline on a graph that has
    # CONTENT breaches `Meta` 1 -> 0 through the per-label guard, which deletes
    # this run's archive — a warning saying "accepts the graph as steady-0"
    # would invert the signal in exactly that run (review round 13).
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = _make_env(None, shared_proj)  # 1 content node -> Meta 1 -> 0
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({"node_count": 0, "label_counts": {"Meta": 1}}).encode(),
        )
        caplog.clear()
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "data_loss_candidate", (
            res["results"]["team_x"])
        assert not [r for r in caplog.records
                    if "POSSIBLY MASKED" in r.getMessage()], (
            [r.getMessage() for r in caplog.records])


@pytest.mark.parametrize("census,expected", [
    ({"Point": 10}, "data_loss_candidate"),
    # ⛔ the exclusion is load-bearing: a chronic-empty legacy graph whose
    # baseline carries ONLY bookkeeping labels must stay silent, or the fix
    # re-mints the hourly false incident this PR exists to end.
    ({"EpMeta": 1}, "empty_skipped"),
    # `Meta` is the OTHER half of the same predicate (`_EXPORT_SKIP_META_KEYS`,
    # keyed). It is NOT a proof — a content `Meta` written between the count and
    # the census lands in exactly this shape — so the arm stays silent (the
    # chronic-empty legacy population must not fire hourly) and WARNS instead;
    # the masked case is greppable, not silent. See
    # `test_sweep_meta_beside_a_zero_count_is_flagged_not_accused`.
    ({"Meta": 1}, "empty_skipped"),
    # A DROPPED content entry is recorded content: `{"Point": null}` coerces to
    # `{}` with `dropped == ["Point"]`, so the shape must fire like the readable
    # `{"Point": 1}` above — otherwise the coerced half reads as steady-0.
    ({"Point": None}, "data_loss_candidate"),
    # …but only an ENTRY-level refusal: a refused bookkeeping entry stays silent
    # (the chronic-empty population), and a NON-OBJECT census is refused as a
    # whole — its sentinel is not a label, and at a readable total of 0 there is
    # no content to lose, so that shape is `steady-0` too.
    ({"EpMeta": None}, "empty_skipped"),
    (None, "empty_skipped"),
])
def test_sweep_zero_count_beside_a_content_census_is_unknown(shared_proj, census,
                                                             expected):
    """#12136 (review round 10, P3): `node_count: 0` beside content is corrupt.

    `count_data_nodes` and `query_label_counts` are independent round trips, so
    a re-baseline racing an import persists `node_count: 0` with a non-empty
    census. The count is USABLE, so no other arm sees it: an empty sweep read
    the baseline as `steady-0`, returned before the state write, and the miss
    was permanent — a possible total wipe reported forever as nothing.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({"node_count": 0, "label_counts": census}).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == expected, (
            res["results"]["team_x"], res["incidents"])
        if expected == "data_loss_candidate":
            inc = next(i for i in res["incidents"]
                       if i["kind"] == "DATA_LOSS_CANDIDATE")
            assert inc["detail"]["previous"] is None, inc["detail"]
            assert inc["detail"]["previous_unreadable"] is True, inc["detail"]
            # …and the derived percentage too: `drop_pct: 100` beside a null
            # prior is the fabricated "wipe from empty" this arm exists to
            # prevent, and it is the one field no other test pins.
            assert inc["detail"]["drop_pct"] is None, inc["detail"]


def test_sweep_parsed_empty_graph_key_does_not_mask_a_corrupt_mirror(shared_proj):
    """#12136 (review P2 on `e3c8e5f9ee`): the probe must walk the READ's chain.

    `read_graph_state` returns the first key that parses to a TRUTHY dict and
    only THEN falls through to the org mirror. The probe returned on the first
    key that merely DOWNLOADED, so this shape disagreed with the read:
    `graph = b"{}"` (parsed-empty ⇒ the read falls through), `mirror = b"{"`
    (truncated) ⇒ the read gets `{}` from the mirror and returns it, while the
    probe stopped at the per-graph key and reported `False`. `prior` was falsy
    with `unusable_fields` False, so a 0-node sweep took `empty_skipped` in
    silence on every later sweep — that branch never writes state, so the
    corrupt mirror was never replaced.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(_graph_state_key("team_x", "default"), b"{}")
        store.upload(f"{backup_sweep._TEAM_STATE_PREFIX}team_x/state.json", b"{")
        assert backup_sweep.read_graph_state(store, "team_x", "default") == {}
        assert backup_sweep._state_object_present_but_unparsable(
            store, "team_x", "default") is True
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "data_loss_candidate", (
            res["results"]["team_x"])


def test_state_object_probe_does_not_claim_presence_on_a_storage_fault(
        shared_proj):
    """#12136 (review round 5): presence-UNKNOWN must not be reported as PRESENT.

    The probe used to answer `True` for any non-`KeyError` download
    failure. That fed `state_object_unparsable` → `prior_total_unknown` → a
    `DATA_LOSS_CANDIDATE` on a 0-node sweep, so ONE transient GET on the legacy
    mirror minted a P0-class incident on a brand-new org — and because a fire does
    not write state it re-filed on every sweep and needed a manual close. That is
    the false-incident noise this change exists to end.
    """
    from tortoise import backup_sweep

    class _FaultyStorage(MemoryStorage):
        def download(self, key):
            raise ConnectionError("transient")

    assert backup_sweep._state_object_present_but_unparsable(
        _FaultyStorage(), "team_x", "default") is False


def test_sweep_absent_baseline_does_not_warn_about_corruption(shared_proj, caplog):
    """#12136 (review P3): a graph with NO baseline is not a corrupt one.

    `prior.get("node_count")` is `None` when there is no `state.json` at all
    (every new org, and every graph whose sweeps have all fired so far), so a
    bare `coerced != raw` test logged the corruption warning on every sweep of
    every such graph — forever, since `empty_skipped` returns before the state
    write. The runbook tells operators to grep that line as THE corruption
    signal, so noise on clean runs is a real diagnostic failure.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "backed_up"
        assert not [r for r in caplog.records if "is not readable" in r.getMessage()], \
            [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("bad_count", [-1, 0])
def test_sweep_nonpositive_census_entry_is_dropped_loudly(
        shared_proj, caplog, bad_count):
    """#12136 (review P3): a NON-POSITIVE census entry is corrupt, not a baseline.

    `query_label_counts` only ever emits counts > 0, so a negative entry cannot
    be real — and keeping it made `_check_per_label_drift` skip that label
    silently (`if prev_n <= 0: continue`), the invisible variant of the blind
    spot the coercion exists to make visible. The entry is DROPPED and the
    condition routes through the same WARNING as any other unusable baseline; the
    accepted sweep re-stamps a clean census.

    This test's baseline carries ONLY the corrupt label, so the drop leaves no
    census to compare and the sweep is accepted — the sibling test below pins the
    other half of the rule, that a corrupt entry does not take a HEALTHY label's
    comparison down with it (review round 2).

    Both boundary values are pinned (`-1` and `0`): the rule is `<= 0`, and a
    mutation to `< 0` would reinstate the silent skip for the LIKELIEST corrupt
    shape — an out-of-band writer emitting `dict.get(label, 0)`.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": bad_count},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "backed_up"
        assert [r for r in caplog.records if "is not readable" in r.getMessage()], \
            "a corrupt census must be reported, not silently un-compared"
        assert read_graph_state(store, "team_x", "default")["label_counts"] == \
            {"Point": 1}


@pytest.mark.parametrize("bad_count", [-1, 0, "nope", None, True])
def test_sweep_corrupt_census_entry_does_not_hide_a_healthy_labels_drop(
        shared_proj, caplog, bad_count):
    """#12136 (review round 2): one corrupt entry must not un-compare the rest.

    The coercion used to drop the WHOLE census on the first bad entry, and an
    accepted sweep re-stamps the post-drop census — so a single corrupt label
    bought silence for a REAL drop on every healthy label in that same sweep.
    Measured on the old code: `{"Point": 40, "X": 0}` with `Point` down to 1
    backed up and advanced the baseline, accusing nothing.

    Now the corrupt entry is dropped, the warning NAMES it, and `Point` is still
    compared — so the drop fires. This test fails on the whole-census rule in
    either direction (drop-everything keeps the archive; skipping the guard
    silently loses the incident).
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": 40, "X": bad_count},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]

        # (1) The HEALTHY label's real drop is still accused.
        assert org_res["status"] == "data_loss_candidate", org_res
        incident = [i for i in res["incidents"]
                    if i["kind"] == "DATA_LOSS_CANDIDATE"]
        assert len(incident) == 1, res["incidents"]
        assert "Point" in incident[0]["detail"]["label_breaches"]
        assert "X" not in incident[0]["detail"]["label_breaches"]

        # (2) …and the sweep SAYS the census was partial, naming the dropped
        #     label — a partial comparison must not read as a clean one.
        corruption = [r.getMessage() for r in caplog.records
                      if "is not readable" in r.getMessage()]
        assert corruption, "the corrupt entry must be reported"
        assert "dropped: X" in corruption[0], corruption[0]

        # (3) The archive is DELETED (a fire), i.e. the guard did not merely
        #     warn while waving the drop through.
        assert not list_backups(store, "team_x", "default")


def test_sweep_non_object_census_is_named_in_the_warning(shared_proj, caplog):
    """#12136 (review round 3): a non-object census must SAY the whole census went.

    `label_counts` shaped as a list (or string/number) is handled — the coercion
    drops it — but the call site re-derived the dropped names by set difference
    over the raw value, which a non-object has none of, so the one line the
    runbook tells operators to grep printed `dropped: none` beside `0 usable
    label counts`. The helper now reports what it refused, sentinel included.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": ["Point"],
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "backed_up"
        corruption = [r.getMessage() for r in caplog.records
                      if "is not readable" in r.getMessage()]
        assert corruption, "a non-object census must be reported"
        assert "0 usable label counts" in corruption[0], corruption[0]
        assert "dropped: <entire census: not an object>" in corruption[0], \
            corruption[0]


def test_sweep_absent_census_is_not_reported_as_a_corrupt_one(shared_proj, caplog):
    """#12136 (review P3): an ABSENT census must not be described as a CORRUPT one.

    `_coerce_state_label_counts` sees only the VALUE, so a baseline that records
    no `label_counts` at all arrives as `None` — exactly like an explicit
    `null` — and must be refused as "not an object" because the two cannot be
    told apart there. Printed through that sentinel, the one WARNING the runbook
    tells operators to grep said the census was PRESENT with the wrong type
    (`label_counts=None … dropped: <entire census: not an object>`) when nothing
    had been recorded at all. The call site still knows whether the key exists,
    so it names the absent shape: `none — no census recorded`, distinct from a
    COMPLETE-but-empty `{}` census, which prints `none`.

    Behaviour is deliberately unchanged: an absent census is not an unreadable
    PRIOR TOTAL, so the fire below comes from the unusable `node_count` alone.
    The companion test (`…non_object_census_is_named…`) pins the other side, so
    silencing the sentinel for a genuinely corrupt census is still RED.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": "abc",
                # NO `label_counts` KEY: absent, not corrupt.
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        # The unusable prior total still fires (the absent census is NOT read as
        # "nothing was ever recorded here").
        assert res["results"]["team_x"]["status"] == "data_loss_candidate", \
            res["results"]["team_x"]
        corruption = [r.getMessage() for r in caplog.records
                      if "is not readable" in r.getMessage()]
        assert corruption, "an unusable prior count must still be reported"
        assert "no census recorded" in corruption[0], corruption[0]
        assert "dropped: <entire census: not an object>" not in corruption[0], \
            corruption[0]


def test_sweep_parsed_empty_state_object_is_not_corruption(shared_proj, caplog):
    """#12136 (review round 6): a `state.json` of `{}` PARSED — it is not corrupt.

    The probe used to answer presence only, so an object that downloads fine and
    parses to an empty dict was reported as "exists but does not parse as a JSON
    object" — a cause the read had already disproved — and on a 0-node graph it
    set `prior_total_unknown` and filed a `DATA_LOSS_CANDIDATE` with
    `previous: null`, forever, on a surface that never held a node (a fire does
    not write state, so nothing replaced it).

    A parsed-empty object records no content: nothing was accused, so the sweep
    must be silent, back up, and re-stamp.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj, seed_point=False)  # EMPTY graph
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(_graph_state_key("team_x", "default"), b"{}")
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "empty_skipped", \
            res["results"]["team_x"]
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE"
                       for i in res["incidents"]), res["incidents"]
        assert not [r for r in caplog.records
                    if "does not parse as a JSON object" in r.getMessage()], \
            [r.getMessage() for r in caplog.records]


def test_sweep_unparsable_state_object_is_reported(shared_proj, caplog):
    """#12136 (review P3): PRESENT-but-unparsable state must not look like "no
    baseline yet".

    `_read_json` collapses a truncated/partial `state.json` (and a non-dict top
    level) to `{}`, exactly as it does an absent one, so the field-level
    present-ness gate cannot see it — and a partial write is the most plausible
    real corruption there is. The sweep must still say so, because it runs the
    guards blind on that sweep.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(_graph_state_key("team_x", "default"), b"{")
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        assert [r for r in caplog.records if "is not readable" in r.getMessage()], \
            "a corrupt state object must be reported, not read as 'no baseline'"
        assert read_graph_state(store, "team_x", "default")["label_counts"] == \
            {"Point": 1}


def test_coerce_state_fields_reject_bools_and_none():
    """#12136 (review P3): a bool is not a count in EITHER field.

    `int(True) == 1`, so `{"Point": true}` slipped past the census coercion as a
    usable baseline of 1 — compared silently, with no "is not readable" record —
    while the sibling `node_count` helper rejected bools explicitly. Both now
    agree, and the shape is pinned directly (no sweep needed).
    """
    from tortoise.backup_sweep import (
        _coerce_state_count,
        _coerce_state_label_counts,
    )

    assert _coerce_state_label_counts({"Point": True}) == ({}, ["Point"])
    assert _coerce_state_label_counts({"Point": False}) == ({}, ["Point"])
    assert _coerce_state_label_counts({"Point": None}) == ({}, ["Point"])
    assert _coerce_state_count(True) == (0, False)
    assert _coerce_state_count(False) == (0, False)
    assert _coerce_state_count(None) == (0, False)
    # …while the shapes that DO encode a count stay usable.
    assert _coerce_state_count(0) == (0, True)
    assert _coerce_state_count("42") == (42, True)
    assert _coerce_state_label_counts({"Point": "10"}) == ({"Point": 10}, [])
    # A NON-OBJECT census drops everything and must SAY so: an empty `dropped`
    # would print `dropped: none` beside `0 usable label counts`, the exact
    # contradiction this contract exists to remove (#12136 review round 3).
    assert _coerce_state_label_counts([1]) == (
        {}, ["<entire census: not an object>"])
    assert _coerce_state_label_counts(None) == (
        {}, ["<entire census: not an object>"])
    # A mixed census keeps the usable entries and names only the refused ones.
    assert _coerce_state_label_counts({"Point": 40, "X": 0, "Y": "nope"}) == (
        {"Point": 40}, ["X", "Y"])


def test_state_object_probe_mirrors_the_baseline_read_order():
    """#12136 (review P2): the probe must ask exactly what `read_graph_state`
    reads — and (review round 6) must answer PARSABILITY, not mere presence.

    `read_graph_state` falls back to the legacy ORG-level file only for the
    `default` graph ("Custom graphs have no legacy file — empty dict"), and that
    mirror is on disk for essentially every org (the default graph writes it). So
    probing it for a custom graph makes a graph with NO baseline of its own look
    "present but unparsable" — a permanent hourly warning on a clean graph, and a
    false statement about what is wrong with it. The probe mirrors the read.

    ⛔ PRESENCE ALONE WAS WRONG: a `{}` object downloads fine AND parses to a
    dict, so a presence-only probe reported it as unparsable — a parse failure the
    read had already disproved, and (on a 0-node graph) a never-closing
    `DATA_LOSS_CANDIDATE` on a surface that never held a node. A valid object and
    a parsed-empty object are both NOT unparsable; only bytes `json` rejects, or a
    non-object top level, are.
    """
    from tortoise.backup_sweep import _write_json

    store = MemoryStorage()
    _write_json(store, "ops/teams/team_x/state.json",
                {"node_count": 7, "label_counts": {"Point": 7}})
    # The default graph legitimately reads that mirror, and it parses: nothing to
    # accuse.
    assert backup_sweep._state_object_present_but_unparsable(
        store, "team_x", "default") is False
    # A custom graph does NOT read the mirror, so the mirror must not make it look
    # corrupt.
    assert backup_sweep._state_object_present_but_unparsable(
        store, "team_x", "g_c1") is False
    assert backup_sweep._state_object_present_but_unparsable(
        store, "team_absent", "default") is False

    # A parsed-EMPTY object is readable, not corrupt (#12136 review round 6).
    _write_json(store, _graph_state_key("team_x", "g_c1"), {})
    assert backup_sweep._state_object_present_but_unparsable(
        store, "team_x", "g_c1") is False

    # Truncated bytes, and a non-object top level, ARE the corruption shape.
    store.upload(_graph_state_key("team_x", "g_c1"), b"{")
    assert backup_sweep._state_object_present_but_unparsable(
        store, "team_x", "g_c1") is True
    store.upload(_graph_state_key("team_x", "g_c1"), b"[1, 2]")
    assert backup_sweep._state_object_present_but_unparsable(
        store, "team_x", "g_c1") is True


def test_state_object_probe_stops_at_a_truthy_graph_key():
    """#12136: a TRUTHY per-graph baseline stops the walk before the legacy mirror.

    FAIL VALUE: `_object_is_truthy_object` never stopping the walk (mutated to
    `return False`), which reddened nothing before this test existed.

    THE FIXTURE REACHES IT: a HEALTHY, non-empty per-graph `state.json` beside a
    TRUNCATED org mirror. `read_graph_state` returns the first key that parses to
    a truthy dict, so the read never consults the mirror — and the probe must
    answer the same question.

    ⛔ WHAT WALKING ON WOULD COST IS NARROWER THAN "a never-closing incident",
    and this docstring said the wider thing until review round 1: the ONE
    production call site gates the probe on the prior being FALSY
    (`state_object_unparsable = bool(not unusable_fields and not prior and
    _state_object_present_but_unparsable(...))`), and `prior` is the very same
    `read_graph_state` result. So on THIS fixture — a truthy per-graph key — the
    sweep short-circuits and never calls the probe at all: no hourly warning and
    no `DATA_LOSS_CANDIDATE` can come from this shape. The reachable cost is a
    probe that DISAGREES with the read it is documented to mirror, which the
    sweep would then consult the moment the prior is falsy (a re-read race
    between the `prior` read and the call site). This is a parity /
    defence-in-depth pin, not a pin of a sweep-level incident.

    The other half of the walk — a parsed-EMPTY per-graph object (`{}`), which
    contributes nothing and DOES fall through to the mirror — is pinned by
    `test_sweep_parsed_empty_graph_key_does_not_mask_a_corrupt_mirror` (per-graph
    `{}` beside a truncated org mirror ⇒ the probe answers True and the sweep
    files the incident). The sibling
    `test_state_object_probe_mirrors_the_baseline_read_order` covers a parsed-empty
    object for a graph with NO mirror, where no fall-through happens at all — it
    pins "parsed-empty is readable, not corrupt", not the walk order. This test
    covers the TRUTHY object, which must stop the walk.
    """
    from tortoise.backup_sweep import _write_json

    store = MemoryStorage()
    _write_json(store, _graph_state_key("team_x", "default"),
                {"node_count": 7, "label_counts": {"Point": 7}})
    # Derived, never hardcoded: a literal here would keep passing after a
    # prefix change by landing the truncation on a key the probe never reads,
    # so the pin would evaporate silently instead of reddening.
    store.upload(f"{backup_sweep._TEAM_STATE_PREFIX}team_x/state.json", b"{")
    assert backup_sweep._state_object_present_but_unparsable(
        store, "team_x", "default") is False


def test_sweep_numeric_string_state_is_compared_not_called_blind(
        shared_proj, caplog):
    """#12136 (review P3): a coercion that loses NOTHING must not be reported as
    a blind spot.

    Some out-of-band writers stringify numbers, so `{"node_count": 1,
    "label_counts": {"Point": "10"}}` is a real shape — and it coerces to a fully
    usable baseline (1, {"Point": 10}) that the guards DO compare. Warning "the
    baseline guards do not compare … a drop landing in this sweep is NOT accused"
    for it would invert an operator's conclusion about whether the drop was
    measured, on the very line the runbook tells them to grep. The gate is
    therefore the coercion's OUTCOME, not `coerced != raw`.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": "10"},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        # The census WAS compared: the stringified "10" is the baseline for a
        # graph that now holds one Point, so the breach fires.
        assert org_res["status"] == "data_loss_candidate", org_res
        inc = next(i for i in res["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert (inc["detail"]["label_breaches"]["Point"]["previous"],
                inc["detail"]["label_breaches"]["Point"]["now"]) == (10, 1)
        assert not [r for r in caplog.records if "is not readable" in r.getMessage()], \
            [r.getMessage() for r in caplog.records]


def test_sweep_zero_baseline_is_healthy_not_corrupt(shared_proj, caplog):
    """#12136 (review P2): `node_count: 0` is a LEGITIMATE baseline.

    The re-baseline endpoint writes one for an empty graph (`count_data_nodes`
    returns 0), so classifying it unusable logged a permanent "is not readable"
    warning on a CLEAN graph — and one that can never clear, because
    `empty_skipped` returns before the state write. "Usable" therefore has to mean
    "the count it encoded was recovered", not "positive".
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 0,
                "label_counts": {},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["results"]["team_x"]["status"] == "backed_up", \
            res["results"]["team_x"]
        assert not [r for r in caplog.records if "is not readable" in r.getMessage()], \
            [r.getMessage() for r in caplog.records]


def test_sweep_definition_change_reestablishes_the_baseline_once(shared_proj):
    """#12136 (2): a STAMPED baseline taken under a DIFFERENT content definition
    must not be read as data loss — and the reprieve is exactly ONE sweep.

    A baseline stamped with another definition is not comparable with this
    sweep's census: the drop it shows may be the definition change itself. The
    archive is kept and the baseline is re-established under the current
    definition (a `label_drift_provenance_changed` record names both digests).
    From the NEXT sweep on the baseline is stamped with today's definition, so a
    genuine loss measured against it fires — the change is not a permanent free
    pass.

    This is scoped to a baseline that CARRIES a stamp: a legacy baseline (none)
    compares normally, because absence of provenance must never license a
    retroactive migration.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        _seed_team_graph(proj, "team_x", 4)  # 1 from _make_env -> {"Point": 5}
        # A baseline stamped under a PREVIOUS definition (same census shape, so
        # the only breach is the label the old definition still counted).
        other = dict(backup_sweep._label_counts_provenance())
        other["digest"] = "0" * 32
        other["skip_labels"] = sorted(set(other["skip_labels"]) | {"RetiredMeta"})
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 5,
                "label_counts": {"Point": 5, "RetiredMeta": 1},
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: other,
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res["incidents"])
        changed = org_res["label_drift_provenance_changed"]
        assert changed["baseline"] == other["digest"]
        assert changed["now"] == backup_sweep._label_counts_provenance()["digest"]
        assert set(changed["label_breaches"]) == {"RetiredMeta"}
        state = read_graph_state(store, "team_x", "default")
        assert state["label_counts"] == {"Point": 5}
        assert state[backup_sweep._LABEL_COUNTS_PROVENANCE_KEY]["digest"] == \
            backup_sweep._label_counts_provenance()["digest"]

        # ONE sweep only, asserted in two directions.
        # (a) The reprieve does not recur: the baseline now carries today's
        # definition, so the very next sweep of the SAME graph is a plain
        # comparison — no breach, no record.
        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org2 = res2["results"]["team_x"]
        assert org2["status"] == "backed_up", org2
        assert "label_drift_provenance_changed" not in org2, org2
        # (b) The guard is ACTIVE again: a drop measured against that
        # today-stamped baseline fires. The pre-drop baseline is written
        # directly (the stamp is carried over untouched) because the only
        # in-graph way to shrink a seeded FalkorDB graph is another cypher
        # site, and `sdk_privatise`'s untyped-receiver ratchet counts those per
        # source line — this hand-written entry is byte-shape-identical to what
        # a sweep of a 9-Point graph would have persisted, and the digest it
        # carries is the live one, so the sweep MUST compare rather than
        # re-baseline.
        state = read_graph_state(store, "team_x", "default")
        state["label_counts"] = {"Point": 9}
        store.upload(_graph_state_key("team_x", "default"),
                     json.dumps(state).encode())
        res3 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org3 = res3["results"]["team_x"]
        assert org3["status"] == "data_loss_candidate", org3
        assert "label_drift_provenance_changed" not in org3, org3
        inc3 = next(i for i in res3["incidents"]
                    if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert (inc3["detail"]["label_breaches"]["Point"]["previous"],
                inc3["detail"]["label_breaches"]["Point"]["now"]) == (9, 5)


def test_sweep_definition_change_without_a_breach_is_silent(shared_proj, caplog):
    """#12136 (review round 10): a definition change that breaches NOTHING must
    report nothing — in the log as well as in the response.

    `definition_changed` is computed from the provenance digests, before any
    census comparison, so it is True on a sweep where no label moves past its
    threshold. The accept-path WARNING was gated on it and therefore emitted
    `per-label drift on <org>/<graph>: baseline re-established … — breaches not
    accused:` with an EMPTY list — asserting a drift the guard never found, in
    the grep surface the runbook points operators at, and contradicting this
    module's own docstring ("a definition change that breaches nothing reports
    nothing") and the response field, which is already gated on the breaches.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        # A stale stamp, but a census IDENTICAL to this sweep's: nothing moves
        # past a threshold, so there is nothing to accuse.
        other = dict(backup_sweep._label_counts_provenance())
        other["digest"] = "0" * 32
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": 1},
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: other,
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        caplog.set_level("WARNING")
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        assert "label_drift_provenance_changed" not in org_res, org_res
        assert not [r for r in caplog.records if "per-label drift" in r.getMessage()], \
            [r.getMessage() for r in caplog.records]
        # The re-stamp still happened: the NEXT change is measurable.
        state = read_graph_state(store, "team_x", "default")
        assert state[backup_sweep._LABEL_COUNTS_PROVENANCE_KEY]["digest"] == \
            backup_sweep._label_counts_provenance()["digest"]


def test_sweep_definition_change_outranks_the_structural_migration(shared_proj):
    """#12136 (review P1): a DEFINITION change owns the breach set; the
    structural migration must not swallow it first.

    `_split_structural_label_breaches` infers "this entry is pre-#8595
    bookkeeping" from the CURRENT skip set — trivially true for any label a
    LATER definition change moved into it. Splitting before the provenance check
    would report a real predicate change as `label_drift_structural_migrated`
    ("pre-#8595 baseline") AND still emit `label_drift_provenance_changed`, which
    is a false diagnosis of exactly the class the stamp exists to distinguish.

    ⛔ The breached labels here MUST straddle the CURRENT `_EXPORT_SKIP_LABELS`
    (`EpMeta`) and the content labels (`Invitation`) — the split reads only the
    current set, so a breach on a label it does not know (`RetiredMeta`) is
    identity for it and the test would pass on the pre-fix order too. Pinned as
    a discriminator: on split-before-provenance, `label_drift_structural_migrated`
    appears (with EpMeta) and this assertion fails.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        _seed_team_graph(proj, "team_x", 4)  # 1 from _make_env -> {"Point": 5}
        # A baseline STAMPED with a FOREIGN definition, carrying a bookkeeping
        # label AND a content label that is now gone.
        other = dict(backup_sweep._label_counts_provenance())
        other["digest"] = "0" * 32
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 5,
                "label_counts": {"Point": 5, "EpMeta": 1, "Invitation": 3},
                backup_sweep._LABEL_COUNTS_PROVENANCE_KEY: other,
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        # The definition change is the RECORD — and it owns EVERY breach,
        # including the one the split would have called structural.
        assert set(org_res["label_drift_provenance_changed"]["label_breaches"]) == {
            "EpMeta", "Invitation"}, org_res
        assert "label_drift_structural_migrated" not in org_res, (
            "the structural split ran first and swallowed the definition change")


def test_sweep_repair_count_read_failure_leaves_a_legacy_baseline_legacy(monkeypatch, shared_proj):
    """#8660: a failed completed-repair count read must NOT persist a fabricated
    `completed_repairs: 0` on a legacy baseline.

    Absent and 0 are different now: 0 means "the baseline knew of no
    completed repairs", so writing it would turn the legacy baseline into a 0
    baseline and, on the NEXT sweep, explain a drop with the graph's WHOLE
    historical repair count (the over-explanation the fallback exists to
    prevent). With nothing to carry forward the field must be left absent.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, _team_g = _seed_repair_shape(proj)
        # Legacy baseline whose counts MATCH the graph, so nothing breaches and
        # the run is accepted (the only path that writes state).
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 24,
                "label_counts": {"Point": 20, "OnboardingState": 1,
                                  "OnboardingStep": 4},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )

        def _boom(*_a, **_k):
            raise RuntimeError("graph unavailable")

        monkeypatch.setattr(backup_sweep, "count_stamped_repairs", _boom)
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up", org_res
        state = read_graph_state(store, "team_x", "default")
        assert "completed_repairs" not in state, (
            f"a failed count read on a legacy baseline fabricated a 0: "
            f"{state.get('completed_repairs')!r}")


def test_sweep_unstamped_label_drop_still_fires(shared_proj):
    """#8660's over-reach guard: the SAME `OnboardingStep` drop without a
    repair stamp is still DATA_LOSS_CANDIDATE, the archive is deleted and the
    baseline does NOT advance — the fix ATTRIBUTES a repair, it does not blind
    the guard to a genuine wipe of the label."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        store = MemoryStorage()
        reg, _g = _seed_repair_shape(proj)

        res1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        assert res1["results"]["team_x"]["status"] == "backed_up"
        baseline_archives = list_backups(store, "team_x", "default")

        # Drop an OnboardingStep node with NO stamp anywhere on the graph.
        proj.db.select_graph(_team_graph("team_x")).query(
            "MATCH (o:OnboardingStep {org_id:'team_x', step_id:'step-2'}) "
            "DELETE o")

        res2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                config=_config())
        org_res = res2["results"]["team_x"]
        assert org_res["status"] == "data_loss_candidate", org_res
        assert "label_drift_explained" not in org_res
        inc = next(i for i in res2["incidents"]
                   if i["kind"] == "DATA_LOSS_CANDIDATE")
        assert inc["detail"]["label_breaches"]["OnboardingStep"]["previous"] == 4
        # The rejected archive is removed and the baseline is untouched.
        assert len(list_backups(store, "team_x", "default")) == len(baseline_archives)
        assert read_org_state(store, "team_x")["label_counts"]["OnboardingStep"] == 4


# ── #669 Supabase-seam tests (plan Task 5 / P1-3: seam abstraction + fake) ──
# The enumeration seam accepts ANY adapter exposing query(): the FalkorDB
# registry handle (Cypher) or the Supabase control plane / CI fake
# (PostgREST dialect). These tests drive the Supabase side through the
# in-memory FakeControlPlane — zero network.

from tests.fake_control_plane import ErrorControlPlane, FakeControlPlane  # noqa: E402


def _fake_teams() -> FakeControlPlane:
    return FakeControlPlane().seed("organizations", [
        {"id": "team_a", "graph_name": "team_alpha", "tier": "free", "backup_enabled": False},
        {"id": "team_b", "graph_name": _BETA_GRAPH, "tier": "pro", "backup_enabled": True},
        {"id": "team_c", "graph_name": _GAMMA_GRAPH, "tier": "enterprise", "backup_enabled": True},
        {"id": "team_d", "graph_name": "team_delta", "tier": "pro", "backup_enabled": False},
    ])


def test_enumerate_teams_supabase_dialect():
    """Supabase source: enumerate_orgs returns every teams.id."""
    assert sorted(enumerate_orgs(_fake_teams())) == [
        "team_a", "team_b", "team_c", "team_d",
    ]


def test_enumerate_teams_supabase_fail_closed():
    """A Supabase query error raises RuntimeError — never a silent [] (NO_TEAMS)."""
    with pytest.raises(RuntimeError, match="team enumeration failed"):
        enumerate_orgs(ErrorControlPlane())


def test_enumerate_eligible_teams_supabase_filters():
    """Supabase equivalent of the #655 predicate: tier != free AND backup_enabled."""
    assert sorted(enumerate_eligible_orgs(_fake_teams())) == ["team_b", "team_c"]


def test_enumerate_teams_refuses_registry_source_in_supabase_lane(monkeypatch):
    """#2823 fail-closed (P0 regression tripwire): a registry-dialect source
    under a configured Supabase lane is a MISCONFIGURATION, not an empty
    deployment — it must raise, never return [] (which every caller reads as
    the chronic NO_TEAMS state this seam's contract exists to prevent).

    This is the shape the production sweep had from the #669 flip until
    #2823: `_registry_sdk()._get_registry()` under a Supabase deployment
    enumerated the DELETED `registry_control_plane` graph → 0 teams → the
    benign `no_teams` that backed nothing up for 31 days.
    """
    class _Reg:
        """Registry dialect (first `query` param named `q`), never queried."""

        def query(self, q, params=None):
            raise AssertionError("the guard must raise before any query runs")

    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True)
    with pytest.raises(RuntimeError, match="dialect mismatch"):
        enumerate_orgs(_Reg())
    with pytest.raises(RuntimeError, match="dialect mismatch"):
        enumerate_eligible_orgs(_Reg())
    # The refusal rides the seam's documented RuntimeError contract, so the
    # callers' `enum_failed` (loud) path handles it — not the `no_teams` path.
    with pytest.raises(RuntimeError, match="team enumeration failed"):
        enumerate_orgs(_Reg())


def test_enumerate_teams_registry_lane_accepts_registry_source(monkeypatch):
    """#2823: the refusal is deliberately ONE-DIRECTIONAL. Registry mode
    (selfhost, CI) hands the seam a FalkorDB handle by design, and a
    Supabase-dialect source under registry mode (selfhost-under-test, fakes)
    is legitimate too — neither is refused."""
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: False)

    class _Reg:
        def query(self, q, params=None):
            from types import SimpleNamespace

            return SimpleNamespace(result_set=[["t_reg"]])

    assert enumerate_orgs(_Reg()) == ["t_reg"]
    assert enumerate_orgs(_fake_teams())[0] == "team_a"
    assert sorted(enumerate_eligible_orgs(_fake_teams())) == ["team_b", "team_c"]


def test_sweep_reports_resolved_source_in_ops_state(shared_proj):
    """#2823: the run result + the ops/state roll-up both record WHICH control
    plane the run enumerated, and a no-op run records its OWN dialect without
    mislabelling the last real sweep's outcomes.

    The no-op leg deliberately flips the lane (registry → supabase) so the
    assertions are discriminating: the preserved ``source`` names the lane that
    produced the preserved totals (``registry``), while ``last_run_source``
    names this run's dialect (``supabase``). Collapsing the two — either by
    overwriting ``source`` or by never recording this run's dialect — makes the
    block claim the wrong lane for the numbers it shows (the pre-fix
    ambiguity), so both halves are pinned here."""
    if shared_proj is None:
        # A silent `return` would make this test pass having asserted NOTHING —
        # a green result read as coverage for the #2823 regression tripwire.
        pytest.skip("shared_proj unavailable — no URI and no embedded backend")
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
    )
    assert res["status"] == "backed_up"
    assert res["source"] == "registry"
    first = json.loads(store.download(OPS_STATE_KEY))
    assert first["source"] == "registry"
    # A REAL run's two provenance fields agree by definition.
    assert first["last_run_source"] == "registry"
    # The lane flips; the next run enumerates 0 teams FROM THE SUPABASE LANE.
    empty_cp = FakeControlPlane().seed("organizations", [])
    assert source_dialect(empty_cp) == "supabase"
    res2 = run_backup_sweep(
        db=proj.db, registry=empty_cp, storage=store, config=_config(),
    )
    assert res2["status"] == "no_teams"
    assert res2["source"] == "supabase"
    rolled = json.loads(store.download(OPS_STATE_KEY))
    # The no-op still preserves the last REAL run's outcome fields + dialect...
    assert rolled["last_sweep_at"] == first["last_sweep_at"], rolled
    assert rolled["graph_totals"]["backed_up"] == 1
    assert rolled["source"] == "registry", rolled
    # ...and records THIS run's dialect separately, so /status can answer both
    # "which lane produced these totals?" and "which lane did the last run read?".
    assert rolled["last_run_source"] == "supabase", rolled


def test_org_level_errors_reach_the_persisted_rollup(shared_proj, monkeypatch):
    """#12136: an org-level failure must never persist as `"errors": 0`.

    MEASURED (drive run 46300489223, sweep 2026-11-29T19:25:29Z): the driver
    logged `error=68` beside `(graph_totals: attempted 47, backed up 10)`, and
    the roll-up it published — read back by every later run as `last_sweep` —
    carried `"graph_totals": {"attempted": 47, "backed_up": 10, "errors": 0}`
    with `"graph_failures": []`. Sixty-eight of the 112 orgs the run enumerated
    (`last_team_count` 112 on its own roll-up; the concurrent census read 116)
    had failed, and the one persisted surface an operator reads said zero
    errors.

    The cause is the SHAPE of an org-level result: a failed graph-list
    resolution, a busy per-org lock and a raised per-org sweep all return
    `{"status": "error", ...}` with NO `graphs` map, and the roll-up loop
    `continue`d on exactly that shape — so nothing counted them. The partial
    case is the silent one: the every-org-failed case already has its own
    flapping alarm (KIND_GRAPH_NAME_RESOLUTION_FAIL), so this test keeps one
    healthy org beside the failing one.

    Pinned rule: a no-graph-map error result increments the total `errors`, is
    listed in `graph_failures` with `scope: "org"` (and NO invented graph id),
    keeps its `resolution` marker, and adds `org_error_count` so the two scopes stay
    distinguishable without changing the historical meaning of `errors`.
    """
    if shared_proj is None:
        pytest.skip("shared_proj unavailable — no URI and no embedded backend")
    # `team_y` is created through the fixture's ONE batched query site, not by a
    # `reg.query` of this test's own: the untyped-receiver ratchet counts source
    # lines, and a test that needs a second org must not add one.
    proj = _make_env(None, shared_proj, extra_orgs=("team_y",))
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    _seed_team_graph(proj, "team_y")
    real = backup_sweep._sweep_org

    def fake_sweep_org(*args, **kwargs):
        if kwargs.get("org_id") == "team_y":
            return {"status": "error", "org_id": "team_y",
                    "error": "graph-name resolution failed",
                    "resolution": True}
        return real(*args, **kwargs)

    monkeypatch.setattr(backup_sweep, "_sweep_org", fake_sweep_org)
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                           config=_config())
    assert res["results"]["team_x"]["status"] == "backed_up", res["results"]
    assert res["results"]["team_y"]["status"] == "error"
    # The headline is deliberately NOT degraded by an org-level failure — the
    # claim is stated at the `status` gate itself (`backup_sweep.py`, "#12136
    # (review P2 — the decision, stated where the gate is)"), so this test's
    # docstring does not need to carry the argument: it pins the choice so it
    # cannot drift quietly while `errors` says otherwise.
    assert res["status"] == "backed_up", res["status"]
    assert res["graph_totals"] == {"attempted": 1, "backed_up": 1,
                                   "errors": 1, "org_error_count": 1,
                                   "orgs_enumerated": 2}, res
    org_failures = [f for f in res["graph_failures"] if f.get("scope") == "org"]
    assert org_failures == [{"org_id": "team_y", "scope": "org",
                             "error": "graph-name resolution failed",
                             "resolution": True}], res["graph_failures"]
    # The PERSISTED copy is the artifact every later run reads back.
    rolled = json.loads(store.download(OPS_STATE_KEY))
    assert rolled["graph_totals"]["errors"] == 1, rolled["graph_totals"]
    assert rolled["graph_totals"]["org_error_count"] == 1, rolled["graph_totals"]
    assert rolled["graph_totals"]["orgs_enumerated"] == 2, rolled["graph_totals"]
    assert rolled["graph_failures"] == org_failures, rolled["graph_failures"]


def test_org_scope_failures_never_displace_a_graph_cause_from_the_cap(
        shared_proj, monkeypatch):
    """#12136 (review P2): the 20-slot `graph_failures` cap must not be eaten by
    org-scope entries.

    `graph_failures` is persisted as a capped list, and an org-level entry is
    high-cardinality — one per failed org — so in result order a partial
    control-plane failure would fill every slot and push out each PER-GRAPH
    cause. That is the only place a per-graph `error` survives for the arms that
    return `_graph_read_error` without logging (the mirror leg and a raised
    per-graph sweep are logged). ⛔ THIS TEST DOES NOT EXECUTE RESULT ORDER
    (#14996 review round 5, item 3): it asserts the FIXED order and the real
    20-slot cap. The counterfactual (`in result order a run with 24 org
    failures plus one real graph failure persisted 20 org entries and no graph
    cause at all, while graph_totals.errors still counted the graph failure`)
    was measured by REVERTING the ordering on a copy of the tree — mutation
    provenance, not an assertion made here. Stating it as pinned would credit
    this test with evidence it does not produce.

    This pins the fix: graph-scope entries sort ahead of org-scope ones, so no
    number of org failures can displace a graph cause from the cap.
    """
    if shared_proj is None:
        pytest.skip("shared_proj unavailable — no URI and no embedded backend")
    # 24 extra orgs through the fixture's ONE batched query site — a per-org
    # `reg.query` loop here is an untyped-receiver site the ratchet reds.
    # `team_x` sorts last, so it is the worst case for a result-ordered cap.
    proj = _make_env(None, shared_proj,
                     extra_orgs=tuple(f"aaa{i:02d}" for i in range(24)))
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)

    def fake_sweep_org(*args, **kwargs):
        org_id = kwargs.get("org_id")
        if org_id == "team_x":
            return {"status": "error", "org_id": org_id, "graphs": {
                "default": {"status": "error", "org_id": org_id,
                            "graph_id": "default", "error": "graph dump failed",
                            "streak": 1}}}
        return {"status": "error", "org_id": org_id,
                "error": "team lock busy past the timeout"}

    monkeypatch.setattr(backup_sweep, "_sweep_org", fake_sweep_org)
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                           config=_config())
    assert res["graph_totals"]["errors"] == 25, res["graph_totals"]
    assert res["graph_totals"]["org_error_count"] == 24, res["graph_totals"]
    rolled = json.loads(store.download(OPS_STATE_KEY))
    persisted = rolled["graph_failures"]
    assert len(persisted) == 20, len(persisted)
    # The P2: the single graph cause must survive the cap.
    graph_entries = [f for f in persisted if f.get("scope") != "org"]
    assert [f.get("graph_id") for f in graph_entries] == ["default"], persisted
    # R3: a per-graph entry keeps its shape — no `scope` key, `graph_id` present.
    assert "scope" not in graph_entries[0], graph_entries[0]
    assert graph_entries[0]["org_id"] == "team_x"
    # #12136 review P3: the cap is a PERSISTENCE bound only, so the returned
    # list is the persisted sequence, uncapped — one run, one order.
    returned = res["graph_failures"]
    assert len(returned) == 25, len(returned)
    assert returned[:20] == persisted, returned[:20]


def test_clean_sweep_rollup_shape_is_unchanged(shared_proj):
    """The sibling rule: `org_error_count` is carried ONLY when it is non-zero.

    `graph_totals` has historical fixtures and a documented meaning for
    `errors`; a clean sweep must keep the exact shape it always had, or every
    reader of `last_sweep` silently gains a key it does not know.
    """
    if shared_proj is None:
        pytest.skip("shared_proj unavailable — no URI and no embedded backend")
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                           config=_config())
    assert res["status"] == "backed_up", res
    assert res["graph_totals"] == {"attempted": 1, "backed_up": 1,
                                   "errors": 0}, res
    rolled = json.loads(store.download(OPS_STATE_KEY))
    assert rolled["graph_totals"] == {"attempted": 1, "backed_up": 1,
                                      "errors": 0}, rolled["graph_totals"]


def test_org_level_transport_teardowns_keep_their_cause_class(shared_proj,
                                                             monkeypatch):
    """#12136 (round-3 review): the org arm's `error_kind` pass-through must
    have a PRODUCER, or it is dead code that reads as coverage.

    #6977's rule is that a torn-down connection is a TRANSPORT failure, never a
    finding about the data. The per-graph arm has classified itself since that
    issue (`_graph_read_error`); the ORG arm — where nothing of the org was even
    attempted — did not, so the roll-up's `error_kind` branch could never fire
    and a teardown persisted as an unclassified org error. Both org producers
    now classify:

      * `_sweep_org`'s graph-list `except` (the read that resolves an org's
        graphs — a network read, the likeliest teardown of all);
      * the raised-per-org-sweep handler in `run_backup_sweep`.

    Both are exercised here and asserted on the PERSISTED copy, because that is
    what `/status` publishes and what an operator triages from.
    """
    if shared_proj is None:
        pytest.skip("shared_proj unavailable — no URI and no embedded backend")
    proj = _make_env(None, shared_proj, extra_orgs=("team_w", "team_y"))
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    real_sweep_graph_list = backup_sweep._sweep_graph_list
    real_sweep_org = backup_sweep._sweep_org

    def torn_down_sweep_graph_list(registry, org_id):
        if org_id == "team_w":
            # FIXTURE FIDELITY (#14996 review round 3): the REAL
            # `_sweep_graph_list` cannot raise a bare transport error — every
            # read it makes (`org_graph_name`, `enumerate_org_graphs`) wraps the
            # failure in `RuntimeError(...) from e`. So this arm's classifier is
            # reached only through `is_instance_unavailable`'s `__cause__` walk;
            # raising the bare exception here would keep the test green even if
            # that walk regressed, i.e. even after the failure it exists to
            # catch. Model the real raise.
            raise RuntimeError(
                f"team-graph enumeration failed for {org_id}: reset"
            ) from ConnectionResetError(104, "Connection reset by peer")
        return real_sweep_graph_list(registry, org_id)

    def torn_down_sweep_org(*args, **kwargs):
        if kwargs.get("org_id") == "team_y":
            raise ConnectionResetError(104, "Connection reset by peer")
        return real_sweep_org(*args, **kwargs)

    monkeypatch.setattr(backup_sweep, "_sweep_graph_list",
                        torn_down_sweep_graph_list)
    monkeypatch.setattr(backup_sweep, "_sweep_org", torn_down_sweep_org)
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                           config=_config())
    assert res["graph_totals"] == {"attempted": 1, "backed_up": 1,
                                   "errors": 2, "org_error_count": 2,
                                   "orgs_enumerated": 3}, res
    org_entries = [f for f in res["graph_failures"] if f.get("scope") == "org"]
    assert [(e["org_id"], e.get("error_kind"), e.get("resolution"))
            for e in org_entries] == [("team_w", "transport", True),
                                      ("team_y", "transport", None)], org_entries
    rolled = json.loads(store.download(OPS_STATE_KEY))
    assert rolled["graph_failures"] == org_entries, rolled["graph_failures"]


def test_sweep_wrong_dialect_is_loud_not_no_teams(shared_proj, monkeypatch):
    """#2823 (P0 regression): a Supabase-lane run handed a registry-dialect
    source fails LOUD — `enum_failed`, never the benign `no_teams` that let the
    production sweep look healthy while backing nothing up for 31 days.

    The registry here HOLDS a Team node: the guard must fire on the dialect
    mismatch itself, not because the source happened to be empty."""
    if shared_proj is None:
        pytest.skip("shared_proj unavailable — no URI and no embedded backend")
    proj = _make_env(None, shared_proj)  # seeds Team 'team_x' in the registry
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True)
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
    )
    assert res["status"] == "enum_failed", res
    assert "dialect mismatch" in res["error"]
    assert res["source"] == "registry"
    assert res["teams_backed_up"] == 0
    # A refused run must not leave a healthy-looking roll-up behind: the
    # enum_failed return precedes the ops-state write.
    assert read_ops_state(store) == {}


def test_enumerate_teams_empty_supabase_read_is_confirmed_empty(monkeypatch):
    """#2823 boundary: an EMPTY read from the CORRECT lane is not a mismatch —
    the guard must not turn a fresh deployment into a loud failure. The
    regression signal for a deployment that HAD teams is the ENUM_DELTA guard
    on the >0 → 0 transition (#2821), not a refusal here."""
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True)
    empty = FakeControlPlane().seed("organizations", [])
    assert enumerate_orgs(empty) == []
    assert enumerate_eligible_orgs(empty) == []


def test_real_supabase_control_plane_is_classified_supabase(monkeypatch):
    """#2823: `_refuse_wrong_dialect` makes `_is_supabase_source` a FAIL-CLOSED
    production gate — if the REAL PostgREST adapter were ever mis-classified,
    every correctly-configured Supabase deployment would start failing
    `enum_failed` with no way to run a backup. The fakes cannot cover that:
    only the real adapter proves the dialect probe reads `query(table, …)`.
    Construction opens no connection (the httpx client is lazy and unused
    here), so there is nothing to close."""
    from tortoise.supabase_control import SupabaseControlPlane

    cp = SupabaseControlPlane(url="http://control-plane.invalid",
                              service_key="service-role-key")
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: True)
    assert source_dialect(cp) == "supabase"
    # The refusal must be a no-op for the real adapter in its own lane.
    backup_sweep._refuse_wrong_dialect(cp)


def test_enumerate_eligible_teams_supabase_fail_closed():
    with pytest.raises(RuntimeError, match="eligible-team enumeration failed"):
        enumerate_eligible_orgs(ErrorControlPlane())


def test_team_graph_name_reads_from_teams(shared_proj):
    """Sweep reads graph_name from organizations (the column is the source of truth)."""
    cp = _fake_teams()
    assert org_graph_name(cp, "team_b") == _BETA_GRAPH  # the row value, seamed
    # Registry mode: deterministic org_{id} (no graph_name stored there).
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        assert org_graph_name(reg, "team_x") == "org_team_x"
        pass  # shared session projection — fixture owns close


def test_team_graph_name_supabase_fail_closed():
    """Vanished team / missing graph_name / query error → RuntimeError, never a guess."""
    with pytest.raises(RuntimeError, match="vanished from the control plane"):
        org_graph_name(_fake_teams(), "team_ghost")
    with pytest.raises(RuntimeError, match="no graph_name"):
        cp = FakeControlPlane().seed("organizations", [{"id": "team_b", "graph_name": None}])
        org_graph_name(cp, "team_b")
    with pytest.raises(RuntimeError, match="graph-name lookup failed"):
        org_graph_name(ErrorControlPlane(), "team_b")


def test_sweep_supabase_source_backs_up_teams_graph_name(shared_proj):
    """Full sweep with a Supabase source: enumerates teams, dumps the graph
    teams.graph_name names (NOT org_{id}), stamps backup_latest_at on the row.
    This is the E2E-4 enumeration+stamp leg against the seam fake."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        # The team's graph is named per teams.graph_name — not org_{id}.
        g = proj.db.select_graph(_MYAPP_GRAPH)
        g.query("CREATE (p:Point {id:'pt-0', content:'c', pointKind:'claim'})")
        g.query("CREATE (p:Point {id:'pt-1', content:'c2', pointKind:'claim'})")
        cp = FakeControlPlane().seed("organizations", [
            {"id": "team_x", "graph_name": _MYAPP_GRAPH, "tier": "pro",
             "backup_enabled": True},
            # A team whose graph does not exist — the size-guard COUNT fails
            # per-team (isolated), never aborts the sweep.
            {"id": "team_ghost", "graph_name": _GHOST_GRAPH, "tier": "pro",
             "backup_enabled": True},
        ])
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=cp, storage=store, config=_config(),
        )
        assert res["status"] == "backed_up"
        org_res = res["results"]["team_x"]
        assert org_res["status"] == "backed_up"
        assert org_res["node_count"] == 2
        keys = [k for k in store.list("backups/team_x/") if k.endswith("manifest.json")]
        assert len(keys) == 1
        manifest = json.loads(store.download(keys[0]))
        assert manifest["graph_name"] == _MYAPP_GRAPH  # from organizations, not org_{id}
        # Stamps land on the team's Supabase row (PATCH via the fake).
        row = cp.query("organizations", select=["backup_latest_at"],
                       filters=[("id", "eq", "team_x")])
        assert row[0]["backup_latest_at"]
        # team_ghost: its graph is empty in the data plane → skipped as a
        # signal (FalkorDBLite auto-creates empty graphs); the sweep still
        # reported team_x backed up and never aborted.
        assert res["results"]["team_ghost"]["status"] in ("error", "empty_skipped")
        assert res["teams_backed_up"] == 1
        assert not any(i["kind"] == "ENUM_DELTA" for i in res["incidents"])
        pass  # shared session projection — fixture owns close


def test_team_sweep_supabase_eligible_only(shared_proj):
    """team_sweep_enabled=True with a Supabase source: only Pro+backup_enabled
    teams are enumerated (free/disabled teams are skipped)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        # team_b's graph is named per teams.graph_name ("team_beta", not
        # "team_team_b"); team_c is eligible but has no graph → empty_skipped.
        g = proj.db.select_graph(_BETA_GRAPH)
        g.query("CREATE (p:Point {id:'pt-b', pointKind:'claim'})")
        cp = _fake_teams()
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=cp, storage=store,
            config=_config(org_sweep_enabled=True),
        )
        assert res["status"] == "backed_up"
        assert res["results"]["team_b"]["status"] == "backed_up"
        assert res["results"]["team_b"]["node_count"] == 1
        # Free (team_a) and disabled (team_d) teams were not enumerated.
        assert "team_a" not in res["results"]
        assert "team_d" not in res["results"]
        assert res["incidents"] == []
        pass  # shared session projection — fixture owns close


def test_sweep_supabase_enum_failure_fail_closed(shared_proj):
    """A Supabase enumeration failure → enum_failed status (never NO_TEAMS)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=ErrorControlPlane(), storage=store, config=_config(),
        )
        assert res["status"] == "enum_failed"
        assert "team enumeration failed" in res["error"]
        assert res["teams_backed_up"] == 0
        pass  # shared session projection — fixture owns close


def test_sweep_supabase_resolution_flap_fires_incident(shared_proj):
    """A control plane that dies between enumeration and the per-team phase
    (every graph_name read fails) must file an incident — never a clean
    no_work that looks healthy to the #596 watcher."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        proj.db.select_graph(_MYAPP_GRAPH)

        class ResolutionFlap(FakeControlPlane):
            def query(self, table, *args, **kwargs):
                if kwargs.get("select") == ["graph_name"]:
                    raise RuntimeError("Supabase blip (simulated)")
                return super().query(table, *args, **kwargs)

        cp = ResolutionFlap().seed("organizations", [
            {"id": "team_x", "graph_name": _MYAPP_GRAPH, "tier": "pro",
             "backup_enabled": True},
            {"id": "team_y", "graph_name": "team_yourapp", "tier": "pro",
             "backup_enabled": True},
        ])
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=cp, storage=store, config=_config(),
        )
        assert res["status"] == "no_work"
        assert res["teams_backed_up"] == 0
        kinds = [i["kind"] for i in res["incidents"]]
        assert "GRAPH_NAME_RESOLUTION_FAIL" in kinds
        inc = [i for i in res["incidents"] if i["kind"] == "GRAPH_NAME_RESOLUTION_FAIL"][0]  # noqa: RUF015
        assert inc["detail"]["total"] == 2
        assert inc["detail"]["failed"] == 2
        # Per-team errors are still isolated and surfaced.
        assert all(r["status"] == "error" for r in res["results"].values())
        pass  # shared session projection — fixture owns close


def test_sweep_supabase_partial_resolution_failure_is_isolated(shared_proj):
    """A partial resolution failure stays per-team: no incident, other teams
    still back up (mirrors data-plane per-team isolation)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        g = proj.db.select_graph(_MYAPP_GRAPH)
        g.query("CREATE (p:Point {id:'pt-0', content:'c', pointKind:'claim'})")

        class ResolutionFlap(FakeControlPlane):
            def query(self, table, *args, **kwargs):
                if kwargs.get("select") == ["graph_name"] and table == "organizations":
                    rows = [r for r in self.tables.get("organizations", [])
                            if r["id"] == kwargs["filters"][0][2]]
                    if rows and rows[0]["id"] == "team_bad":
                        raise RuntimeError("Supabase blip (simulated)")
                return super().query(table, *args, **kwargs)

        cp = ResolutionFlap().seed("organizations", [
            {"id": "team_good", "graph_name": _MYAPP_GRAPH, "tier": "pro",
             "backup_enabled": True},
            {"id": "team_bad", "graph_name": "team_yourapp", "tier": "pro",
             "backup_enabled": True},
        ])
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=cp, storage=store, config=_config(),
        )
        assert res["status"] == "backed_up"
        assert res["teams_backed_up"] == 1
        assert res["results"]["team_good"]["status"] == "backed_up"
        assert res["results"]["team_bad"]["status"] == "error"
        assert not any(
            i["kind"] == "GRAPH_NAME_RESOLUTION_FAIL" for i in res["incidents"]
        )
        pass  # shared session projection — fixture owns close


def test_sweep_supabase_stamp_blip_is_best_effort(shared_proj):
    """#669 P3: a Supabase stamp PATCH blip must not fail an otherwise-durable
    backup — the archive stands, the sweep reports backed_up."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        proj = shared_proj
        if proj is None:
            return
        wipe(proj)
        g = proj.db.select_graph(_MYAPP_GRAPH)
        g.query("CREATE (p:Point {id:'pt-0', content:'c', pointKind:'claim'})")

        class StampBlip(FakeControlPlane):
            # Seam-interface signature (table first) — dialect detection must
            # recognize it as a Supabase source.
            def query(self, table, *args, **kwargs):
                if kwargs.get("method") == "PATCH":
                    raise RuntimeError("Supabase blip (simulated)")
                return super().query(table, *args, **kwargs)

        cp = StampBlip().seed("organizations", [
            {"id": "team_x", "graph_name": _MYAPP_GRAPH, "tier": "pro",
             "backup_enabled": True},
        ])
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=cp, storage=store, config=_config(),
        )
        assert res["status"] == "backed_up"
        assert res["results"]["team_x"]["status"] == "backed_up"
        assert any(k.endswith("dump.enc") for k in store.list("backups/team_x/"))
        assert res["incidents"] == []
        # No stamp landed (the PATCH failed) — but the backup is durable.
        row = cp.query("organizations", select=["backup_latest_at"],
                       filters=[("id", "eq", "team_x")])
        assert row[0]["backup_latest_at"] is None
        pass  # shared session projection — fixture owns close


# ── #2313 per-graph sweep (Task 3) ──────────────────────────────────────────
# Multi-graph E2E needs selectable custom namespaces + registry Graph nodes —
# namespaces leak on the docker lane (non-test_ wipe exemption, the server
# wipe is fail-closed on non-test graphs) and the docker journal cannot know
# per-test random custom names at module import time. Docker-lane coverage of
# the per-graph dump/restore paths lives in the T7 E2E (test_backup_e2e.py);
# the dialect branches are pure-fake covered (test_backup_graph_enum.py).


@pytest.mark.skipif(_DOCKER_LANE, reason="custom namespaces leak on docker lane (T7 E2E covers)")
def test_sweep_backs_up_default_plus_custom_graphs(shared_proj):
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_mg', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_mg"))
        team_g.query("CREATE (p:Point {id:'pt-d', content:'d', pointKind:'claim'})")
        # Two custom graphs (registry lane mint shape: gid + namespace).
        for i, gid in enumerate(("g_aaa", "g_bbb")):
            ns = f"team_team_mg_{gid}"
            g = proj.db.select_graph(ns)
            for j in range(i + 1):
                g.query("CREATE (p:Point {id:$id, content:'c', pointKind:'claim'})",
                        params={"id": f"pt-{j}", "c": f"custom {j}"})
            reg.query(
                "CREATE (g:Graph {id:$gid, org_id:'team_mg', name:$gid, "
                "kind:'custom', namespace:$ns, status:'active'})",
                params={"gid": gid, "ns": ns},
            )
        store = MemoryStorage()
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        assert res["status"] == "backed_up"
        org_res = res["results"]["team_mg"]
        assert org_res["status"] == "backed_up"
        assert set(org_res["graphs"].keys()) == {"default", "g_aaa", "g_bbb"}
        assert org_res["graphs"]["g_aaa"]["status"] == "backed_up"
        assert org_res["graphs"]["g_aaa"]["node_count"] == 1
        assert org_res["graphs"]["g_bbb"]["node_count"] == 2
        # Per-graph artifacts are graph-keyed; the default is the literal
        # segment "default" (Q4 owner decision).
        for gid, n in (("default", 1), ("g_aaa", 1), ("g_bbb", 2)):
            keys = [k for k in store.list(f"backups/team_mg/{gid}/")
                    if k.endswith("manifest.json")]
            assert len(keys) == 1, gid
            manifest = json.loads(store.download(keys[0]))
            assert manifest["graph_id"] == gid
            assert manifest["node_count"] == n
            # manifest graph_name == the SELECTED graph (team graph name for
            # the default; the custom namespace) — P0 guard coherence
            expected_name = _team_graph("team_mg") if gid == "default" \
                else f"team_team_mg_{gid}"
            assert manifest["graph_name"] == expected_name
            state = read_graph_state(store, "team_mg", gid)
            assert state["node_count"] == n
        # default mirrors the legacy team-state file (bridge consumers)
        assert read_org_state(store, "team_mg") == \
            read_graph_state(store, "team_mg", "default")


@pytest.mark.skipif(_DOCKER_LANE, reason="custom namespaces leak on docker lane (T7 E2E covers)")
def test_sweep_skips_deleted_custom_tombstone(shared_proj):
    """Deleted (tombstone) custom graphs are never swept — no objects, no
    state, no per-graph result entry (#2304 quarantine semantics)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_tomb', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_tomb"))
        team_g.query("CREATE (p:Point {id:'pt-d', content:'d', pointKind:'claim'})")
        ns = "team_team_tomb_g_dead"
        g = proj.db.select_graph(ns)
        g.query("CREATE (p:Point {id:'pt-x', content:'x', pointKind:'claim'})")
        reg.query(
            "CREATE (g:Graph {id:'g_dead', org_id:'team_tomb', name:'dead', "
            "kind:'custom', namespace:$ns, status:'deleted'})",
            params={"ns": ns},
        )
        store = MemoryStorage()
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config())
        org_res = res["results"]["team_tomb"]
        assert org_res["status"] == "backed_up"
        assert set(org_res["graphs"].keys()) == {"default"}
        assert store.list("backups/team_tomb/g_dead/") == []
        assert "default" not in org_res["graphs"].get("g_dead", {})


@pytest.mark.skipif(_DOCKER_LANE, reason="custom namespaces leak on docker lane (T7 E2E covers)")
def test_sweep_custom_size_guard_is_per_graph(shared_proj):
    """A custom graph over the size guard aborts ONLY itself; the default
    graph still backs up (per-graph isolation)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_sz', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_sz"))
        team_g.query("CREATE (p:Point {id:'pt-d', content:'d', pointKind:'claim'})")
        ns = "team_team_sz_g_big"
        g = proj.db.select_graph(ns)
        for i in range(50):
            g.query("CREATE (p:Point {id:$id, content:'c', pointKind:'claim'})",
                    params={"id": f"pt-{i}", "c": "big"})
        reg.query(
            "CREATE (g:Graph {id:'g_big', org_id:'team_sz', name:'big', "
            "kind:'custom', namespace:$ns, status:'active'})",
            params={"ns": ns},
        )
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(size_guard_max_bytes=1024)
        )
        org_res = res["results"]["team_sz"]
        assert org_res["graphs"]["default"]["status"] == "backed_up"
        assert org_res["graphs"]["g_big"]["status"] == "aborted_size_guard"
        assert store.list("backups/team_sz/g_big/") == []
        aborts = [i for i in res["incidents"]
                  if i["kind"] == "SIZE_GUARD_ABORT"]
        assert len(aborts) == 1 and aborts[0]["graph_id"] == "g_big"


@pytest.mark.skipif(_DOCKER_LANE, reason="custom namespaces leak on docker lane (T7 E2E covers)")
def test_sweep_drains_legacy_flat_pool_leaves_nested(shared_proj):
    """Pre-#2313 flat team-level objects are pruned by the per-team legacy
    drain; nested per-graph objects are untouched by it."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_drain', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_drain"))
        team_g.query("CREATE (p:Point {id:'pt-d', content:'d', pointKind:'claim'})")
        store = MemoryStorage()
        # Seed an OLD legacy flat artifact (pre-#2313 shape) that must be
        # drained by the team sweep, plus one fresh nested default artifact
        # (created by the sweep itself this run — newest).
        old_ts = (datetime.now(UTC) - timedelta(days=40)).strftime(
            "%Y%m%dT%H%M%S") + "000Z_00000000"
        legacy_id = f"team_drain/{old_ts}"
        store.upload(f"backups/{legacy_id}/dump.enc", b"old")
        store.upload(f"backups/{legacy_id}/manifest.json", json.dumps({
            "backup_id": legacy_id, "org_id": "team_drain",
            "graph_name": _team_graph("team_drain"),
            "created_at": (datetime.now(UTC) - timedelta(days=40)).isoformat(),
            "node_count": 1, "edge_count": 0, "sha256": "x",
            "format": "tortoise-dump-v1",
        }).encode())
        res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                               config=_config(retention_weekly=0))
        org_res = res["results"]["team_drain"]
        assert org_res["graphs"]["default"]["status"] == "backed_up"
        # legacy flat object drained (its manifest is gone)
        assert not [k for k in store.list("backups/team_drain/")
                    if k.endswith("manifest.json") and
                    "/default/" not in k]
        # nested default artifact from THIS run survives
        assert len([k for k in store.list("backups/team_drain/default/")
                    if k.endswith("manifest.json")]) == 1


# ── #2313 Task 5: restore-target resolution (tombstone guard) ──────────────
# resolve_active_graph reads ONLY the control plane (registry Graph nodes or
# the teams/graphs fakes) — never the data plane — so these run on BOTH lanes
# without namespaces ever being selected or journaled.


def test_resolve_active_graph_registry_lane(shared_proj):
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_rg', tier:'pro'})")
        reg.query("CREATE (t:Team {id:'team_rg2', tier:'pro'})")
        # active custom + tombstoned custom + another team's graph
        reg.query(
            "CREATE (g:Graph {id:'g_live', org_id:'team_rg', kind:'custom', "
            "namespace:'ns_live', status:'active'})")
        reg.query(
            "CREATE (g:Graph {id:'g_dead', org_id:'team_rg', kind:'custom', "
            "namespace:'ns_dead', status:'deleted'})")
        reg.query(
            "CREATE (g:Graph {id:'g_other', org_id:'team_rg2', kind:'custom', "
            "namespace:'ns_other', status:'active'})")
        # active custom resolves to its namespace (the dump/select name)
        row = resolve_active_graph(reg, "team_rg", "g_live")
        assert row["graph_id"] == "g_live" and row["graph_name"] == "ns_live"
        assert row["kind"] == "custom"
        # default is always present (synthesized from the seam)
        row = resolve_active_graph(reg, "team_rg", "default")
        assert row["graph_id"] == "default"
        assert row["graph_name"] == _team_graph("team_rg")
        # tombstoned → refused
        with pytest.raises(ValueError):
            resolve_active_graph(reg, "team_rg", "g_dead")
        # another team's graph → refused (tenant isolation at resolution)
        with pytest.raises(ValueError):
            resolve_active_graph(reg, "team_rg", "g_other")
        # unknown → refused
        with pytest.raises(ValueError):
            resolve_active_graph(reg, "team_rg", "g_never")


def test_resolve_active_graph_supabase_fake():
    from tests.test_backup_graph_enum import _FakeGraphsTable
    from tortoise.hosted_backup import _is_supabase_source

    cp = _FakeGraphsTable(
        {"id": "team_s", "graph_name": "team_myapp"},
        [
            {"id": "g_a", "org_id": "team_s", "name": "a", "kind": "custom",
             "namespace": "team_s_g_a", "status": "active", "created_at": "1"},
            {"id": "g_del", "org_id": "team_s", "name": "del", "kind": "custom",
             "namespace": "team_s_g_del", "status": "deleted", "created_at": "2"},
            {"id": "g_def", "org_id": "team_s", "name": "default", "kind": "default",
             "namespace": "team_myapp", "status": "active", "created_at": "0"},
        ],
    )
    assert _is_supabase_source(cp)
    row = resolve_active_graph(cp, "team_s", "default")
    assert row["graph_name"] == "team_myapp"  # teams.graph_name, not org_{id}
    row = resolve_active_graph(cp, "team_s", "g_a")
    assert row["graph_name"] == "team_s_g_a"
    with pytest.raises(ValueError):
        resolve_active_graph(cp, "team_s", "g_del")  # tombstoned
    with pytest.raises(ValueError):
        resolve_active_graph(cp, "team_s", "g_missing")


# ── FIX-D / gap tests: drain gating, read_graph_state fallback, custom drift ──


def test_read_graph_state_default_falls_back_to_legacy_team_state(shared_proj):
    """The per-graph read for the DEFAULT graph falls back to the legacy
    team-level file when no per-graph file exists yet (migration bridge for
    the transition-guard baseline); custom graphs have no fallback."""
    from tortoise.backup_sweep import _write_json, read_graph_state
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        store = MemoryStorage()
        _write_json(store, "ops/teams/team_x/state.json",
                    {"node_count": 7, "label_counts": {"Point": 7}})
        assert read_graph_state(store, "team_x", "default")["node_count"] == 7
        # a per-graph file, once present, wins over the legacy file
        _write_json(store, "ops/teams/team_x/graphs/default/state.json",
                    {"node_count": 9})
        assert read_graph_state(store, "team_x", "default")["node_count"] == 9
        # custom graphs never read the legacy team file
        assert read_graph_state(store, "team_x", "g_c1") == {}


@pytest.mark.skipif(_DOCKER_LANE, reason="custom namespaces leak on docker lane (T7 E2E covers)")
def test_sweep_custom_graph_data_loss_transition_fires_per_graph(shared_proj):
    """A custom graph's >50% drop across runs fires DATA_LOSS_CANDIDATE with
    the graph_id and does NOT update its per-graph state (guard baseline)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_dl', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_dl"))
        team_g.query("CREATE (p:Point {id:'pt-d', content:'d', pointKind:'claim'})")
        ns = "team_team_dl_g_c1"
        g = proj.db.select_graph(ns)
        for i in range(5):
            g.query("CREATE (p:Point {id:$id, content:'c', pointKind:'claim'})",
                    params={"id": f"pt-{i}", "c": "c"})
        reg.query(
            "CREATE (g:Graph {id:'g_c1', org_id:'team_dl', kind:'custom', "
            "namespace:$ns, status:'active'})",
            params={"ns": ns},
        )
        store = MemoryStorage()
        r1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config())
        assert r1["results"]["team_dl"]["graphs"]["g_c1"]["status"] == "backed_up"
        st1 = read_graph_state(store, "team_dl", "g_c1")
        assert st1["node_count"] == 5

        # wipe >50% of the custom graph (5 → 2) — steady default unaffected
        g.query("MATCH (p:Point) WHERE p.id IN ['pt-0','pt-1','pt-2'] DELETE p")
        r2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config())
        res = r2["results"]["team_dl"]
        assert res["graphs"]["default"]["status"] == "backed_up"
        assert res["graphs"]["g_c1"]["status"] == "data_loss_candidate"
        dl = [i for i in r2["incidents"]
              if i["kind"] == "DATA_LOSS_CANDIDATE" and i.get("graph_id") == "g_c1"]
        assert len(dl) == 1 and dl[0]["detail"]["previous"] == 5
        # guard baseline preserved (state not advanced to 2)
        assert read_graph_state(store, "team_dl", "g_c1")["node_count"] == 5
        # no data-loss archive stands
        assert len(list_backups(store, "team_dl", graph_id="g_c1")) == 1


def test_sweep_legacy_drain_skipped_when_default_fails(shared_proj):
    """FIX-D regression: the legacy flat-pool drain runs ONLY when the default
    graph backed up — a default in data-loss keeps its last-good flat archives
    (pre-#2313 the prune ran only on a successful default dump)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_keep', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_keep"))
        for i in range(2):
            team_g.query(
                "CREATE (p:Point {id:$id, content:'c', pointKind:'claim'})",
                params={"id": f"pt-{i}"})
        store = MemoryStorage()
        # run 1: default backs up (baseline state written)
        r1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config(retention_weekly=0))
        assert r1["results"]["team_keep"]["graphs"]["default"]["status"] == "backed_up"
        # seed an OLD legacy flat artifact AFTER run 1 (run 1's successful
        # drain would otherwise legitimately prune it): only run 2's drain —
        # which must NOT run on a failing default — would erode it
        from datetime import timedelta
        old_ts = (datetime.now(UTC) - timedelta(days=30)).strftime(
            "%Y%m%dT%H%M%S") + "000Z_00000000"
        legacy_id = f"team_keep/{old_ts}"
        store.upload(f"backups/{legacy_id}/dump.enc", b"old")
        store.upload(f"backups/{legacy_id}/manifest.json", json.dumps({
            "backup_id": legacy_id, "org_id": "team_keep",
            "graph_name": _team_graph("team_keep"),
            "created_at": (datetime.now(UTC) - timedelta(days=30)).isoformat(),
            "node_count": 2, "edge_count": 0, "sha256": "x",
            "format": "tortoise-dump-v1",
        }).encode())
        # run 2: default is EMPTIED → data_loss_candidate → drain must NOT run
        team_g.query("MATCH (p:Point) DELETE p")
        r2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config(retention_weekly=0))
        assert r2["results"]["team_keep"]["graphs"]["default"]["status"] == "data_loss_candidate"
        # the legacy flat artifact SURVIVES run 2 (no drain on failure)
        flat = [k for k in store.list("backups/team_keep/")
                if k.endswith("manifest.json") and len(k.split("/")) == 4]
        assert len(flat) == 1, "drain must not erode last-good archives on failure"


@pytest.mark.skipif(_DOCKER_LANE, reason="custom namespaces leak on docker lane (T7 E2E covers)")
def test_sweep_writes_flat_index_and_prunes_custom_flats_on_default_failure(shared_proj, monkeypatch):
    """#2370: the sweep classifies the legacy flat pool into the persistent
    index; while the DEFAULT is failing (drain frozen to protect its last-good
    archives), C5-era CUSTOM flat dumps are still pruned (they are duplicates
    of the custom's nested pool) and the index stays current."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_fi', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_fi"))
        team_g.query("CREATE (p:Point {id:'pt-d', content:'d', pointKind:'claim'})")
        ns = "team_team_fi_g_c1"
        g = proj.db.select_graph(ns)
        g.query("CREATE (p:Point {id:'pt-1', content:'c', pointKind:'claim'})")
        reg.query(
            "CREATE (g:Graph {id:'g_c1', org_id:'team_fi', kind:'custom', "
            "namespace:$ns, status:'active'})",
            params={"ns": ns},
        )
        store = MemoryStorage()
        # Pre-#2313 C5-era flat dumps: one for the DEFAULT, one for the CUSTOM
        default_bid = _seed_flat_for_sweep(store, "team_fi", _team_graph("team_fi"), 0.1)
        custom_bid = _seed_flat_for_sweep(store, "team_fi", ns, 0.1)
        # #5062 review F4: a flat artifact that carries a ledger must not be
        # orphaned by the custom-era cleanup — the cleanup must route through
        # the shared object set, not a hardcoded dump+manifest pair. Pre-fix
        # this ledger survives the drain (the assertion below fails).
        store.upload(f"backups/{custom_bid}/ledger.json", b"{}")

        r1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config())
        assert r1["results"]["team_fi"]["status"] == "backed_up"
        from tortoise.backup_sweep import read_legacy_flat_index
        idx1 = read_legacy_flat_index(store, "team_fi")
        assert idx1[default_bid]["graph_id"] == "default"
        assert idx1[custom_bid]["graph_id"] == "g_c1"

        # Default starts failing every run → flat drain freezes for the
        # DEFAULT's archives, but the CUSTOM-era flat is pruned.
        import tortoise.backup_sweep as bs_mod
        real_backup_graph = bs_mod._backup_graph

        def _default_fails(*a, **kw):
            if kw["graph"].get("graph_id") == "default":
                raise RuntimeError("injected default failure")
            return real_backup_graph(*a, **kw)

        monkeypatch.setattr(bs_mod, "_backup_graph", _default_fails)
        r2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config())
        org_res = r2["results"]["team_fi"]
        assert org_res["graphs"]["default"]["status"] == "error"
        assert org_res["graphs"]["g_c1"]["status"] == "backed_up"
        # custom-era flat gone; default flat retained (recovery source)
        assert store.list(f"backups/{default_bid}/"), "default flat drained while failing"
        assert store.list(f"backups/{custom_bid}/") == []
        idx2 = read_legacy_flat_index(store, "team_fi")
        assert default_bid in idx2 and custom_bid not in idx2


@pytest.mark.skipif(_DOCKER_LANE, reason="custom namespaces leak on docker lane (T7 E2E covers)")
def test_sweep_degraded_headline_and_error_streaks(shared_proj, monkeypatch):
    """#2372: a green headline must not mask custom-graph failures — a run
    where the default backed up but a custom graph errored reports
    ``degraded`` (never bare ``backed_up``) with a per-graph roll-up and a
    consecutive-error streak that persists across runs and clears on
    recovery."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_gr', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_gr"))
        team_g.query("CREATE (p:Point {id:'pt-d', content:'d', pointKind:'claim'})")
        ns = "team_team_gr_g_c1"
        g = proj.db.select_graph(ns)
        g.query("CREATE (p:Point {id:'pt-1', content:'c', pointKind:'claim'})")
        reg.query(
            "CREATE (g:Graph {id:'g_c1', org_id:'team_gr', kind:'custom', "
            "namespace:$ns, status:'active'})",
            params={"ns": ns},
        )
        store = MemoryStorage()
        import tortoise.backup_sweep as bs_mod

        real_backup_graph = bs_mod._backup_graph

        def _flaky_backup_graph(*a, **kw):
            if kw["graph"].get("graph_id") == "g_c1":
                raise RuntimeError("injected custom failure")
            return real_backup_graph(*a, **kw)

        monkeypatch.setattr(bs_mod, "_backup_graph", _flaky_backup_graph)
        r1 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config())
        assert r1["status"] == "degraded", r1["status"]
        assert r1["teams_backed_up"] == 1
        assert r1["graph_totals"] == {"attempted": 2, "backed_up": 1,
                                      "errors": 1}
        fail = r1["graph_failures"][0]
        assert fail["org_id"] == "team_gr" and fail["graph_id"] == "g_c1"
        assert fail["streak"] == 1
        assert r1["graph_error_streaks"] == {"team_gr:g_c1": 1}
        # ops/state.json persists the roll-up (surfaced by /status)
        ops = read_ops_state(store)
        assert ops["graph_totals"]["errors"] == 1
        assert ops["graph_error_streaks"] == {"team_gr:g_c1": 1}
        # a second consecutive failing run → streak 2
        r2 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config())
        assert r2["status"] == "degraded"
        assert r2["graph_error_streaks"] == {"team_gr:g_c1": 2}
        # recovery → backed_up, streak cleared, graph re-counted
        monkeypatch.setattr(bs_mod, "_backup_graph", real_backup_graph)
        r3 = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                              config=_config())
        assert r3["status"] == "backed_up"
        assert r3["graph_error_streaks"] == {}
        assert r3["graph_totals"]["errors"] == 0
        assert r3["graph_totals"]["backed_up"] == 2


def test_classify_flat_pool_keys_by_listing_not_manifest_bid():
    """#2414: the flat classification index keys by the R2 LISTING key — a
    manifest whose self-declared backup_id names a DIFFERENT team/key must
    not redirect the index (or the failing-default drain's delete, which
    deletes backups/{index-key}/…) to another backup's objects (prune_backups'
    untrusted-manifest parity)."""
    store = MemoryStorage()
    real = _seed_flat_for_sweep(store, "team_a", "team_team_a_g_custom", 0.1)
    # forge the manifest's backup_id to point elsewhere
    forged_key = f"backups/{real}/manifest.json"
    m = json.loads(store.download(forged_key))
    m["backup_id"] = "team_other/20200101T000000Z_forged"
    store.upload(forged_key, json.dumps(m).encode())
    rows = [{"graph_id": "g_custom", "kind": "custom",
             "namespace": "team_team_a_g_custom"}]
    from tortoise.backup_sweep import _classify_flat_pool
    idx = _classify_flat_pool(store, "team_a", rows)
    # keyed under the LISTING backup_id (team_a/<real-key>), not the forged id
    assert set(idx) == {real}, idx
    assert idx[real]["graph_id"] == "g_custom"
    assert not any("team_other" in k for k in idx)


# ── #2304 trash purge tests (delete = quarantine → grace → erasure) ─────────

def _seed_custom_tombstone(proj, org_id, gid, name, *,
                           ns=None, deleted_at=None, kind="custom"):
    """Seed a tombstoned custom Graph node in the registry + (optionally)
    its data-plane namespace graph with a Point. Returns the namespace."""
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    namespace = ns or f"org_{org_id}_{gid}"
    reg.query(
        "CREATE (g:Graph {id:$gid, org_id:$tid, name:$name, kind:$kind, "
        "namespace:$ns, status:'deleted', deleted_at:$ts})",
        params={"gid": gid, "tid": org_id, "name": name, "kind": kind,
                "ns": namespace, "ts": deleted_at},
    )
    g = proj.db.select_graph(namespace)
    g.query("CREATE (p:Point {id:'pt-x', content:'c', pointKind:'claim'})")
    return namespace


def _tombstone_props(proj, gid, org_id="team_x"):
    rows = proj.db.select_graph(_REGISTRY_GRAPH).query(
        "MATCH (g:Graph {id:$gid, org_id:$tid}) RETURN properties(g)",
        params={"gid": gid, "tid": org_id}).result_set
    return dict(rows[0][0]) if rows else {}


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_purge_erases_namespace_artifacts_and_stamps_row(shared_proj):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_purge_{os.urandom(2).hex()}"
    ns = _seed_custom_tombstone(
        proj, "team_x", gid, "old-graph",
        deleted_at=(datetime.now(UTC) - timedelta(days=14)).isoformat())
    # Artifacts: nested pool + per-graph ops state + legacy flat archive.
    store.upload(f"backups/team_x/{gid}/runA/dump.enc", b"blob")
    store.upload(f"backups/team_x/{gid}/runA/manifest.json", b"{}")
    store.upload(f"ops/teams/team_x/graphs/{gid}/state.json", b"{}")
    bid = f"flat_{os.urandom(2).hex()}"
    # Canonical #2370 index shape: full bids "{team}/{key}" with objects at
    # backups/{org_id}/{key}/...
    full_bid = f"team_x/{bid}"
    store.upload(f"backups/{full_bid}/dump.enc", b"flat")
    store.upload(f"backups/{full_bid}/manifest.json", b"{}")
    store.upload(
        "ops/legacy-flat-index/team_x.json",
        json.dumps({full_bid: {"graph_name": ns, "graph_id": gid}}).encode())
    # A SECOND custom tombstone inside the grace window must survive.
    fresh_gid = f"g_fresh_{os.urandom(2).hex()}"
    _seed_custom_tombstone(
        proj, "team_x", fresh_gid, "fresh",
        deleted_at=(datetime.now(UTC) - timedelta(days=1)).isoformat())
    store.upload(f"backups/team_x/{fresh_gid}/runA/dump.enc", b"keep")

    res = run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])

    assert res["status"] == "ok"
    purged = [p for p in res["purged"] if p["graph_id"] == gid]
    assert len(purged) == 1
    # Namespace graph erased (data-plane GRAPH.DELETE).
    assert ns not in proj.db.list_graphs()
    # Artifacts erased: nested pool + per-graph state + legacy flat pool.
    assert store.list(f"backups/team_x/{gid}/") == []
    assert store.list(f"ops/teams/team_x/graphs/{gid}/") == []
    assert store.list(f"backups/{full_bid}/") == []
    idx = json.loads(store.download("ops/legacy-flat-index/team_x.json"))
    assert gid not in [e.get("graph_id") for e in idx.values()]
    # Row KEPT + stamped (audit tombstone, still deleted).
    props = _tombstone_props(proj, gid)
    assert props["status"] == "deleted"
    assert props.get("purged_at")
    # Fresh tombstone untouched (inside grace) — its pool survives.
    assert store.list(f"backups/team_x/{fresh_gid}/") != []
    fresh = _tombstone_props(proj, fresh_gid)
    assert not fresh.get("purged_at")
    # Idempotent: a second run purges nothing (row excluded by purged_at).
    res2 = run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])
    assert all(p["graph_id"] != gid for p in res2["purged"])


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_purge_legacy_tombstone_missing_deleted_at_is_past_grace(shared_proj):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_legacy_{os.urandom(2).hex()}"
    ns = _seed_custom_tombstone(proj, "team_x", gid, "ancient",
                                deleted_at=None)  # pre-#2304 tombstone
    store.upload(f"backups/team_x/{gid}/runA/dump.enc", b"blob")
    res = run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])
    assert any(p["graph_id"] == gid for p in res["purged"])
    assert ns not in proj.db.list_graphs()
    props = _tombstone_props(proj, gid)
    assert props.get("purged_at")


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_purge_ownership_guard_retains_reoccupied_namespace(shared_proj):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_guard_{os.urandom(2).hex()}"
    # Tombstone whose namespace does NOT derive from its id — the guard must
    # refuse the drop (the namespace may host a LIVE graph).
    other_ns = f"team_team_x_g_live_{os.urandom(2).hex()}"
    _seed_custom_tombstone(proj, "team_x", gid, "stale", ns=other_ns,
                           deleted_at=(datetime.now(UTC)
                                       - timedelta(days=30)).isoformat())
    res = run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])
    resids = [p for p in res["residuals"] if p["graph_id"] == gid]
    assert len(resids) == 1
    assert "ownership_guard" in resids[0]["reason"]
    # Namespace NOT dropped; row stamped purged_residual (no restore of
    # unaddressable data).
    assert other_ns in proj.db.list_graphs()
    props = _tombstone_props(proj, gid)
    assert props.get("purged_at")
    assert props.get("purged_residual") is True


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_purge_absent_namespace_converges(shared_proj):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_absent_{os.urandom(2).hex()}"
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    namespace = f"team_team_x_{gid}"
    reg.query(
        "CREATE (g:Graph {id:$gid, org_id:'team_x', name:'ghost', "
        "kind:'custom', namespace:$ns, status:'deleted', deleted_at:$ts})",
        params={"gid": gid, "ns": namespace,
                "ts": (datetime.now(UTC) - timedelta(days=10)).isoformat()})
    # No data-plane namespace was ever minted — drop must be a no-op success.
    res = run_graph_purge(db=proj.db, registry=reg, storage=store,
                          org_ids=["team_x"])
    assert any(p["graph_id"] == gid for p in res["purged"])
    assert _tombstone_props(proj, gid).get("purged_at")


# ── #2466 flat-index RMW reconciliation (sweep vs purge) ───────────────────

def _flat_bids_in_index(store, org_id):
    return set((json.loads(store.download(f"ops/legacy-flat-index/{org_id}.json")) or {}).keys())


def test_purge_records_ghosts_and_sweep_write_drops_stale_bids():
    """#2466: a purge-erased flat bid is recorded as a ghost; a later sweep
    index write (even with a STALE reclassification that re-adds the bid) must
    never resurrect it, while a genuinely fresh flat is kept."""
    store = MemoryStorage()
    erased = "team_x/flat_dead0001"
    alive = "team_x/flat_alive01"
    store.upload(f"backups/{erased}/dump.enc", b"x")
    # Purge erases + records the ghost.
    store.upload("ops/legacy-flat-index/team_x.json",
                 json.dumps({erased: {"graph_name": "ns",
                                      "graph_id": "g_dead0001"}}).encode())
    from tortoise.backup_sweep import _purge_graph_storage
    out = _purge_graph_storage(store, "team_x", "g_dead0001")
    assert out["flat_keys"] == 1
    ghosts = read_purge_flat_ghosts(store, "team_x")
    assert erased in ghosts
    # A STALE sweep reclassification re-adds the erased bid (concurrent run
    # that listed the objects before the purge deleted them) plus a live one.
    stale = {erased: {"graph_name": "ns", "graph_id": "g_dead0001"},
             alive: {"graph_name": "team_team_x", "graph_id": "default"}}
    _write_flat_index_filtered(store, "team_x", stale)
    assert erased not in _flat_bids_in_index(store, "team_x")
    assert alive in _flat_bids_in_index(store, "team_x")


def test_flat_ghost_horizon_prunes_aged_records():
    """#2466: ghost records older than the horizon are pruned on the sweep
    write (they have finished racing); recent ones are kept."""
    store = MemoryStorage()
    old_bid = "team_x/flat_old000001"
    fresh_bid = "team_x/flat_fresh001"
    store.upload(
        "ops/purge-flat-ghosts/team_x.json",
        json.dumps({
            old_bid: {"erased_at": (datetime.now(UTC)
                                    - timedelta(days=40)).isoformat()},
            fresh_bid: {"erased_at": (datetime.now(UTC)
                                      - timedelta(days=1)).isoformat()},
        }).encode())
    _write_flat_index_filtered(store, "team_x", {})
    ghosts = read_purge_flat_ghosts(store, "team_x")
    assert fresh_bid in ghosts
    assert old_bid not in ghosts


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_enumerate_team_tombstones_excludes_active_and_purged(shared_proj):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    old = f"g_t_{os.urandom(2).hex()}"
    fresh = f"g_f_{os.urandom(2).hex()}"
    purged = f"g_p_{os.urandom(2).hex()}"
    for gid, status, purged_at in ((old, "deleted", None),
                                   (fresh, "deleted", None),
                                   (purged, "deleted",
                                    datetime.now(UTC).isoformat())):
        reg.query(
            "CREATE (g:Graph {id:$gid, org_id:'team_x', name:$gid, "
            "kind:'custom', namespace:$ns, status:$st, purged_at:$pa})",
            params={"gid": gid, "ns": f"team_team_x_{gid}",
                    "st": status, "pa": purged_at})
    tombs = enumerate_org_tombstones(reg, "team_x")
    ids = {t["graph_id"] for t in tombs}
    assert old in ids and fresh in ids
    assert purged not in ids  # purged rows are never re-purged


def test_purge_skips_team_whose_lock_is_stuck(shared_proj, monkeypatch):
    """#2562 (re-audit P3): the purge per-team acquisition is TIMED — a
    stuck holder (restore whose locked body wedged) must not block the team
    pass forever; the team is skipped with a loud error and other teams
    still purge."""
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_lk_{os.urandom(2).hex()}"
    _seed_custom_tombstone(
        proj, "team_locked", gid, "stuck",
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    gid2 = f"g_lk2_{os.urandom(2).hex()}"
    _seed_custom_tombstone(
        proj, "team_free", gid2, "free",
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    import tortoise.backup_sweep as bs_mod

    monkeypatch.setattr(bs_mod, "_ORG_LOCK_TIMEOUT_S", 1)
    import threading as _threading

    held = _threading.Lock()
    held.acquire()
    locks = {"team_locked": held,
             "team_free": _threading.Lock()}

    def lock_for(tid):
        return locks[tid]

    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    res = run_graph_purge(db=proj.db, registry=reg, storage=store,
                          org_ids=["team_locked", "team_free"],
                          lock_for=lock_for)
    # team_locked skipped loudly; team_free purged normally.
    assert any("team lock busy" in str(e.get("error"))
               for e in res["errors"])
    assert any(p["graph_id"] == gid2 for p in res["purged"])
    assert all(p["graph_id"] != gid for p in res["purged"])
    held.release()


def test_purge_drops_erased_graphs_from_ops_state_rollup(shared_proj):
    """#2471: after a purge, /status bookkeeping (graph_failures +
    graph_error_streaks) must stop referencing the erased graph — no-op
    sweeps (#2412) merge-preserve those keys, so they would otherwise ghost
    forever. Other fields + live-graph bookkeeping are preserved."""
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    ghost = f"g_gh_{os.urandom(2).hex()}"
    reg.query(
        "CREATE (g:Graph {id:$gid, org_id:'team_x', name:$gid, "
        "kind:'custom', namespace:$ns, status:'deleted', "
        "deleted_at:$da, purged_at:null})",
        params={"gid": ghost, "ns": f"org_team_x_{ghost}",
                "da": (datetime.now(UTC) - timedelta(days=30)).isoformat()})
    store.upload(
        OPS_STATE_KEY,
        json.dumps({
            "last_team_count": 1, "last_sweep_at": "2026-09-01T00:00:00Z",
            "updated_at": "2026-09-01T00:00:00Z",
            "graph_totals": {"attempted": 2, "backed_up": 1,
                              "errors": 1},
            "graph_failures": [
                {"org_id": "team_x", "graph_id": ghost,
                 "error": "boom", "streak": 3},
                {"org_id": "team_x", "graph_id": "g_live0001",
                 "error": "x", "streak": 1},
            ],
            "graph_error_streaks": {f"team_x:{ghost}": 3,
                                     "team_x:g_live0001": 1},
        }).encode())
    res = run_graph_purge(db=proj.db, registry=reg, storage=store,
                          org_ids=["team_x"])
    assert any(p["graph_id"] == ghost for p in res["purged"])
    state = json.loads(store.download(OPS_STATE_KEY))
    assert f"team_x:{ghost}" not in (state.get("graph_error_streaks") or {})
    assert all(f.get("graph_id") != ghost
               for f in (state.get("graph_failures") or []))
    assert "team_x:g_live0001" in (state.get("graph_error_streaks") or {})
    assert state["last_sweep_at"] == "2026-09-01T00:00:00Z"
    assert (state.get("graph_totals") or {}).get("attempted") == 2


def test_noop_write_cannot_resurrect_a_purge_dropped_streak(shared_proj):
    """#2560 (re-audit P3): a no-op run that read ops/state.json BEFORE a
    concurrent purge dropped an erased graph's streak must NOT write its
    stale merge back (resurrecting the ghost forever). The no-op write
    re-reads under _OPS_STATE_LOCK."""
    if shared_proj is None:
        return
    store = MemoryStorage()
    gid = f"g_nr_{os.urandom(2).hex()}"
    store.upload(
        OPS_STATE_KEY,
        json.dumps({
            "last_team_count": 1, "last_sweep_at": "2026-09-01T00:00:00Z",
            "updated_at": "2026-09-01T00:00:00Z",
            "graph_totals": {"attempted": 2, "backed_up": 1, "errors": 1},
            "graph_failures": [
                {"org_id": "team_x", "graph_id": gid,
                 "error": "boom", "streak": 3},
                {"org_id": "team_x", "graph_id": "g_live0001",
                 "error": "x", "streak": 1},
            ],
            "graph_error_streaks": {f"team_x:{gid}": 3,
                                     "team_x:g_live0001": 1},
        }).encode())
    # A no-op sweep reads state at RUN START…
    stale = read_ops_state(store)
    assert f"team_x:{gid}" in (stale.get("graph_error_streaks") or {})
    # …then the purge drops the erased graph's keys (#2471)…
    _drop_purged_graphs_from_ops_state(store, "team_x", {gid})
    # …then the no-op WRITES. The helper must re-read under the lock so the
    # drop is not clobbered.
    _noop_ops_state_write(store, datetime.now(UTC))
    state = json.loads(store.download(OPS_STATE_KEY))
    assert f"team_x:{gid}" not in (state.get("graph_error_streaks") or {})
    assert all(f.get("graph_id") != gid
               for f in (state.get("graph_failures") or []))
    assert "team_x:g_live0001" in (state.get("graph_error_streaks") or {})
    assert state["last_sweep_at"] == "2026-09-01T00:00:00Z"


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
@pytest.mark.skipif(_DOCKER_LANE, reason="ops-state unit tests run embedded; the docker lane covers the hosted E2E")
def test_purge_drop_does_not_erase_an_unparsable_census_watermark(shared_proj):
    """#8040 R5-P2: the purge ride-along must not launder a corrupt roll-up.

    `_drop_purged_graphs_from_ops_state` re-reads the object through
    `read_ops_state`, which folds an UNPARSABLE object to `{}`; that `{}` passed
    the `isinstance(prev, dict)` guard and was written back with only its three
    graph fields — DELETING `census_peak`, `census_peak_source` and
    `last_team_count` and leaving a VALID object behind. The very next sweep's
    probe would then see a well-formed roll-up, report NO corruption, read a peak
    of 0 and re-seed the watermark from that run's population: the silent disarm
    this change exists to prevent, laundered through a path that runs hourly for
    every org that exists. A corrupt roll-up must stay visibly corrupt until the
    loud arm reports it, so the drop writes NOTHING here.
    """
    if shared_proj is None:
        return
    store = MemoryStorage()
    corrupt = b'{"last_team_count": 112, "census_p'
    store.upload(OPS_STATE_KEY, corrupt)
    _drop_purged_graphs_from_ops_state(store, "team_x", {"g_gone0001"})
    # Byte-identical: not "{} plus three keys", not a repaired object.
    assert store.download(OPS_STATE_KEY) == corrupt
    assert read_ops_state(store) == {}  # still unreadable, i.e. still loud


def test_purge_skips_row_restored_between_enumeration_and_drop(shared_proj):
    """VGATE race regression: if a restore flips the row to active between
    purge enumeration and the drop, the purge must NOT erase the (now live)
    namespace and must not stamp purged_at."""
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_race_{os.urandom(2).hex()}"
    ns = _seed_custom_tombstone(
        proj, "team_x", gid, "raced",
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    # The restore flips it active between enumeration and the drop.
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    reg.query(
        "MATCH (g:Graph {id:$gid, org_id:'team_x'}) "
        "SET g.status = 'active' REMOVE g.deleted_at",
        params={"gid": gid})
    store.upload(f"backups/team_x/{gid}/runA/dump.enc", b"blob")
    res = run_graph_purge(db=proj.db, registry=reg, storage=store,
                          org_ids=["team_x"])
    skipped = [p for p in res["purged"] if p["graph_id"] == gid]
    assert not skipped
    # Namespace survives (live data), no purged stamp, artifacts untouched.
    assert ns in proj.db.list_graphs()
    props = _tombstone_props(proj, gid)
    assert not props.get("purged_at")
    assert store.list(f"backups/team_x/{gid}/") != []


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_registry_stamp_raises_when_row_no_longer_a_tombstone(shared_proj):
    """#2559 (re-audit P2): the REGISTRY-lane stamp must observe whether its
    conditional MATCH…SET matched — a 0-row SET silently succeeded before, so
    a cross-process restore flipping the row to ACTIVE between the pre-drop
    verify and the stamp reported `purged` on a live, unstamped, already-
    erased row. Mirrors the supabase lane (#2464): raises instead."""
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    gid = f"g_stamp_{os.urandom(2).hex()}"
    # Row is ACTIVE (a concurrent restore flipped it) — not a tombstone.
    reg.query(
        "CREATE (g:Graph {id:$gid, org_id:'team_x', name:$gid, "
        "kind:'custom', namespace:$ns, status:'active', purged_at:null})",
        params={"gid": gid, "ns": f"team_team_x_{gid}"})
    with pytest.raises(RuntimeError, match="stamp refused"):
        _stamp_purged(reg, "team_x", gid,
                      datetime.now(UTC).isoformat(), residual=False)
    # The live row is untouched.
    props = _tombstone_props(proj, gid)
    assert props.get("status") == "active"
    assert not props.get("purged_at")


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_purge_reports_error_when_registry_stamp_refused(shared_proj,
                                                         monkeypatch):
    """#2559 integration: a mid-purge restore on the registry lane surfaces
    as an error entry (never a silent `purged`) — _stamp_purged's raise
    propagates through run_graph_purge's per-graph isolation."""
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_refuse_{os.urandom(2).hex()}"
    _seed_custom_tombstone(
        proj, "team_x", gid, "refuse",
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    orig_stamp = backup_sweep._stamp_purged

    def _flip_before_stamp(source, org_id, graph_id, now_iso, *,
                           residual):
        # A cross-process restore flips the row right before the stamp.
        reg.query(
            "MATCH (g:Graph {id:$gid, org_id:'team_x'}) "
            "SET g.status = 'active' REMOVE g.deleted_at, g.purged_at",
            params={"gid": graph_id})
        return orig_stamp(source, org_id, graph_id, now_iso,
                          residual=residual)

    monkeypatch.setattr(backup_sweep, "_stamp_purged",
                        _flip_before_stamp)
    res = run_graph_purge(db=proj.db, registry=reg, storage=store,
                          org_ids=["team_x"])
    # Not reported as purged; surfaced as an error; row live, unstamped.
    assert all(p["graph_id"] != gid for p in res["purged"])
    assert any(e.get("graph_id") == gid and "stamp refused" in str(e.get("error"))
               for e in res["errors"])
    props = _tombstone_props(proj, gid)
    assert props.get("status") == "active"
    assert not props.get("purged_at")


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_purge_race_restore_mid_drop_never_stamps(shared_proj, monkeypatch):
    """#2464 P2 regression: if a cross-process restore flips the row to
    ACTIVE between the purge's pre-drop verify and the post-artifact stamp,
    the purge must NOT stamp purged_at onto the live row — it reports
    race_restored loudly (data loss already happened; the row stays live and
    re-deletable)."""
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_midrace_{os.urandom(2).hex()}"
    _seed_custom_tombstone(
        proj, "team_x", gid, "midrace",
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store.upload(f"backups/team_x/{gid}/runA/dump.enc", b"blob")
    calls = {"n": 0}

    def _race_row_still_tombstoned(source, org_id, gid_):
        calls["n"] += 1
        if calls["n"] == 2:
            # The cross-process restore flips the row between the pre-drop
            # verify (call 1) and the post-artifact verify (call 2).
            reg.query(
                "MATCH (g:Graph {id:$gid, org_id:'team_x'}) "
                "SET g.status = 'active' REMOVE g.deleted_at",
                params={"gid": gid_})
            return False
        return True

    monkeypatch.setattr(
        "tortoise.backup_sweep._row_still_tombstoned",
        _race_row_still_tombstoned)
    res = run_graph_purge(db=proj.db, registry=reg, storage=store,
                          org_ids=["team_x"])
    # Not reported as purged; surfaced as an error entry (race surfaced
    # loudly); row is LIVE and never stamped purged_at.
    assert all(p["graph_id"] != gid for p in res["purged"])
    assert any(e.get("graph_id") == gid and "race" in str(e.get("error"))
               for e in res["errors"])
    props = _tombstone_props(proj, gid)
    assert props.get("status") == "active"  # row stayed live
    assert not props.get("purged_at")  # never stamped onto a live row

@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
def test_purge_erases_reclassified_legacy_flats_by_namespace(shared_proj):
    """#2462 P1 regression: the hourly sweep re-attributes a DELETED graph's
    flat index entries to graph_id '' (the classify step maps ACTIVE rows
    only). The purge must still find them — the entries keep the manifest's
    graph_name (the tombstone's gid-keyed namespace) — and erase the dumps.
    """
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_recls_{os.urandom(2).hex()}"
    ns = _seed_custom_tombstone(
        proj, "team_x", gid, "reclassified",
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    # Post-sweep index state: graph_id re-attributed to "" (no ACTIVE row
    # carries the namespace anymore), graph_name kept from the manifest.
    bid = f"team_x/flat_{os.urandom(2).hex()}"
    store.upload(f"backups/{bid}/dump.enc", b"flat")
    store.upload(f"backups/{bid}/manifest.json", b"{}")
    store.upload(
        "ops/legacy-flat-index/team_x.json",
        json.dumps({bid: {"graph_name": ns, "graph_id": ""}}).encode())
    res = run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])
    purged = [p for p in res["purged"] if p["graph_id"] == gid]
    assert len(purged) == 1
    assert purged[0]["artifacts"]["flat_keys"] == 2
    assert purged[0]["artifacts"]["errors"] == []
    assert store.list(f"backups/{bid}/") == []
    idx = json.loads(store.download("ops/legacy-flat-index/team_x.json"))
    assert bid not in idx
    # A live graph's flats (different namespace) are never touched.
    live_ns = _team_graph("team_x")
    live_bid = f"team_x/flat_{os.urandom(2).hex()}"
    store.upload(f"backups/{live_bid}/dump.enc", b"keep")
    store.upload(
        "ops/legacy-flat-index/team_x.json",
        json.dumps({live_bid: {"graph_name": live_ns, "graph_id": "default"}})
        .encode())
    run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])
    assert store.list(f"backups/{live_bid}/") != []  # untouched


@pytest.mark.skipif(_DOCKER_LANE, reason="purge erasure unit tests run embedded; docker lane covered by the hosted trash E2E (#2304)")
class _FlakyDeleteStore(MemoryStorage):
    """#2561 test double: deletes under one object prefix fail once (a
    partial R2 failure), everything else succeeds."""
    def __init__(self, fail_prefix: str):
        super().__init__()
        self._fail_prefix = fail_prefix
        self._failed = False

    def delete(self, key: str):
        if key.startswith(self._fail_prefix) and not self._failed:
            self._failed = True
            raise RuntimeError(f"simulated delete failure: {key}")
        return super().delete(key)


def test_purge_partial_flat_delete_failure_still_rewrites_index(
        shared_proj):
    """#2561 (re-audit P3): when the flat-family deletion partially errors,
    the purge must STILL rewrite the legacy-flat index (drop the erased
    bids) + record the ghosts — the old `if not errors` gate left stale
    index entries whose objects were gone (Inspect over-counted and the
    sweep could resurrect them)."""
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = _FlakyDeleteStore("backups/team_x/flat_fail_")
    gid = f"g_partial_{os.urandom(2).hex()}"
    ns = _seed_custom_tombstone(
        proj, "team_x", gid, "partial",
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    ok_bid = f"team_x/flat_ok_{os.urandom(2).hex()}"
    fail_bid = f"team_x/flat_fail_{os.urandom(2).hex()}"
    store.upload(f"backups/{ok_bid}/dump.enc", b"ok")
    store.upload(f"backups/{fail_bid}/dump.enc", b"fail")
    store.upload(
        "ops/legacy-flat-index/team_x.json",
        json.dumps({
            ok_bid: {"graph_name": ns, "graph_id": ""},
            fail_bid: {"graph_name": ns, "graph_id": ""},
        }).encode())
    res = run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])
    purged = [p for p in res["purged"] if p["graph_id"] == gid]
    assert len(purged) == 1
    # The flaky delete errored but the index was STILL rewritten: both bids
    # dropped (their objects are forfeit — the row is stamped), and both
    # recorded as ghosts so the sweep cannot resurrect them.
    assert any("simulated delete failure" in str(e)
               for e in purged[0]["artifacts"]["errors"])
    idx = json.loads(store.download("ops/legacy-flat-index/team_x.json"))
    assert ok_bid not in idx and fail_bid not in idx
    ghosts = json.loads(store.download("ops/purge-flat-ghosts/team_x.json"))
    assert ok_bid in ghosts and fail_bid in ghosts


def test_purge_residual_erases_own_artifacts_preserves_ambiguous_flats(shared_proj):
    """#2462 + MUST NEVER HAPPEN: when the ownership guard trips (namespace
    retained), the tombstone's OWN gid-keyed artifacts (nested pool) are
    still erased — but a legacy flat matched ONLY by ``graph_name ==
    namespace`` is NOT provably the tombstone's when that namespace does not
    derive from its gid: the guard exists because a LIVE graph may occupy
    it. Ownership is ambiguous → PRESERVE and report, never delete.
    """
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    gid = f"g_resart_{os.urandom(2).hex()}"
    other_ns = f"team_team_x_g_live_{os.urandom(2).hex()}"
    _seed_custom_tombstone(proj, "team_x", gid, "stale", ns=other_ns,
                           deleted_at=(datetime.now(UTC)
                                       - timedelta(days=30)).isoformat())
    store.upload(f"backups/team_x/{gid}/runA/dump.enc", b"blob")
    bid = f"team_x/flat_{os.urandom(2).hex()}"
    store.upload(f"backups/{bid}/dump.enc", b"flat")
    store.upload(
        "ops/legacy-flat-index/team_x.json",
        json.dumps({bid: {"graph_name": other_ns, "graph_id": ""}}).encode())
    res = run_graph_purge(db=proj.db, registry=proj.db.select_graph(
        _REGISTRY_GRAPH), storage=store, org_ids=["team_x"])
    residual = [p for p in res["residuals"] if p["graph_id"] == gid]
    assert len(residual) == 1
    # Namespace retained; the tombstone's OWN gid-keyed nested pool is gone.
    assert other_ns in proj.db.list_graphs()
    assert store.list(f"backups/team_x/{gid}/") == []
    # The ambiguity-matched flat is PRESERVED and REPORTED, never erased.
    assert store.list(f"backups/{bid}/") != []
    assert residual[0]["artifacts"]["ambiguous_flats"] == [bid]
    idx = json.loads(store.download("ops/legacy-flat-index/team_x.json"))
    assert bid in idx  # its objects survive — the index entry must too
    assert _tombstone_props(proj, gid).get("purged_residual") is True


def test_purge_never_erases_flats_of_an_unowned_namespace(shared_proj):
    """MUST NEVER HAPPEN: a purge for graph X must never delete an archive
    that is not provably X's.

    The ownership guard refuses to GRAPH.DELETE a namespace that does not
    derive from the tombstone's gid — precisely because a LIVE graph may
    occupy it (drift / name-based reuse). The legacy-flat family must
    inherit that refusal: a flat matched ONLY by ``graph_name ==
    namespace`` (no gid match) is not provably the tombstone's, so it is
    preserved. Here the drifted namespace belongs to a LIVE custom graph —
    the purge must leave that live graph's legacy archive untouched.
    """
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    # A LIVE custom graph with a legacy flat archive (its index entry is
    # attributed to it by the sweep's ACTIVE-row classification).
    live_gid = f"g_live_{os.urandom(2).hex()}"
    live_ns = f"org_team_x_{live_gid}"
    reg.query(
        "CREATE (g:Graph {id:$gid, org_id:'team_x', name:'live', "
        "kind:'custom', namespace:$ns, status:'active'})",
        params={"gid": live_gid, "ns": live_ns})
    proj.db.select_graph(live_ns).query(
        "CREATE (p:Point {id:'pt-live', content:'c', pointKind:'claim'})")
    live_bid = f"team_x/flat_live_{os.urandom(2).hex()}"
    store.upload(f"backups/{live_bid}/dump.enc", b"live-data")
    store.upload(f"backups/{live_bid}/manifest.json", b"{}")
    # A tombstone whose stored namespace drifted onto the LIVE graph's — the
    # exact condition the ownership guard exists for.
    dead_gid = f"g_dead_{os.urandom(2).hex()}"
    _seed_custom_tombstone(
        proj, "team_x", dead_gid, "dead", ns=live_ns,
        deleted_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
    store.upload(f"backups/team_x/{dead_gid}/runA/dump.enc", b"dead-blob")
    store.upload(
        "ops/legacy-flat-index/team_x.json",
        json.dumps({live_bid: {"graph_name": live_ns,
                               "graph_id": live_gid}}).encode())
    res = run_graph_purge(db=proj.db, registry=reg, storage=store,
                          org_ids=["team_x"])
    residual = [p for p in res["residuals"] if p["graph_id"] == dead_gid]
    assert len(residual) == 1
    # The tombstone's OWN gid-keyed nested pool IS erased...
    assert store.list(f"backups/team_x/{dead_gid}/") == []
    # ...but the LIVE graph's legacy archive is NOT (not provably the
    # tombstone's) — preserved and reported instead.
    assert store.list(f"backups/{live_bid}/") != []
    assert residual[0]["artifacts"]["ambiguous_flats"] == [live_bid]
    assert live_ns in proj.db.list_graphs()  # namespace also retained


# ── #2319 second-region mirror (env-guarded; the cron runs the sweep) ────────


class _FailingMirrorStorage(MemoryStorage):
    """Mirror store that rejects every write — simulates a dead/blocked
    second-region target."""

    def upload(self, key, data, content_type=None):
        raise RuntimeError("mirror endpoint unreachable (503)")


def test_sweep_mirrors_accepted_archive_when_configured(shared_proj):
    """#2319: with a mirror store passed in, every ACCEPTED archive is copied
    (dump.enc + manifest.json) and the per-graph result records the verified
    mirror — byte-identical keys, sha256-backed."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        mirror = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
            mirror=mirror,
        )
        assert res["status"] == "backed_up"
        default_res = res["results"]["team_x"]["graphs"]["default"]
        assert default_res["status"] == "backed_up"
        assert default_res["mirror"]["verified"] is True

        prim_keys = sorted(store.list("backups/team_x/"))
        mir_keys = sorted(mirror.list("backups/team_x/"))
        assert len(prim_keys) == len(BACKUP_OBJECT_SUFFIXES)  # dump.enc + manifest.json + ledger.json
        assert mir_keys == prim_keys  # keys preserved byte-for-byte
        # read-back integrity: mirrored ciphertext matches the primary
        for k in prim_keys:
            assert mirror.download(k) == store.download(k)
        manifest = json.loads(store.download(
            next(k for k in prim_keys if k.endswith("manifest.json"))))
        dump_key = next(k for k in prim_keys if k.endswith("dump.enc"))
        assert hashlib.sha256(mirror.download(dump_key)).hexdigest() == manifest["sha256"]


def test_sweep_without_mirror_is_unchanged(shared_proj):
    """No mirror arg ⇒ no mirror key on the per-graph result and nothing
    copied (byte-for-byte mirror-free behaviour)."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
        )
        default_res = res["results"]["team_x"]["graphs"]["default"]
        assert default_res["status"] == "backed_up"
        assert default_res.get("mirror") is None


def test_sweep_mirror_failure_is_loud_and_primary_survives(shared_proj):
    """#2319: a mirror failure never fails the (already durable) PRIMARY
    backup, but it IS a durability-policy breach when mirroring is
    configured — the graph reports error (visible in /status last_sweep
    graph_failures + streak), never a silent gap."""
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        mirror = _FailingMirrorStorage()
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
            mirror=mirror,
        )
        # headline degrades (default graph errored on the mirror leg)
        assert res["status"] == "no_work"
        assert res["graph_totals"]["errors"] == 1
        default_res = res["results"]["team_x"]["graphs"]["default"]
        assert default_res["status"] == "error"
        assert "mirror failed" in default_res["error"]
        # the primary archive is intact (durable regardless of the mirror)
        prim_keys = sorted(store.list("backups/team_x/"))
        assert len(prim_keys) == len(BACKUP_OBJECT_SUFFIXES)
        assert [k for k in prim_keys if k.endswith("dump.enc")]
        # and the streak is recorded so /status surfaces the breach
        assert res["graph_error_streaks"].get("team_x:default") == 1

def test_sweep_mirror_failure_does_not_claim_the_baseline_advanced(shared_proj,
                                                                 caplog):
    """#12136 (review P2): "baseline advances" is a claim about PERSISTED state.

    The accept-path migration/definition-change lines used to be logged before
    the #2319 mirror leg, which returns `_graph_read_error` on a copy/verify
    failure WITHOUT writing state. A legacy baseline carrying `EpMeta` plus a
    dead mirror therefore logged "archive kept, baseline advances" hourly while
    the baseline was untouched — so the same breach re-detected every sweep and
    the log contradicted the response (`_graph_read_error` carries no
    `label_drift_structural_migrated`).

    The claim now sits after `_write_json`, so a mirror failure logs nothing
    about advancing and the baseline still carries the structural entry.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        proj = _make_env(None, shared_proj)
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        store = MemoryStorage()
        store.upload(
            _graph_state_key("team_x", "default"),
            json.dumps({
                "node_count": 1,
                "label_counts": {"Point": 1, "EpMeta": 1},
                "updated_at": "2000-01-01T00:00:00+00:00",
            }).encode(),
        )
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=_config(),
            mirror=_FailingMirrorStorage(),
        )
        assert res["results"]["team_x"]["graphs"]["default"]["status"] == "error"
        assert not [r for r in caplog.records
                    if "archive kept, baseline advances" in r.getMessage()], (
            "the sweep abandoned before the state write and still claimed the "
            "baseline advanced")
        # …and the baseline is untouched, so the claim would have been false.
        prior = json.loads(store.download(
            _graph_state_key("team_x", "default")))
        assert prior["label_counts"].get("EpMeta") == 1, prior


# ── #2317 scheduled-restore-drill archive selection (pure storage) ──────────


def test_list_drill_candidates_nested_only_oldest_first():
    """Only 5-segment NESTED per-graph pools qualify (legacy flat 4-segment
    keys never — their shape does not name a graph); results are oldest-first
    by manifest created_at."""
    store = MemoryStorage()
    # nested default + custom pools (5 segments)
    for bid, created in (
        ("team_x/default/20260102T000000Z_aa", "2026-01-02T00:00:00+00:00"),
        ("team_x/default/20260103T000000Z_bb", "2026-01-03T00:00:00+00:00"),
        ("team_x/g_c1/20260101T000000Z_cc", "2026-01-01T00:00:00+00:00"),
        ("team_y/default/20260101T120000Z_dd", "2026-01-01T12:00:00+00:00"),
    ):
        store.upload(f"backups/{bid}/dump.enc", b"blob")
        store.upload(
            f"backups/{bid}/manifest.json",
            json.dumps({"created_at": created, "node_count": 1}).encode(),
        )
    # legacy flat (4 segments) + a manifest-less dump — never candidates
    store.upload("backups/team_z/20260104T000000Z_ee/dump.enc", b"flat")
    store.upload("backups/team_x/default/20260104T000000Z_ff/dump.enc", b"nomanifest")

    rows = list_drill_candidates(store)
    assert [r["backup_key"] for r in rows] == [
        "backups/team_x/g_c1/20260101T000000Z_cc/dump.enc",   # oldest overall
        "backups/team_y/default/20260101T120000Z_dd/dump.enc",
        "backups/team_x/default/20260102T000000Z_aa/dump.enc",
        "backups/team_x/default/20260103T000000Z_bb/dump.enc",
    ]
    assert all(r["graph_id"] for r in rows)
    assert rows[0]["org_id"] == "team_x" and rows[0]["graph_id"] == "g_c1"


def test_list_drill_candidates_max_candidates_and_empty():
    """The candidate list is bounded; an empty store yields []."""
    store = MemoryStorage()
    assert list_drill_candidates(store) == []
    for i in range(12):
        bid = f"team_x/default/2026010{i % 9 + 1}T000000Z_{i:02x}"
        store.upload(f"backups/{bid}/dump.enc", b"blob")
        store.upload(
            f"backups/{bid}/manifest.json",
            json.dumps({"created_at": f"2026-01-0{i % 9 + 1}T00:00:00+00:00"}).encode(),
        )
    assert len(list_drill_candidates(store)) == 8  # default max_candidates
    assert len(list_drill_candidates(store, max_candidates=3)) == 3


# ── #3030: the sweep's guard kinds must be able to CLOSE ─────────────────────


def test_sweep_resolutions_blind_census_run_is_not_recovery_evidence():
    """#8040: a run that did not JUDGE the census cannot clear a census incident.

    Both blind arms are the run's own admission, and both carry
    `DR_RECOVERY_STREAK` (2), so counting one of them as "healthy" means ONE
    blind hour plus ONE healthy run clears a live collapse alarm (half or more of
    the peak GONE, i.e. half or less REMAINING — INCLUSIVE at exactly half) while
    the fleet is still down by at least that much. The corrupt arm is the worse of
    the two:
    that same run re-seeds the watermark from its own (collapsed) count, so the
    collapse it could not report becomes permanently invisible.
    """
    from tortoise.backup_sweep import sweep_resolutions

    healthy = {
        "status": "backed_up",
        "incidents": [],
        "results": {"team_a": {"graphs": {"default": {"p0_checked": True}}}},
    }
    # Baseline: a run that DID judge the census is recovery evidence.
    assert ("ENUM_DELTA", "") in sweep_resolutions(healthy)
    # A corrupt roll-up: the guard ran blind this run.
    blind = dict(healthy, census_baseline_unparsable=True)
    assert ("ENUM_DELTA", "") not in sweep_resolutions(blind)
    # …the second: the watermark was re-seeded across definitions.
    reseeded = dict(healthy, census_definition_reseeded=True)
    assert ("ENUM_DELTA", "") not in sweep_resolutions(reseeded)
    # …and the third: a present-but-unusable number, where the same re-seed
    # happened with even less excuse for silence.
    unusable = dict(healthy, census_baseline_unusable=True)
    assert ("ENUM_DELTA", "") not in sweep_resolutions(unusable)
    # The exclusion is scoped to the census kind — the other global guards were
    # still judged by this run, so they must keep resolving.
    assert ("NO_ELIGIBLE_TEAMS", "") in sweep_resolutions(blind)
    assert ("GRAPH_NAME_RESOLUTION_FAIL", "") in sweep_resolutions(blind)


def test_sweep_noop_run_seeds_the_peak_on_a_pre_8040_state(shared_proj):
    """#8040: the deploy day must survive a NO-OP first run.

    The floor `max(_census_peak(state), last_team_count)` is computed for a state
    file that predates the watermark. A no-op run also REWRITES
    `last_team_count` (to 0 here), so a no-op that reads the floor and does not
    PERSIST it consumes the only copy: the next run then sees a peak of 0, does
    not fire, and `sweep_resolutions` clears a live `ENUM_DELTA` while most of the
    fleet is still missing. Seeding is safe against the monotone invariant only
    because the key is absent — a peak already on disk always wins (see
    `test_sweep_noop_run_does_not_lower_a_peak_written_concurrently`).
    """
    from tortoise.backup_sweep import sweep_resolutions

    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    # The pre-#8040 shape: a count, no watermark.
    store.upload(OPS_STATE_KEY, json.dumps({"last_team_count": 112}).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(), org_ids=[],
    )
    assert res["status"] == "no_teams", res
    assert read_ops_state(store)["census_peak"] == 112, read_ops_state(store)
    # …so the NEXT run still measures against 112 instead of a blank slate.
    res2 = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=[f"team_{i}" for i in range(30)],
    )
    enum = [i for i in res2["incidents"] if i["kind"] == "ENUM_DELTA"]
    assert enum, res2["incidents"]
    assert enum[0]["detail"]["previous"] == 112, enum[0]["detail"]
    assert ("ENUM_DELTA", "") not in sweep_resolutions(res2)


def test_sweep_real_run_write_keeps_a_concurrently_raised_peak(shared_proj):
    """#8040: the real-run write takes the monotone max under the lock too.

    `census_peak` is computed from a START-OF-RUN read. A peer process that
    finished in the window would otherwise have its HIGHER peak overwritten by
    this run's stale one, permanently understating the high-water mark so a
    later partial collapse is measured against a lower bar (failing toward
    silence). The double serves the older roll-up to the start-of-run read and
    the newer one to the re-read at write time.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    older = json.dumps({
        "last_team_count": 40, "census_peak": 60,
        "census_peak_source": _stamp(reg),
    }).encode()

    class _RacingStorage(MemoryStorage):
        def __init__(self) -> None:
            super().__init__()
            self.upload(OPS_STATE_KEY, json.dumps({
                "last_team_count": 40, "census_peak": 200,
                "census_peak_source": _stamp(reg),
            }).encode())
            self._served = 0

        def download(self, key):
            if key == OPS_STATE_KEY:
                self._served += 1
                if self._served == 1:
                    return older
            return super().download(key)

    store = _RacingStorage()
    run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_ids=[f"team_{i}" for i in range(45)],
    )
    assert read_ops_state(store)["census_peak"] == 200, read_ops_state(store)


def test_sweep_definition_change_on_a_zero_org_run_files_nothing(shared_proj):
    """#8040: a definition change is not a wipe — on the ZERO arm either.

    `prev_team_count` comes from `last_team_count`, which the PREVIOUS run wrote
    under the OTHER definition, so comparing it across a change is exactly the
    cross-definition compare the stamp exists to prevent. Measured shape: the
    Builder filter enabled on a fleet with 0 eligible orgs paged
    "previous: 112, now: 0" — a wipe alarm for a definition change.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, json.dumps({
        "last_team_count": 112, "census_peak": 112,
        "census_peak_source": _stamp(reg, eligible=True),
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(), org_ids=[],
    )
    assert res.get("census_definition_reseeded") is True, res
    assert not [i for i in res["incidents"] if i["kind"] == "ENUM_DELTA"], res["incidents"]
    # The re-seed is still persisted, so the next run compares within the new
    # definition instead of re-detecting the change.
    assert read_ops_state(store)["census_peak"] == 0, read_ops_state(store)
    assert read_ops_state(store)["census_peak_source"] == _stamp(reg), read_ops_state(store)


def test_sweep_reseed_does_not_lower_a_peak_written_under_the_new_definition(shared_proj):
    """#8040: the re-seed yields to a peer that already wrote under THIS definition.

    A re-seed to 0 is decided from the START-OF-RUN read, but the write re-reads
    the roll-up under the lock. If a peer wrote a peak under the CURRENT
    definition in that window, zeroing it would be last-writer-wins — and it
    fails toward SILENCE, the wrong direction, unlike the acceptance lever.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    foreign = json.dumps({
        "last_team_count": 112, "census_peak": 112,
        "census_peak_source": _stamp(reg, eligible=True),
    }).encode()

    class _RacingStorage(MemoryStorage):
        def __init__(self) -> None:
            super().__init__()
            # The peer's write, under the CURRENT definition.
            self.upload(OPS_STATE_KEY, json.dumps({
                "last_team_count": 112, "census_peak": 112,
                "census_peak_source": _stamp(reg),
            }).encode())
            self._served = 0

        def download(self, key):
            if key == OPS_STATE_KEY:
                self._served += 1
                if self._served == 1:   # start-of-run: still the foreign stamp
                    return foreign
            return super().download(key)

    store = _RacingStorage()
    run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(), org_ids=[],
    )
    state = read_ops_state(store)
    assert state["census_peak"] == 112, state
    assert state["census_peak_source"] == _stamp(reg), state


def test_noop_ops_state_does_not_lower_a_concurrent_peak():
    """#8040: the no-op write may only override the peak on an ACCEPTANCE.

    `_noop_ops_state_write` re-reads the roll-up under the lock, so the value it
    preserves can be NEWER than the caller's start-of-run `census_peak`. Passing
    the start-of-run value on every no-op return makes the "monotone" high-water
    mark last-writer-wins: a concurrent sweep that finished in the window gets
    its higher peak silently lowered back, which is the one invariant the whole
    guard rests on.
    """
    prev = {"last_team_count": 40, "census_peak": 112, "census_peak_source": "x:y"}
    now = datetime.now(UTC)
    # Ordinary no-op: nothing to override — the stored (newer) peak wins.
    out = backup_sweep._noop_ops_state(prev, now)
    assert out["census_peak"] == 112, out
    assert out["census_peak_source"] == "x:y", out
    # Acceptance: the operator's smaller population becomes the new reference.
    accepted = backup_sweep._noop_ops_state(
        prev, now, census_peak=0, census_source="x:y")
    assert accepted["census_peak"] == 0, accepted


def test_sweep_noop_run_reports_an_unparsable_rollup(shared_proj):
    """#8040: the corrupt-roll-up report is carried on the NO-OP return too.

    The flag's docstring claims "EVERY return path, because a corrupt roll-up is
    exactly what makes a run a no-op", and the 0-org return is the one path where
    that is literally true: the run writes no census, so the corruption is the
    only thing an operator can act on.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(OPS_STATE_KEY, b'{"last_team_count": 112, "census_p')
    for cfg, want in ((_config(), "no_teams"),
                      (_config(org_sweep_enabled=True), "no_eligible_teams")):
        store.upload(OPS_STATE_KEY, b'{"last_team_count": 112, "census_p')
        res = run_backup_sweep(
            db=proj.db, registry=reg, storage=store, config=cfg, org_ids=[],
        )
        # Each 0-org arm has its own status and its own incident, and BOTH must
        # carry the flag: a corrupt roll-up is what makes either a no-op.
        assert res["status"] == want, (want, res)
        assert res.get("census_baseline_unparsable") is True, (want, res)


def test_sweep_noop_run_does_not_lower_a_peak_written_concurrently(shared_proj):
    """#8040: the no-op write must not overwrite a NEWER, higher peak.

    `_noop_ops_state_write` re-reads the roll-up under the lock and merge-preserves
    it; the caller's `census_peak` is a START-OF-RUN value. If every no-op return
    passed it, the write would be last-writer-wins for the peak — a concurrent
    sweep that finished inside that window would have its HIGHER peak lowered
    back, breaking the monotone invariant the guard rests on. The storage double
    serves the older roll-up to the start-of-run read and the newer one to the
    locked re-read, which is exactly that window.
    """
    proj = shared_proj
    if proj is None:
        return
    wipe(proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    older = json.dumps({
        "last_team_count": 60, "census_peak": 60,
        "census_peak_source": _stamp(reg),
    }).encode()

    class _RacingStorage(MemoryStorage):
        def __init__(self) -> None:
            super().__init__()
            # The concurrent writer's roll-up, already on the object store.
            self.upload(OPS_STATE_KEY, json.dumps({
                "last_team_count": 60, "census_peak": 112,
                "census_peak_source": _stamp(reg),
            }).encode())
            self._served = 0

        def download(self, key):
            if key == OPS_STATE_KEY:
                self._served += 1
                if self._served == 1:  # start-of-run: pre-race snapshot
                    return older
            return super().download(key)

    store = _RacingStorage()
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store, config=_config(), org_ids=[],
    )
    assert res["status"] == "no_teams", res
    assert read_ops_state(store)["census_peak"] == 112, read_ops_state(store)


def test_sweep_resolutions_clears_guards_a_conclusive_run_did_not_emit():
    """A conclusive sweep that did NOT emit a guard kind is the "condition
    cleared" evidence — before #3030 these four kinds had no resolver on any
    surface and stayed open forever (#2821 was the live case)."""
    from tortoise.backup_sweep import sweep_resolutions

    result = {
        "status": "backed_up",
        "incidents": [],
        "results": {"team_a": {"graphs": {
            "default": {"status": "backed_up", "p0_checked": True},
            "g_x": {"status": "backed_up", "p0_checked": True},
        }}},
    }
    cleared = sweep_resolutions(result)
    assert ("ENUM_DELTA", "") in cleared
    assert ("NO_ELIGIBLE_TEAMS", "") in cleared
    assert ("GRAPH_NAME_RESOLUTION_FAIL", "") in cleared
    assert ("P0_GUARD_FAIL", "team_a") in cleared
    assert ("P0_GUARD_FAIL", "team_a:g_x") in cleared


def test_sweep_resolutions_needs_positive_enumeration_evidence():
    """REVIEW P0: absence of an emission is NOT evidence when the run never
    looked. A 0-team run is exactly what ENUM_DELTA reports — clearing it there
    would silence the #2823 silent-degradation class, and it could never re-fire
    (the same run's ops-state write resets the >0→0 transition)."""
    from tortoise.backup_sweep import sweep_resolutions

    for status in ("no_teams", "no_eligible_teams"):
        cleared = sweep_resolutions({"status": status, "incidents": [], "results": {}})
        assert not [c for c in cleared if c[0] != "P0_GUARD_FAIL"], (status, cleared)
    # A team result WITHOUT a graph map (resolution failure / error) is not
    # evidence either.
    cleared = sweep_resolutions({"status": "backed_up", "incidents": [],
                                 "results": {"team_a": {"status": "resolution"}}})
    assert not [c for c in cleared if c[0] != "P0_GUARD_FAIL"], cleared


def test_sweep_resolutions_only_clears_p0_for_checked_graphs():
    """REVIEW P1: a graph whose dump errored or was aborted by the size guard
    returned BEFORE the P0 guard, so its P0 incident must stay open — only a
    graph that demonstrably ran and passed the guard carries `p0_checked`."""
    from tortoise.backup_sweep import sweep_resolutions

    result = {
        "status": "degraded",
        "incidents": [],
        "results": {"team_a": {"graphs": {
            "default": {"status": "aborted_size_guard"},
            "g_x": {"status": "error", "error": "boom"},
            "g_ok": {"status": "backed_up", "p0_checked": True},
        }}},
    }
    cleared = sweep_resolutions(result)
    assert ("P0_GUARD_FAIL", "team_a:g_ok") in cleared
    assert ("P0_GUARD_FAIL", "team_a") not in cleared
    assert ("P0_GUARD_FAIL", "team_a:g_x") not in cleared


def test_sweep_resolutions_keeps_kinds_this_run_re_emitted():
    """A guard that fires again must stay open — resolution is never blanket."""
    from tortoise.backup_sweep import sweep_resolutions

    # A `degraded` run (it looked; one graph failed the guard) — the only shape
    # that can both re-emit P0_GUARD_FAIL and carry enumeration evidence. A
    # `no_teams` run has `results == {}` by construction, and a `p0_guard_failed`
    # result never carries `p0_checked` (the guard returns before it is set).
    result = {
        "status": "degraded",
        "incidents": [
            {"kind": "ENUM_DELTA", "team_id": "", "detail": {"previous": 3, "now": 0}},
            {"kind": "P0_GUARD_FAIL", "team_id": "team_a", "graph_id": "default",
             "detail": {}},
        ],
        "results": {"team_a": {"graphs": {
            "default": {"status": "p0_guard_failed"},
            "g_ok": {"status": "backed_up", "p0_checked": True},
        }}},
    }
    cleared = sweep_resolutions(result)
    assert ("ENUM_DELTA", "") not in cleared
    assert ("P0_GUARD_FAIL", "team_a") not in cleared
    # A "degraded" run DID look (it has team graph maps), so the global kinds it
    # did not re-emit are cleared — pinned here because the distinction between
    # "degraded" (looked, some graphs failed) and "enum_failed" (could not look)
    # is exactly what a blanket "degraded clears nothing" rule would get wrong.
    assert ("NO_ELIGIBLE_TEAMS", "") in cleared
    assert ("P0_GUARD_FAIL", "team_a:g_ok") in cleared


def test_sweep_resolutions_clears_nothing_on_a_blind_run():
    """A blind run proves nothing: `enum_failed` cannot distinguish "no teams"
    from "could not look", and `already_running` never evaluated anything."""
    from tortoise.backup_sweep import sweep_resolutions

    assert sweep_resolutions({"status": "enum_failed", "incidents": [], "results": {}}) == []
    assert sweep_resolutions({"status": "already_running"}) == []
    # The shape that ONLY the status guard excludes: a blind run that somehow
    # carries enumeration evidence (empty `results` alone already fails the
    # `looked` predicate, so the assertions above passed even without the guard).
    blind_with_evidence = {"status": "enum_failed", "incidents": [], "results": {
        "team_a": {"graphs": {"default": {"status": "backed_up", "p0_checked": True}}},
    }}
    assert sweep_resolutions(blind_with_evidence) == []



def test_backup_sweep_is_the_storage_meter_caller_5331(shared_proj, monkeypatch):
    """#5331 / #4495: the backup sweep is the PRODUCTION caller of the graph
    storage meter — ONE reading per ORG per period.

    `graph_storage.measure_and_record_graph_storage` shipped in #5696 with
    **zero** production callers — no scheduler, no cron, no request path — so
    no org-period ever carried a storage figure. The owner ruled on 2026-09-27
    (#4495) that storage is denominated in MB/GB with purchased overage,
    REPLACING the node cap; a byte allowance can only be enforced against a
    byte reading, so with no caller the ruling is unimplementable.

    This is the tripwire for that dormancy. It FAILS if the sweep stops
    measuring, and — critically — it runs the **REAL** meter over the exact
    object the sweep hands over, because a spy on the recording function alone
    verifies the SHAPE of a call and never its EFFECT.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_st', tier:'pro'})")
        team_g = proj.db.select_graph(_team_graph("team_st"))
        team_g.query("CREATE (p:Point {id:'pt-st', content:'s', pointKind:'claim'})")
        store = MemoryStorage()

        import tortoise.backup_sweep as bs_mod
        from tortoise.graph_storage import measure_projection_storage

        seen: list[tuple] = []

        def _capture(p, **kw):
            # Capture, then delegate to the REAL meter — never bypass it.
            seen.append((p,))
            return measure_projection_storage(p, **kw)

        monkeypatch.setattr(bs_mod, "measure_projection_storage", _capture)
        r = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                             config=_config())
        assert r["results"]["team_st"]["status"] == "backed_up", r["results"]

        # 1. The meter IS called, once for this org's one graph.
        assert len(seen) == 1, (
            f"storage meter called {len(seen)}x, want 1 — the sweep stopped "
            f"being the meter's production caller (#5331)")

        # 2. ⛔ THE P0 TRIPWIRE. The meter reads `proj.db` and `proj.graph_name`
        #    — NOT `.g`. A projection carrying only `.g` yields a FAILED reading
        #    ("no graph handle / graph name supplied") and records NOTHING, so
        #    the feature is a silent no-op. A spy on the recording function
        #    cannot see that: it replaces the very function whose argument
        #    handling is in question. So run the REAL meter over the real object.
        proj_seen = seen[0][0]
        reading = measure_projection_storage(proj_seen)
        assert reading.ok, (
            f"the sweep handed the meter a projection it cannot read: "
            f"{reading.error!r} — it reads `db`/`graph_name`, got "
            f"{sorted(vars(proj_seen))}")
        assert reading.graph_name == _team_graph("team_st"), reading.graph_name
        assert getattr(getattr(proj_seen, "g", None), "name", None) == \
            _team_graph("team_st"), "the reading is on the wrong graph"


def test_sweep_records_one_summed_storage_reading_per_org_5331(shared_proj, monkeypatch):
    """#5331: a MULTI-GRAPH org gets ONE summed reading, not last-graph-wins.

    The metering ledger keys on ``(org_id, period_start)`` — a GAUGE with no
    graph dimension — and `_sweep_graph_list` puts `default` FIRST. So a
    per-graph write lets a small or empty custom graph overwrite the default's
    bytes, silently understating the org. An org's storage is the SUM of its
    graphs. This test fails if the aggregation is dropped (the recorded total
    would then be whichever graph was visited last).
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_sum', tier:'pro'})")
        proj.db.select_graph(_team_graph("team_sum")).query(
            "CREATE (p:Point {id:'pt-sum', content:'s', pointKind:'claim'})")
        ns = "team_team_sum_g_c1"
        reg.query("CREATE (g:Graph {id:'g_c1', org_id:'team_sum', kind:'custom',"
                  " namespace:$ns, status:'active'})", params={"ns": ns})
        proj.db.select_graph(ns).query(
            "CREATE (p:Point {id:'pt-c1', content:'c', pointKind:'claim'})")
        store = MemoryStorage()

        import tortoise.backup_sweep as bs_mod
        from tortoise.graph_storage import GraphStorageReading, measure_projection_storage

        per_graph: list[str] = []
        real_measure = measure_projection_storage

        def _fake_measure(p, **kw):
            name = getattr(p, "graph_name", "")
            per_graph.append(name)
            # Distinct, known values so the SUM is distinguishable from the LAST
            # graph's value (the bug: last-graph-wins would record 3.0, not 8.0).
            total = 5.0 if name == _team_graph("team_sum") else 3.0
            return GraphStorageReading(
                graph_name=name, total_mb=total, samples=100, repeats=1,
                readings_mb=(total,), min_mb=total, max_mb=total,
                spread_mb=0.0, indices_mb=None, node_attributes_mb={},
                ok=True, error=None, measured_at=fresh_iso())

        recorded: list = []
        monkeypatch.setattr(bs_mod, "measure_projection_storage", _fake_measure)
        monkeypatch.setattr(
            bs_mod, "record_graph_storage",
            lambda org_id, reading, **kw: recorded.append((org_id, reading)))

        r = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                             config=_config())
        assert r["results"]["team_sum"]["status"] == "backed_up", r["results"]

        # Both graphs of the org were measured...
        assert len(per_graph) == 2, per_graph
        # ...and EXACTLY ONE reading was written for the org (the ledger's grain).
        assert len(recorded) == 1, (
            f"expected 1 per-org ledger write, got {len(recorded)} — per-graph "
            f"writes make the last graph win (#5331)")
        org_id, reading = recorded[0]
        assert org_id == "team_sum", org_id
        # THE ASSERTION THAT CATCHES LAST-GRAPH-WINS: the SUM, not 3.0.
        assert reading.total_mb == 8.0, (
            f"recorded {reading.total_mb} MB — expected the SUM 8.0; "
            f"recording only the last graph's 3.0 would understate the org")

        assert real_measure is not None  # keep the real import meaningful


def test_sweep_logs_and_survives_a_failed_storage_reading_5331(
        shared_proj, monkeypatch, caplog):
    """#5331: a FAILED reading is VISIBLE and never aborts the backup.

    Two guards in one, because both failures were real: (a) the meter is TOTAL
    by contract, so a discarded non-ok reading is a silent no-op — the exact way
    the meter stayed dormant (DEBUG-only logging); the failure must reach a
    WARNING. (b) Backup durability outranks metering: the backup must still
    complete.
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_sf', tier:'pro'})")
        proj.db.select_graph(_team_graph("team_sf")).query(
            "CREATE (p:Point {id:'pt-sf', content:'s', pointKind:'claim'})")
        store = MemoryStorage()

        import tortoise.backup_sweep as bs_mod
        from tortoise.graph_storage import _failed_reading

        def _fail(p, **kw):
            return _failed_reading(
                getattr(p, "graph_name", ""), 100, 1,
                fresh_iso(), "injected measurement failure")

        recorded: list = []
        monkeypatch.setattr(bs_mod, "measure_projection_storage", _fail)
        monkeypatch.setattr(
            bs_mod, "record_graph_storage",
            lambda org_id, reading, **kw: recorded.append((org_id, reading)))

        import logging
        with caplog.at_level(logging.WARNING, logger="tortoise.backup_sweep"):
            r = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                 config=_config())

        # (b) the backup still happened despite the failed reading.
        assert r["results"]["team_sf"]["status"] == "backed_up", r["results"]
        assert store.list("backups/"), "no backup object written under a failed meter"

        # (a) the failure is LOUD, and the failed reading is not recorded.
        assert "storage metering FAILED" in caplog.text, (
            "a failed storage reading must log at WARNING — a silent no-op is "
            f"how the meter stayed dormant. Got: {caplog.text!r}")
        assert recorded == [], (
            "a FAILED reading must not be written to the ledger — a fabricated "
            "zero would be read as a real storage figure")



def test_sweep_writes_nothing_when_ONE_graph_of_the_org_fails_5331(
        shared_proj, monkeypatch, caplog):
    """#5331: a PARTIAL measurement failure records NOTHING and says so.

    `combine_graph_storage_readings` used to fold the *surviving* graphs into a
    recorded total, so an org whose default graph failed to measure but whose
    small custom graph succeeded got the custom graph's bytes written as the
    ORG's figure — a silent understatement of exactly the cap input this
    exists to supply, with the per-graph failure only at DEBUG. A partial total
    is not a measurement of the org, which is the same rule as "never write a
    fabricated zero".
    """
    with tempfile.TemporaryDirectory() as tmp:  # noqa: F841
        if shared_proj is None:
            return
        wipe(shared_proj)
        proj = shared_proj
        reg = proj.db.select_graph(_REGISTRY_GRAPH)
        reg.query("CREATE (t:Team {id:'team_pt', tier:'pro'})")
        proj.db.select_graph(_team_graph("team_pt")).query(
            "CREATE (p:Point {id:'pt-pt', content:'s', pointKind:'claim'})")
        ns = "team_team_pt_g_c1"
        reg.query("CREATE (g:Graph {id:'g_c1', org_id:'team_pt', kind:'custom',"
                  " namespace:$ns, status:'active'})", params={"ns": ns})
        proj.db.select_graph(ns).query(
            "CREATE (p:Point {id:'pt-c1', content:'c', pointKind:'claim'})")
        store = MemoryStorage()

        import tortoise.backup_sweep as bs_mod
        from tortoise.graph_storage import GraphStorageReading, _failed_reading

        measured: list[str] = []

        def _default_fails(p, **kw):
            name = getattr(p, "graph_name", "")
            measured.append(name)
            if name == _team_graph("team_pt"):  # the DEFAULT graph fails
                return _failed_reading(name, 100, 1, fresh_iso(),
                                       "injected default-graph failure")
            return GraphStorageReading(
                graph_name=name, total_mb=100.0, samples=100, repeats=1,
                readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
                spread_mb=0.0, indices_mb=None, node_attributes_mb={},
                ok=True, error=None, measured_at=fresh_iso())

        recorded: list = []
        monkeypatch.setattr(bs_mod, "measure_projection_storage", _default_fails)
        monkeypatch.setattr(
            bs_mod, "record_graph_storage",
            lambda org_id, reading, **kw: recorded.append((org_id, reading)))

        import logging
        with caplog.at_level(logging.WARNING, logger="tortoise.backup_sweep"):
            r = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                                 config=_config())

        # The backup itself is unaffected — metering never aborts a backup.
        assert r["results"]["team_pt"]["status"] == "backed_up", r["results"]
        assert store.list("backups/"), "backup object must still be written"

        # SELF-SUFFICIENCY: both graphs must actually have been handed to the
        # meter, or this test would also pass via the ALL-failed path and prove
        # nothing about PARTIAL handling.
        assert len(measured) == 2, (
            f"expected both of the org's graphs to be measured, got {measured}")

        # The partial total (100.0 from the custom graph alone) must NOT land.
        assert recorded == [], (
            "a PARTIAL measurement must not be recorded — the surviving graphs' "
            f"sum understates the org. Got: {recorded}")
        assert "storage metering FAILED" in caplog.text, (
            "the per-graph failure must be LOUD, not DEBUG-only — that path is "
            f"how the meter stayed dormant. Got: {caplog.text!r}")
        # ...and the warning must NAME the graph that failed.
        assert _team_graph("team_pt") in caplog.text, caplog.text


def test_every_skip_path_fails_the_aggregate_unit_5331(monkeypatch):
    """#5331 review round 1: ALL THREE skip paths must fail the aggregate.

    This change's headline invariant — "every skipped graph appends a FAILED
    reading, so a partial read can never be recorded as the org's figure" — was
    asserted NOWHERE. MEASURED: reverting `readings.append(_failed_reading(...))`
    at either sibling skip path to a bare `continue` left all 69 tests green, and
    the third path (a measurement RAISE) appended nothing at all, so a two-graph
    org whose data-rich graph raised recorded the SURVIVOR's total as the ORG's
    figure (`('org_a', 5.0, True)`).

    EVERY case therefore carries a survivor: with only the broken graph in the
    list a dropped reading and a failed reading both end in "nothing recorded",
    so the assertion would hold vacuously and prove nothing. Driven through
    `_record_org_storage` with a stub db rather than a real sweep because the
    sweep routes `select_graph` through the backup path too, which would conflate
    the two and make the select-failure case unattributable.
    """
    import tortoise.backup_sweep as bs_mod
    from tortoise.graph_storage import GraphStorageReading

    def _ok(name, total):
        return GraphStorageReading(
            graph_name=name, total_mb=total, samples=100, repeats=1,
            readings_mb=(total,), min_mb=total, max_mb=total, spread_mb=0.0,
            indices_mb=None, node_attributes_mb={}, ok=True, error=None,
            measured_at=fresh_iso())

    class _Db:
        """`select_graph` raises only for the name the case under test injects."""

        def __init__(self, raises_for=None):
            self.raises_for = raises_for

        def select_graph(self, name, *a, **kw):
            if name == self.raises_for:
                raise RuntimeError("injected select_graph raise")
            return object()

    measured: list[str] = []

    def _measure_ok(p, **kw):
        measured.append(p.graph_name)
        return _ok(p.graph_name, 1.0)

    def _measure_raises(p, **kw):
        measured.append(p.graph_name)
        if p.graph_name == "g_meas":
            raise RuntimeError("injected measurement raise")
        return _ok(p.graph_name, 5.0)

    cases = [
        # (a) an `_invalid` row resolves to graph_name == "" — the guard at the
        #     top of the loop, which must not let the survivor through.
        ("invalid-row", [{"graph_id": "a", "graph_name": "g_ok1"},
                         {"graph_id": "g_bad", "graph_name": ""}],
         None, _measure_ok, "g_ok1"),
        # (b) select_graph raises for one of the org's graphs.
        ("select-raises", [{"graph_id": "b", "graph_name": "g_ok2"},
                           {"graph_id": "c", "graph_name": "g_sel"}],
         "g_sel", _measure_ok, "g_ok2"),
        # (c) the measurement itself raises — the fail-open this review found.
        ("measure-raises", [{"graph_id": "d", "graph_name": "g_ok3"},
                            {"graph_id": "e", "graph_name": "g_meas"}],
         None, _measure_raises, "g_ok3"),
    ]

    recorded: list = []
    monkeypatch.setattr(
        bs_mod, "record_graph_storage",
        lambda org_id, reading, **kw: recorded.append((org_id, reading)))

    for label, graphs, raises_for, measure, survivor in cases:
        recorded.clear()
        measured.clear()
        monkeypatch.setattr(bs_mod, "measure_projection_storage", measure)
        bs_mod._record_org_storage(_Db(raises_for), "org_a", graphs)
        # SELF-SUFFICIENCY (review round 2, P3): `recorded == []` alone is
        # one-sided. `_record_org_storage` swallows every Exception, so a fault
        # that aborts it EARLY also records nothing and would leave this test
        # green. MEASURED: injecting a raise as the FIRST statement INSIDE the
        # swallowed `try:` kept it passing. (Placement matters for reproducing
        # that: a raise placed before the `try:` propagates instead of being
        # swallowed, so it errors on the pre-fix tree too and demonstrates
        # nothing.) Assert the healthy survivor was actually handed to the meter
        # — this gates on the meter being CALLED; the positive control below
        # covers the other half, that a reading that IS measured gets recorded.
        assert survivor in measured, (
            f"[{label}] the survivor {survivor!r} never reached the meter, so this "
            f"case proves nothing about the aggregate (measured={measured})")
        assert recorded == [], (
            f"[{label}] a skipped graph MUST fail the aggregate — recording the "
            f"survivors' sum as the ORG's figure is the silent understatement "
            f"this rule exists to prevent. Got: {recorded}")

    # POSITIVE CONTROL (review round 3, P3): every case above asserts that NOTHING
    # was recorded, so a broken recording path would satisfy all of them. MEASURED
    # on the previous revision: forcing `combined = None`, or discarding the
    # survivor's reading, each left this test GREEN. With no skip at all the org's
    # figure MUST be recorded — that is the half the witness assertions cannot see.
    recorded.clear()
    measured.clear()
    monkeypatch.setattr(bs_mod, "measure_projection_storage", _measure_ok)
    bs_mod._record_org_storage(_Db(None), "org_a",
                               [{"graph_id": "f", "graph_name": "g_ok4"}])
    assert [r[1].total_mb for r in recorded] == [1.0], (
        f"a sweep with NO skip must record the org's figure — without this the "
        f"block above is satisfied by any recording path that is broken "
        f"outright. Got: {recorded}")


def test_combine_graph_storage_readings_unit_5331():
    """#5331: DIRECT unit test for the aggregator — the three fixes cycle 3 and 4
    made (summed range ends, `None`-propagating index share, least-precise
    samples) were otherwise unasserted: reverting any of them left every
    integration test green, and the ledger's `min <= total <= max` check accepts
    the wrong range silently. No DB, no fixtures.
    """
    from tortoise.graph_storage import (
        GraphStorageReading,
        _failed_reading,
        combine_graph_storage_readings,
    )

    def _r(name, total, lo, hi, *, samples=100, indices=None, ok=True):
        return GraphStorageReading(
            graph_name=name, total_mb=total, samples=samples, repeats=1,
            readings_mb=(total,), min_mb=lo, max_mb=hi, spread_mb=hi - lo,
            indices_mb=indices, node_attributes_mb={}, ok=ok,
            error=None if ok else "boom", measured_at=fresh_iso())

    # Two graphs each reporting [90, 110]. The honest aggregate is [180, 220] —
    # NOT min(mins)=90 (which would publish a 55% understatement).
    c = combine_graph_storage_readings(
        [_r("a", 100.0, 90.0, 110.0), _r("b", 100.0, 90.0, 110.0)],
        graph_name="org_x")
    assert c.ok, c.error
    assert c.total_mb == 200.0, c.total_mb
    assert c.min_mb == 180.0, f"both range ends must be summed, got min={c.min_mb}"
    assert c.max_mb == 220.0, c.max_mb
    assert c.spread_mb == 40.0, c.spread_mb
    assert c.graph_name == "org_x"

    # An UNKNOWN index share (None) must not be silently dropped from the sum.
    assert combine_graph_storage_readings(
        [_r("a", 1.0, 1.0, 1.0, indices=0.5),
         _r("b", 1.0, 1.0, 1.0, indices=None)]).indices_mb is None
    assert combine_graph_storage_readings(
        [_r("a", 1.0, 1.0, 1.0, indices=0.5),
         _r("b", 1.0, 1.0, 1.0, indices=0.25)]).indices_mb == 0.75

    # Precision: the LEAST-precise input wins (never claim more than you have).
    assert combine_graph_storage_readings(
        [_r("a", 1.0, 1.0, 1.0, samples=100),
         _r("b", 1.0, 1.0, 1.0, samples=10)]).samples == 10

    # A partial failure yields a FAILED reading naming the graph that failed.
    partial = combine_graph_storage_readings(
        [_r("a", 100.0, 100.0, 100.0), _failed_reading("b", 100, 1, "", "boom")])
    assert not partial.ok, "a partial total must not read as ok"
    assert "b" in (partial.error or ""), partial.error

    # No input → nothing to record.
    assert combine_graph_storage_readings([]) is None


# ── #13094 P0 hazard 2: the exemption AS THE SWEEP APPLIES IT ───────────────
def test_the_cutover_collapse_is_not_a_data_loss_candidate_but_a_wipe_still_is(
        shared_proj, monkeypatch):
    """#13094 P0 hazard 2, driven through `run_backup_sweep`, not its helpers.

    ⛔ WHY THIS ROW EXISTS (final review, P2): the previous coverage called
    `_graph_events_retired_by_cutover` / `_check_per_label_drift` in isolation and
    then asserted ARITHMETIC OVER LITERALS, so it could not see whether the sweep
    APPLIED the exemption — mutating
    `effective_prev_count = prev_node_count - retired_graph_events` back to
    `= prev_node_count` (i.e. restoring the false `drop_pct` accusation) left the
    suite GREEN. This drives the real decision:

    * a `record_only` sweep that sees the change feed retired, with the rest of
      the graph intact, must NOT be a `data_loss_candidate` (the archive it would
      delete is the good one); and
    * the SAME rung must still accuse a real wipe that happens alongside it.
    """
    import tortoise.event_record as er_mod

    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    team = proj.db.select_graph(_team_graph("team_x"))

    # The pre-cutover population: 1 Point (from `_make_env`) + 3 feed rows.
    team.query(
        "UNWIND range(1, 3) AS s CREATE (:GraphEvent {seq: s, event_id: 'e' + toString(s), "
        "type: 'PointAdded', payload: '{}', ts: '2026-12-10T00:00:00Z'})")
    # the baseline sweep records node_count AND the per-label census
    first = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
    assert first["results"]["team_x"]["status"] == "backed_up", first["results"]["team_x"]
    baseline = read_org_state(store, "team_x")
    assert baseline["label_counts"].get("GraphEvent") == 3, baseline.get("label_counts")

    # The CUTOVER: the strip removes the feed label only. Nothing else moves.
    monkeypatch.setenv(er_mod.MODE_ENV, er_mod.MODE_RECORD_ONLY)
    team.query("MATCH (e:GraphEvent) DETACH DELETE e")

    second = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
    res = second["results"]["team_x"]
    assert res["status"] != "data_loss_candidate", (
        "the planned cutover collapse (4 -> 1 nodes, 100% of :GraphEvent) was "
        f"accused of data loss: {res}")
    assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in second["incidents"]), \
        second["incidents"]

    # ── and the SAME rung still accuses a real wipe alongside it ──────────
    team.query("MATCH (p:Point) DETACH DELETE p")
    third = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
    res3 = third["results"]["team_x"]
    assert res3["status"] == "data_loss_candidate", (
        "a real Point wipe (1 -> 0 nodes) on the cutover rung must still be a "
        f"data-loss candidate: {res3}")
    assert any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in third["incidents"]), \
        third["incidents"]


# ── Resilient backups: default carry-forward, pin-and-quarantine ────────────
def _seed_points_on(proj, graph_name: str, n: int) -> None:
    g = proj.db.select_graph(graph_name)
    g.query(
        "UNWIND range(1, $n) AS i CREATE (:Point {id:'p-'+toString(i), "
        "content:'c', pointKind:'claim'})",
        params={"n": n},
    )


def _seed_pooled_archive(store, backup_id: str, *, created_at: str,
                         prefix: str = "backups", graph_name: str = "g") -> None:
    org = backup_id.split("/")[0]
    manifest = {
        "backup_id": backup_id, "org_id": org, "graph_name": graph_name,
        "created_at": created_at, "node_count": 1, "edge_count": 0,
        "sha256": "x", "format": "tortoise-logical-dump-v1",
    }
    store.upload(f"{prefix}/{backup_id}/dump.enc", b"blob")
    store.upload(f"{prefix}/{backup_id}/manifest.json",
                 json.dumps(manifest).encode())


def test_default_graph_promotion_migrates_baseline_from_alias_and_pins_old(
        shared_proj, caplog):
    if shared_proj is None:
        return
    wipe(shared_proj)
    proj = shared_proj
    org = "team_promo"
    promoted_gid = "g_promo1"
    promoted_ns = _MYAPP_GRAPH if _DOCKER_LANE else f"org_{org}_{promoted_gid}"
    old_ns = _BETA_GRAPH if _DOCKER_LANE else f"team_{org}"
    _seed_points_on(proj, promoted_ns, 2)
    _seed_points_on(proj, old_ns, 1)
    cp = FakeControlPlane().seed("organizations", [
        {"id": org, "graph_name": promoted_ns, "tier": "pro",
         "backup_enabled": True},
    ]).seed("graphs", [
        {"id": "g_olddef", "org_id": org, "name": "default",
         "kind": "default", "namespace": old_ns, "status": "active",
         "recording": None, "auto_inject": None, "created_at": "0"},
        {"id": promoted_gid, "org_id": org, "name": "live",
         "kind": "custom", "namespace": promoted_ns, "status": "active",
         "recording": None, "auto_inject": None, "created_at": "1"},
    ])
    store = MemoryStorage()
    old_bid = f"{org}/default/20200101T000000Z_deadbeef"
    _seed_pooled_archive(store, old_bid, created_at="2020-01-01T00:00:00+00:00")
    store.upload(_graph_state_key(org, "default"), json.dumps({
        "graph_name": old_ns, "node_count": 50,
        "label_counts": {"Point": 50},
        "latest_object_key": f"backups/{old_bid}/dump.enc",
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    store.upload(_graph_state_key(org, promoted_gid), json.dumps({
        "graph_name": promoted_ns, "node_count": 2,
        "label_counts": {"Point": 2},
        "latest_object_key": f"backups/{org}/{promoted_gid}/old/dump.enc",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=cp, storage=store,
        config=_config(retention_weekly=0), org_ids=[org],
    )
    res_default = res["results"][org]["graphs"]["default"]
    assert res_default["status"] == "backed_up", res_default
    state = read_graph_state(store, org, "default")
    assert state["graph_name"] == promoted_ns, state
    assert state["node_count"] == 2, state
    pins = read_pinned_backup_ids(store, org, "default")
    assert old_bid in pins, pins
    assert any(old_bid in k for k in store.list(f"backups/{org}/default/")), (
        "the old default archive was pruned despite being pinned")
    assert "default_graph_baseline_migrated_from_alias" in caplog.text
    assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res["incidents"])


@pytest.mark.skipif(_DOCKER_LANE, reason="legacy org name is not seamed on docker")
def test_default_graph_legacy_rename_pins_old_and_starts_fresh(shared_proj, caplog):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj, seed_point=False)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    _seed_team_graph(proj, "team_x", 2)
    # Keep the OLD namespace as an ACTIVE registry graph row: that makes the
    # registry-inactive arm return False, so ONLY the legacy rename OR-arm can
    # carry the baseline forward (isolates the branch against a mutant).
    reg.query(
        "CREATE (g:Graph {id:'g_old_legacy', org_id:'team_x', kind:'custom', "
        "namespace:'team_team_x', status:'active'})")
    store = MemoryStorage()
    old_ns = "team_team_x"
    new_ns = _team_graph("team_x")
    old_bid = "team_x/default/20200101T000000Z_aaaaaaaa"
    _seed_pooled_archive(store, old_bid, created_at="2020-01-01T00:00:00+00:00")
    store.upload(_graph_state_key("team_x", "default"), json.dumps({
        "graph_name": old_ns, "node_count": 10,
        "label_counts": {"Point": 10},
        "latest_object_key": f"backups/{old_bid}/dump.enc",
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store,
        config=_config(retention_weekly=0), org_ids=["team_x"],
    )
    org_res = res["results"]["team_x"]
    assert org_res["status"] == "backed_up", org_res
    state = read_graph_state(store, "team_x", "default")
    assert state["graph_name"] == new_ns, state
    assert state["node_count"] == 2, state
    assert old_bid in read_pinned_backup_ids(store, "team_x", "default")
    assert any(old_bid in k for k in store.list("backups/team_x/default/"))
    assert "default_graph_pointer_changed" in caplog.text
    assert not any(i["kind"] == "DATA_LOSS_CANDIDATE" for i in res["incidents"])


def test_default_graph_tombstoned_old_pointer_starts_fresh(shared_proj, caplog):
    if shared_proj is None:
        return
    wipe(shared_proj)
    proj = shared_proj
    org = "team_repl"
    new_ns = _MYAPP_GRAPH if _DOCKER_LANE else f"org_{org}_g_new"
    old_ns = "team_old_deleted"
    _seed_points_on(proj, new_ns, 2)
    cp = FakeControlPlane().seed("organizations", [
        {"id": org, "graph_name": new_ns, "tier": "pro",
         "backup_enabled": True},
    ]).seed("graphs", [
        {"id": "g_old", "org_id": org, "name": "old", "kind": "default",
         "namespace": old_ns, "status": "deleted", "created_at": "0"},
    ])
    store = MemoryStorage()
    old_bid = f"{org}/default/20200101T000000Z_bbbbbbbb"
    _seed_pooled_archive(store, old_bid, created_at="2020-01-01T00:00:00+00:00")
    store.upload(_graph_state_key(org, "default"), json.dumps({
        "graph_name": old_ns, "node_count": 10,
        "label_counts": {"Point": 10},
        "latest_object_key": f"backups/{old_bid}/dump.enc",
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=cp, storage=store,
        config=_config(retention_weekly=0), org_ids=[org],
    )
    org_res = res["results"][org]
    assert org_res["status"] == "backed_up", org_res
    state = read_graph_state(store, org, "default")
    assert state["graph_name"] == new_ns, state
    assert state["node_count"] == 2, state
    assert old_bid in read_pinned_backup_ids(store, org, "default")
    assert any(old_bid in k for k in store.list(f"backups/{org}/default/"))
    assert "default_graph_pointer_changed" in caplog.text


def test_default_graph_empty_replacement_still_fires_data_loss(shared_proj):
    if shared_proj is None:
        return
    wipe(shared_proj)
    proj = shared_proj
    org = "team_empty"
    new_ns = _MYAPP_GRAPH if _DOCKER_LANE else f"org_{org}_g_new"
    old_ns = "team_old_empty"
    proj.db.select_graph(new_ns)  # exists, 0 nodes
    cp = FakeControlPlane().seed("organizations", [
        {"id": org, "graph_name": new_ns, "tier": "pro",
         "backup_enabled": True},
    ])
    store = MemoryStorage()
    old_bid = f"{org}/default/20200101T000000Z_cccccccc"
    store.upload(_graph_state_key(org, "default"), json.dumps({
        "graph_name": old_ns, "node_count": 10,
        "label_counts": {"Point": 10},
        "latest_object_key": f"backups/{old_bid}/dump.enc",
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=cp, storage=store, config=_config(), org_ids=[org],
    )
    org_res = res["results"][org]
    assert org_res["status"] == "data_loss_candidate", org_res
    inc = next(i for i in res["incidents"]
               if i["kind"] == "DATA_LOSS_CANDIDATE")
    assert inc["detail"]["previous"] == 10 and inc["detail"]["now"] == 0, inc
    assert read_pinned_backup_ids(store, org, "default") == frozenset()
    state = read_graph_state(store, org, "default")
    assert state["graph_name"] == old_ns, state
    assert state["node_count"] == 10, state


def test_default_graph_registry_error_fails_closed_no_migration(
        shared_proj, caplog):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    store = MemoryStorage()
    old_bid = "team_x/default/20200101T000000Z_dddddddd"
    store.upload(_graph_state_key("team_x", "default"), json.dumps({
        "graph_name": "vanished_old_graph", "node_count": 10,
        "label_counts": {"Point": 10},
        "latest_object_key": f"backups/{old_bid}/dump.enc",
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    incidents: list[dict] = []
    res = backup_sweep._backup_graph(
        db=proj.db, registry=ErrorControlPlane(), storage=store,
        config=_config(), org_id="team_x",
        graph={"graph_id": "default", "graph_name": _team_graph("team_x")},
        now=datetime.now(UTC), incidents=incidents,
    )
    assert res["status"] == "data_loss_candidate", res
    assert "default_graph_pointer_changed" not in caplog.text
    assert any("NOT migrating" in r.getMessage() for r in caplog.records)
    raw = json.loads(store.download(_pins_key("team_x", "default")))
    assert raw["pins"][old_bid]["reason"] == "data_loss_candidate_pre_drop", raw
    assert read_graph_state(store, "team_x", "default")["graph_name"] == (
        "vanished_old_graph")


def test_default_graph_bookkeeping_only_replacement_is_still_empty(
        shared_proj, caplog):
    if shared_proj is None:
        return
    wipe(shared_proj)
    proj = shared_proj
    org = "team_book"
    new_ns = _MYAPP_GRAPH if _DOCKER_LANE else f"org_{org}_g_new"
    old_ns = "team_old_book"
    g = proj.db.select_graph(new_ns)
    g.query("CREATE (:Meta {key:'point_fts_v2'})")
    cp = FakeControlPlane().seed("organizations", [
        {"id": org, "graph_name": new_ns, "tier": "pro",
         "backup_enabled": True},
    ])
    store = MemoryStorage()
    old_bid = f"{org}/default/20200101T000000Z_11111111"
    store.upload(_graph_state_key(org, "default"), json.dumps({
        "graph_name": old_ns, "node_count": 10,
        "label_counts": {"Point": 10},
        "latest_object_key": f"backups/{old_bid}/dump.enc",
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    res = run_backup_sweep(
        db=proj.db, registry=cp, storage=store, config=_config(), org_ids=[org],
    )
    org_res = res["results"][org]
    assert org_res["status"] == "data_loss_candidate", org_res
    inc = next(i for i in res["incidents"]
               if i["kind"] == "DATA_LOSS_CANDIDATE")
    assert inc["detail"]["previous"] == 10 and inc["detail"]["now"] == 0, inc
    assert "default_graph_pointer_changed" not in caplog.text
    assert read_pinned_backup_ids(store, org, "default") == frozenset()
    state = read_graph_state(store, org, "default")
    assert state["graph_name"] == old_ns and state["node_count"] == 10, state


def test_default_graph_active_prior_row_still_no_migration(
        shared_proj, caplog):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    old_ns = "team_old_active"
    reg.query(
        "CREATE (g:Graph {id:'g_old_active', org_id:'team_x', "
        "kind:'custom', namespace:'team_old_active', status:'active'})")
    store = MemoryStorage()
    store.upload(_graph_state_key("team_x", "default"), json.dumps({
        "graph_name": old_ns, "node_count": 10,
        "label_counts": {"Point": 10},
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    incidents: list[dict] = []
    res = backup_sweep._backup_graph(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_id="team_x",
        graph={"graph_id": "default", "graph_name": _team_graph("team_x")},
        now=datetime.now(UTC), incidents=incidents,
    )
    assert res["status"] == "data_loss_candidate", res
    assert "default_graph_pointer_changed" not in caplog.text
    assert any("NOT migrating the baseline" in r.getMessage()
               for r in caplog.records)
    assert read_pinned_backup_ids(store, "team_x", "default") == frozenset()
    assert read_graph_state(store, "team_x", "default")["graph_name"] == (
        old_ns)


def test_data_loss_candidate_pin_and_quarantine_overall_drop(
        shared_proj, monkeypatch):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    _seed_team_graph(proj, "team_x", 9)  # 1 from _make_env + 9 = 10
    store = MemoryStorage()
    cfg = _config(retention_weekly=0)
    first = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=cfg)
    assert first["results"]["team_x"]["status"] == "backed_up"
    prior_bid = _backup_id_from_object_key(
        read_org_state(store, "team_x")["latest_object_key"])
    old_q_bid = "team_x/default/20200101T000000Z_eeeeeeee"
    _seed_pooled_archive(store, old_q_bid,
                         created_at="2020-01-01T00:00:00+00:00",
                         prefix="quarantine")
    # drop 6 of 10 Points → 4 remains (<50%)
    proj.db.select_graph(_team_graph("team_x")).query(
        "MATCH (p:Point) WITH p LIMIT 6 DETACH DELETE p")
    prefixes: list[str] = []
    orig_create = backup_sweep.create_backup

    def _spy_create(*args, **kwargs):
        prefixes.append(kwargs.get("prefix", "backups"))
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(backup_sweep, "create_backup", _spy_create)
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=cfg)
    assert "quarantine" in prefixes, prefixes
    org_res = res["results"]["team_x"]
    assert org_res["status"] == "data_loss_candidate", org_res
    new_bid = org_res["quarantined_backup_id"]
    assert new_bid and new_bid != prior_bid
    inc = next(i for i in res["incidents"]
               if i["kind"] == "DATA_LOSS_CANDIDATE")
    assert inc["detail"]["quarantined_backup_id"] == new_bid, inc["detail"]
    assert inc["detail"]["drop_pct"] == 60.0, inc["detail"]
    # backups/ has only the baseline archive; the suspect snapshot is in quarantine/
    backup_manifests = [k for k in store.list("backups/team_x/default/")
                        if k.endswith("manifest.json")]
    assert all(prior_bid in k for k in backup_manifests), backup_manifests
    assert not any(new_bid in k for k in store.list("backups/"))
    qkeys = store.list(f"quarantine/{new_bid}/")
    assert any(k.endswith("dump.enc") for k in qkeys), qkeys
    assert any(k.endswith("manifest.json") for k in qkeys), qkeys
    assert any(k.endswith("ledger.json") for k in qkeys), qkeys
    # bounded quarantine prune removed the 2020 quarantine archive, kept fresh
    assert not any(old_q_bid in k for k in store.list("quarantine/"))
    # pre-drop healthy baseline pinned with metadata; baseline did NOT advance
    pins = read_pinned_backup_ids(store, "team_x", "default")
    assert prior_bid in pins, pins
    raw_pins = json.loads(store.download(_pins_key("team_x", "default")))
    assert raw_pins["pins"][prior_bid]["reason"] == "data_loss_candidate_pre_drop"
    assert read_org_state(store, "team_x")["node_count"] == 10


def test_data_loss_candidate_pin_and_quarantine_per_label_drift(shared_proj):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    _seed_team_graph(proj, "team_x", 9)  # 10 Points total
    store = MemoryStorage()
    old_bid = "team_x/default/20200101T000000Z_ffffffff"
    _seed_pooled_archive(store, old_bid, created_at="2020-01-01T00:00:00+00:00")
    store.upload(_graph_state_key("team_x", "default"), json.dumps({
        "graph_name": _team_graph("team_x"), "node_count": 15,
        "label_counts": {"Point": 10, "Invitation": 5},
        "latest_object_key": f"backups/{old_bid}/dump.enc",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }).encode())
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store,
                           config=_config(retention_weekly=0))
    org_res = res["results"]["team_x"]
    assert org_res["status"] == "data_loss_candidate", org_res
    inc = next(i for i in res["incidents"]
               if i["kind"] == "DATA_LOSS_CANDIDATE")
    assert "Invitation" in inc["detail"]["label_breaches"], inc["detail"]
    new_bid = org_res["quarantined_backup_id"]
    assert inc["detail"]["quarantined_backup_id"] == new_bid
    assert not any(new_bid in k for k in store.list("backups/"))
    assert any(k.endswith("manifest.json")
               for k in store.list(f"quarantine/{new_bid}/"))
    assert old_bid in read_pinned_backup_ids(store, "team_x", "default")
    assert read_graph_state(store, "team_x", "default")["node_count"] == 15


def test_data_loss_candidate_post_dump_catch_quarantines_from_backups(
        shared_proj, monkeypatch):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    _seed_team_graph(proj, "team_x", 9)
    store = MemoryStorage()
    cfg = _config(retention_weekly=0)
    first = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=cfg)
    assert first["results"]["team_x"]["status"] == "backed_up"
    prior_bid = _backup_id_from_object_key(
        read_org_state(store, "team_x")["latest_object_key"])
    # Mid-dump race: pre-dump content count sees all 10 Points (no breach) and
    # uploads to backups/; the graph then loses 6 Points BEFORE the dump runs,
    # so the manifest reports 4 and the post-dump guard must quarantine the
    # just-uploaded backups/ archive via _quarantine_uploaded.
    prefixes: list[str] = []
    orig_create = backup_sweep.create_backup

    def _shrink_then_dump(*args, **kwargs):
        prefixes.append(kwargs.get("prefix", "backups"))
        proj.db.select_graph(_team_graph("team_x")).query(
            "MATCH (p:Point) WITH p LIMIT 6 DETACH DELETE p")
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(backup_sweep, "create_backup", _shrink_then_dump)
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=cfg)
    assert prefixes == ["backups"], prefixes
    org_res = res["results"]["team_x"]
    assert org_res["status"] == "data_loss_candidate", org_res
    new_bid = org_res["quarantined_backup_id"]
    inc = next(i for i in res["incidents"]
               if i["kind"] == "DATA_LOSS_CANDIDATE")
    assert inc["detail"]["quarantined_backup_id"] == new_bid
    assert not any(f"backups/{new_bid}" in k for k in store.list("backups/"))
    assert any(k.endswith("dump.enc")
               for k in store.list(f"quarantine/{new_bid}/"))
    qledger = json.loads(
        store.download(f"quarantine/{new_bid}/ledger.json").decode())
    assert qledger["self_key"] == f"quarantine/{new_bid}/ledger.json"
    assert all(o["key"].startswith(f"quarantine/{new_bid}/")
               for o in qledger["objects"])
    assert verify_ledger(store, qledger).ok
    assert prior_bid in read_pinned_backup_ids(store, "team_x", "default")
    assert read_org_state(store, "team_x")["node_count"] == 10


def test_default_graph_content_count_failure_fails_closed_no_migration(
        shared_proj, monkeypatch, caplog):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(_graph_state_key("team_x", "default"), json.dumps({
        "graph_name": "team_old_count_fail", "node_count": 10,
        "label_counts": {"Point": 10},
        "updated_at": "2020-01-01T00:00:00+00:00",
    }).encode())
    def _boom(*_a, **_k):
        raise RuntimeError("content count unavailable")
    monkeypatch.setattr(backup_sweep, "count_data_nodes", _boom)
    incidents: list[dict] = []
    res = backup_sweep._backup_graph(
        db=proj.db, registry=reg, storage=store, config=_config(),
        org_id="team_x",
        graph={"graph_id": "default", "graph_name": _team_graph("team_x")},
        now=datetime.now(UTC), incidents=incidents,
    )
    assert res["status"] == "data_loss_candidate", res
    assert "default_graph_pointer_changed" not in caplog.text
    assert any("content_count_unavailable" in r.getMessage()
               or "content-node count could not be read" in r.getMessage()
               for r in caplog.records)
    assert read_pinned_backup_ids(store, "team_x", "default") == frozenset()
    assert read_graph_state(store, "team_x", "default")["graph_name"] == (
        "team_old_count_fail")


def test_empty_data_loss_candidate_still_deletes_and_never_quarantines(shared_proj):
    if shared_proj is None:
        return
    proj = _make_env(None, shared_proj, seed_point=False)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(_graph_state_key("team_x", "default"), json.dumps({
        "node_count": 1, "label_counts": {"Point": 1},
        "updated_at": "2026-01-01T00:00:00+00:00",
    }).encode())
    res = run_backup_sweep(db=proj.db, registry=reg, storage=store, config=_config())
    org_res = res["results"]["team_x"]
    assert org_res["status"] == "data_loss_candidate", org_res
    assert "quarantined_backup_id" not in org_res
    inc = next(i for i in res["incidents"]
               if i["kind"] == "DATA_LOSS_CANDIDATE")
    assert "quarantined_backup_id" not in inc["detail"]
    assert store.list("quarantine/") == []
    assert not [k for k in store.list("backups/") if k.endswith("dump.enc")]


def test_pin_helpers_idempotent_and_corrupt_fail_soft(caplog):
    store = MemoryStorage()
    assert read_pinned_backup_ids(store, "team_p", "default") == frozenset()
    store.upload(_pins_key("team_p", "default"), b"{corrupt")
    assert read_pinned_backup_ids(store, "team_p", "default") == frozenset()
    assert "corrupt" in caplog.text
    now = datetime.now(UTC)
    pin_backup_id(store, "team_p", "default", "team_p/default/bid1",
                  reason="why1", now=now)
    pin_backup_id(store, "team_p", "default", "team_p/default/bid1",
                  reason="why2", now=now)
    assert read_pinned_backup_ids(store, "team_p", "default") == frozenset(
        {"team_p/default/bid1"})
    raw = json.loads(store.download(_pins_key("team_p", "default")))
    assert raw["pinned_ids"] == ["team_p/default/bid1"]
    assert raw["pins"]["team_p/default/bid1"]["reason"] == "why1"
    assert _backup_id_from_object_key(
        "backups/team_p/default/bid1/dump.enc") == "team_p/default/bid1"
    assert _backup_id_from_object_key("ops/other") == ""
    assert _backup_id_from_object_key(None) == ""


def test_mid_dump_recovery_promotes_quarantine_archive_to_backups(
        shared_proj, monkeypatch):
    if shared_proj is None:
        return
    wipe(shared_proj)
    proj = shared_proj
    org = "team_recover"
    ns = _team_graph(org)
    _seed_points_on(proj, ns, 2)
    reg = proj.db.select_graph(_REGISTRY_GRAPH)
    store = MemoryStorage()
    store.upload(_graph_state_key(org, "default"), json.dumps({
        "graph_name": ns, "node_count": 10,
        "label_counts": {"Point": 10},
        "latest_object_key": f"backups/{org}/default/old/dump.enc",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }).encode())

    import tortoise.backup_sweep as bs
    orig_create = bs.create_backup

    def _grow_and_backup(*args, **kwargs):
        assert kwargs.get("prefix") == "quarantine", kwargs
        _seed_points_on(proj, ns, 8)
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(bs, "create_backup", _grow_and_backup)
    orig_eval = bs._evaluate_nonempty_data_loss_guard
    calls = {"n": 0}

    def _eval_once_breach_then_ok(**kw):
        calls["n"] += 1
        if calls["n"] == 2:
            kw = dict(kw, node_count=10, label_counts={"Point": 10})
        return orig_eval(**kw)

    monkeypatch.setattr(bs, "_evaluate_nonempty_data_loss_guard",
                        _eval_once_breach_then_ok)
    res = run_backup_sweep(
        db=proj.db, registry=reg, storage=store,
        config=_config(retention_weekly=0), org_ids=[org],
    )
    gr = res["results"][org]["graphs"]["default"]
    assert gr["status"] == "backed_up", gr
    state = read_graph_state(store, org, "default")
    assert state["latest_object_key"].startswith(f"backups/{org}/default/")
    bid = _backup_id_from_object_key(state["latest_object_key"])
    assert store.download(f"backups/{bid}/dump.enc")
    assert store.download(f"backups/{bid}/manifest.json")
    ledger = json.loads(store.download(f"backups/{bid}/ledger.json").decode())
    assert ledger["self_key"].startswith(f"backups/{bid}/")
    assert all(o["key"].startswith(f"backups/{bid}/") for o in ledger["objects"])
    assert not any(bid in k for k in store.list(f"quarantine/{org}/default/"))


@pytest.mark.parametrize("fault", ["short", "manifest", "bytes", "sha256", "readback", None])
def test_quarantine_promotion_checks_original_dump(fault):
    source = "quarantine/team/run/dump.enc"

    uploads = []

    class Store(MemoryStorage):
        def upload_file(self, key, path, content_type=None):
            uploads.append(key)
            super().upload_file(key, path, content_type)

        def download_to_file(self, key, path):
            super().download_to_file(key, path)
            if (fault == "short" and key == source) or (fault == "readback" and key != source):
                os.truncate(path, len(blob) - 1)

    store = Store()
    blob = b"intact encrypted archive"
    digest = hashlib.sha256(blob).hexdigest()
    store.upload(source, blob)
    manifest = {"sha256": "bad" if fault == "manifest" else digest}
    store.upload("quarantine/team/run/manifest.json", json.dumps(manifest).encode())
    if fault != "short":  # Pre-ledger archives still have a manifest.
        entry = {
            "key": source,
            "bytes": 1 if fault == "bytes" else len(blob),
            "sha256": "bad" if fault == "sha256" else digest,
        }
        store.upload("quarantine/team/run/ledger.json", json.dumps({"objects": [entry]}).encode())
    before = {key: store.download(key) for key in store.list("")}
    moved = backup_sweep._move_backup_prefix(
        store, "team/run", src_prefix="quarantine", dst_prefix="backups"
    )
    if fault:
        assert not moved
        if fault != "readback":
            assert not uploads
        assert {key: store.download(key) for key in store.list("")} == before
    else:
        assert moved and not store.list("quarantine/")
        assert store.download("backups/team/run/dump.enc") == blob
