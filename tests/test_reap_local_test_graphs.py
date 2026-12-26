"""tortoise#4103 / agent-infra#4543 — the LOCAL test/eval graph reaper's safety pins.

Hermetic: fake containers, fake docker, fake FalkorDB handles. The behaviours that
matter are the destructive ones:

1. a DATA-BEARING graph whose name matches a residue pattern is spared;
2. nothing is deleted without a COMPLETED, copied and verified RDB snapshot;
3. a dry run over the three local containers reports zero deletions against the
   protected set (and even `--apply` never touches it);
4. the age gate never reaps a graph younger than `min_age_hours`;
5. every delete routes through `safe_graph_delete` (no blind DETACH on a stale name);
6. the schedule installer renders the `--apply` job and refuses a worktree install;
7. the tool/config/installer changes select their own suite in CI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import types
from pathlib import Path

from tools.reap_local_test_graphs import (
    BUCKET_KEPT_DATA,
    BUCKET_KEPT_NOT_NOMINATED,
    BUCKET_KEPT_TOO_YOUNG,
    BUCKET_PROTECTED,
    BUCKET_REAPABLE,
    BUCKET_REFUSED_UNREADABLE,
    MANDATORY_PROTECTED,
    Config,
    ContainerSpec,
    DockerFalkorContainer,
    GraphAbsent,
    Refusal,
    SnapshotResult,
    apply_plan,
    build_report,
    classify_graph,
    load_config,
)

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000.0
OLD = NOW - 48 * 3600.0


def _write_ledger(path: Path, keys: list[str], first_seen: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "seen": {k: first_seen for k in keys}}), encoding="utf-8"
    )


class FakeStore:
    """A local container double: content counts + recorded deletes + snapshot verdict."""

    def __init__(
        self,
        name: str,
        graphs: dict[str, dict],
        *,
        snapshot_ok: bool = True,
        snapshot_detail: str = "BGSAVE ok; copied dump.rdb",
    ) -> None:
        self.name = name
        self.graphs = graphs
        self.delete_calls: list[str] = []
        self.deleted: list[str] = []
        self.snapshot_calls: list[dict] = []
        self._snapshot_ok = snapshot_ok
        self._snapshot_detail = snapshot_detail
        self.list_error: Exception | None = None

    def list_graphs(self) -> list[str]:
        if self.list_error is not None:
            raise self.list_error
        return list(self.graphs)

    def read_content(self, graph: str) -> tuple[int, list[str]]:
        entry = self.graphs[graph]
        if entry.get("content_error"):
            raise RuntimeError("node-count read failed")
        return int(entry.get("nodes", 0)), list(entry.get("labels", []))

    def graph_exists(self, graph: str) -> bool:
        return graph in self.graphs

    def delete_graph(self, graph: str) -> bool:
        self.delete_calls.append(graph)
        if graph in self.graphs:
            self.graphs.pop(graph)
            self.deleted.append(graph)
            return True
        return False

    def snapshot(self, backup_dir, *, now=None, timeout_s=60.0, poll_s=1.0) -> SnapshotResult:
        self.snapshot_calls.append({"backup_dir": str(backup_dir), "now": now})
        return SnapshotResult(
            self._snapshot_ok, self._snapshot_detail, str(Path(backup_dir) / f"{self.name}.rdb")
        )


def _config(*, nominate=("test_*",), protected=(), containers=("c",), min_age=24.0) -> Config:
    return Config(
        protected=tuple(protected),
        nominate=tuple(nominate),
        containers=tuple(ContainerSpec(n) for n in containers),
        min_age_hours=min_age,
    )


# ── 1. content confirms; a data-bearing residue-named graph is spared ────────


def test_a_data_bearing_graph_is_spared_even_when_its_name_matches_residue(tmp_path):
    store = FakeStore(
        "c",
        {
            "test_hnsw": {"nodes": 177, "labels": ["Point", "GraphEvent"]},
            "test_plain": {"nodes": 5, "labels": []},
            "test_empty": {"nodes": 0, "labels": []},
        },
    )
    ledger = tmp_path / "seen.json"
    _write_ledger(ledger, [f"c:{g}" for g in store.graphs], OLD)
    cfg = _config(protected=("tortoise_hnsw",))

    report = build_report(config=cfg, state_file=ledger, now=NOW, containers=[store])
    rows = {r["graph"]: r for r in report["containers"][0]["graphs"]}

    assert rows["test_hnsw"]["bucket"] == BUCKET_KEPT_DATA
    assert "Point" in rows["test_hnsw"]["reason"]
    assert "GraphEvent" in rows["test_hnsw"]["reason"]
    assert rows["test_plain"]["bucket"] == BUCKET_KEPT_DATA
    assert rows["test_plain"]["node_count"] == 5
    assert rows["test_empty"]["bucket"] == BUCKET_REAPABLE

    outcome = apply_plan(report, stores=[store], backup_dir=tmp_path / "backups", now=NOW)
    assert outcome["exit_code"] == 0
    assert store.deleted == ["test_empty"]
    assert "test_hnsw" in store.graphs and "test_plain" in store.graphs


def test_an_unreadable_count_never_authorises_a_delete():
    bucket, reason = classify_graph(
        "test_flaky",
        protected=(),
        nominate=("test_*",),
        node_count=None,
        core_labels=[],
        age_hours=999.0,
        min_age_hours=24.0,
    )
    assert bucket == BUCKET_REFUSED_UNREADABLE
    assert "never assumed" in reason


def test_protected_wins_over_nomination_and_content():
    bucket, _ = classify_graph(
        "tortoise_hnsw",
        protected=("tortoise_hnsw",),
        nominate=("*",),
        node_count=0,
        core_labels=[],
        age_hours=999.0,
        min_age_hours=24.0,
    )
    assert bucket == BUCKET_PROTECTED


# ── 2. refuse to delete without a completed, verified snapshot ───────────────


class _FakeConn:
    """Redis-ish connection for the snapshot protocol + the delete lock."""

    def __init__(self, *, status: str = "ok", lastsave_after: int = 101) -> None:
        self.status = status
        self.lastsave_after = lastsave_after
        self.bgsave_seen = False
        self.commands: list[tuple] = []

    def execute_command(self, *args):
        self.commands.append(args)
        cmd = args[0]
        if cmd == "LASTSAVE":
            return self.lastsave_after if self.bgsave_seen else 100
        if cmd == "BGSAVE":
            self.bgsave_seen = True
            return "Background saving started"
        if cmd == "INFO":
            return (
                f"# Persistence\nrdb_bgsave_in_progress:0\nrdb_last_bgsave_status:{self.status}\n"
            )
        if cmd == "CONFIG":
            return {"dir": "/var/lib/falkordb/data", "dbfilename": "dump.rdb"}
        if cmd == "SET":
            return True
        if cmd == "EVAL":
            return 1
        return None


class _FakeGraphHandle:
    def __init__(self, db, name: str) -> None:
        self._db, self._name = db, name

    def query(self, cypher: str, *a, **k):
        if cypher == "MATCH (n) DETACH DELETE n":
            self._db.calls.append(("detach", self._name))
            return types.SimpleNamespace(result_set=[])
        m = re.fullmatch(r"MATCH \(n:(\w+)\) RETURN count\(n\)", cypher)
        if m:
            label = m.group(1)
            entry = self._db.graphs.get(self._name, {"labels": []})
            n = 1 if label in entry.get("labels", []) else 0
            return types.SimpleNamespace(result_set=[[n]])
        assert cypher == "MATCH (n) RETURN count(n)", cypher
        n = int(self._db.graphs.get(self._name, {}).get("nodes", 0))
        return types.SimpleNamespace(result_set=[[n]])

    def delete(self) -> None:
        self._db.calls.append(("delete", self._name))
        self._db.graphs.pop(self._name, None)


class _FakeDb:
    def __init__(self, graphs: dict[str, dict], *, status: str = "ok") -> None:
        self.graphs = graphs
        self.calls: list[tuple] = []
        self.connection = _FakeConn(status=status)

    def list_graphs(self) -> list[str]:
        return list(self.graphs)

    def select_graph(self, name: str):
        self.calls.append(("select", name))
        return _FakeGraphHandle(self, name)


def _fake_docker(*, write_rdb: bool = True, rc: int = 0, stderr: str = ""):
    def run(*args, timeout=30.0):
        if args and args[0] == "cp" and write_rdb and rc == 0:
            dest = Path(args[-1])
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"REDIS0011" + b"\x00" * 64)
        return types.SimpleNamespace(returncode=rc, stdout="", stderr=stderr)

    return run


def test_refuses_to_delete_without_a_completed_snapshot(tmp_path):
    graphs = {"test_old": {"nodes": 0, "labels": []}}
    ledger = tmp_path / "seen.json"
    _write_ledger(ledger, ["falkordb:test_old"], OLD)
    cfg = _config(containers=("falkordb",))

    # (a) BGSAVE completes but reports rdb_last_bgsave_status:err.
    bad_db = _FakeDb(dict(graphs), status="err")
    store_err = DockerFalkorContainer(
        "falkordb", host="127.0.0.1", port=6379, db=bad_db, docker=_fake_docker()
    )
    report = build_report(config=cfg, state_file=ledger, now=NOW, containers=[store_err])
    assert report["containers"][0]["graphs"][0]["bucket"] == BUCKET_REAPABLE
    outcome = apply_plan(report, stores=[store_err], backup_dir=tmp_path / "backups", now=NOW)
    assert outcome["exit_code"] == 2
    entry = outcome["containers"][0]
    assert entry["refused"] is True
    assert entry["not_attempted"] == ["test_old"]
    assert entry["snapshot"]["ok"] is False
    assert "did not report ok" in entry["snapshot"]["detail"]
    assert not [c for c in bad_db.calls if c[0] in ("detach", "delete")]
    assert "test_old" in bad_db.graphs

    # (b) BGSAVE ok, but the RDB copy is absent (docker cp fails) — still no delete.
    ok_db = _FakeDb(dict(graphs))
    store_copy = DockerFalkorContainer(
        "falkordb",
        host="127.0.0.1",
        port=6379,
        db=ok_db,
        docker=_fake_docker(write_rdb=False, rc=1, stderr="No such file"),
    )
    report_b = build_report(config=cfg, state_file=ledger, now=NOW, containers=[store_copy])
    outcome_b = apply_plan(report_b, stores=[store_copy], backup_dir=tmp_path / "backups", now=NOW)
    assert outcome_b["exit_code"] == 2
    assert outcome_b["containers"][0]["refused"] is True
    assert "docker cp failed" in outcome_b["containers"][0]["snapshot"]["detail"]
    assert not [c for c in ok_db.calls if c[0] in ("detach", "delete")]
    assert "test_old" in ok_db.graphs

    # (c) the happy path: a verified RDB is copied and then the graph is deleted.
    good_db = _FakeDb(dict(graphs))
    store_ok = DockerFalkorContainer(
        "falkordb", host="127.0.0.1", port=6379, db=good_db, docker=_fake_docker()
    )
    report_c = build_report(config=cfg, state_file=ledger, now=NOW, containers=[store_ok])
    outcome_c = apply_plan(report_c, stores=[store_ok], backup_dir=tmp_path / "backups", now=NOW)
    assert outcome_c["exit_code"] == 0
    snap = outcome_c["containers"][0]["snapshot"]
    assert snap["ok"] is True and Path(snap["path"]).is_file()
    assert Path(snap["path"]).read_bytes().startswith(b"REDIS")
    assert outcome_c["containers"][0]["deleted"] == ["test_old"]
    assert "test_old" not in good_db.graphs


# ── 3. dry run over the three containers never nominates the protected set ───


def test_dry_run_over_the_three_containers_reports_zero_protected_reapable(tmp_path):
    config = load_config(ROOT / "config" / "local-graph-reaper.yml")
    # The config ship-list MUST carry the mandatory floor (the tool unions it too,
    # but the config is the operator-facing declaration).
    for name in MANDATORY_PROTECTED:
        assert name in config.protected

    stores = [
        FakeStore(
            "falkordb-16379",
            {
                "tortoise": {"nodes": 120, "labels": ["Point"]},
                "tortoise_hnsw": {"nodes": 177, "labels": ["Point", "GraphEvent"]},
                "team_default__default__mini_1": {"nodes": 0},
                "team_default__default__mini_2": {"nodes": 0},
                "test_stale": {"nodes": 0},
                "legacy_live_old": {"nodes": 0},
            },
        ),
        FakeStore(
            "falkordb",
            {
                "registry_tortoise": {"nodes": 0},
                "registry_control_plane": {"nodes": 0},
                "tortoise_test_matrix": {"nodes": 0},
                "org_abcdef": {"nodes": 0},
                "test_abc": {"nodes": 0},
                "registry_test_123_control_plane": {"nodes": 0},
            },
        ),
        FakeStore(
            "falkordb-eval",
            {
                "endometriosis_melasma": {"nodes": 0},
                "team_default__default__mini_q": {"nodes": 0},
                "test_lme_q": {"nodes": 0},
                "scan3689_x": {"nodes": 0},
                "probe_wave1_probe": {"nodes": 0},
            },
        ),
    ]
    ledger = tmp_path / "seen.json"
    keys = [f"{s.name}:{g}" for s in stores for g in s.graphs]
    _write_ledger(ledger, keys, OLD)

    report = build_report(config=config, state_file=ledger, now=NOW, containers=stores)
    assert [c["status"] for c in report["containers"]] == ["ok", "ok", "ok"]
    rows = {r["graph"]: r for c in report["containers"] for r in c["graphs"]}

    protected_names = [
        "tortoise",
        "tortoise_hnsw",
        "tortoise_test_matrix",
        "registry_tortoise",
        "registry_control_plane",
        "endometriosis_melasma",
        "team_default__default__mini_1",
        "team_default__default__mini_2",
        "team_default__default__mini_q",
    ]
    for name in protected_names:
        assert rows[name]["bucket"] == BUCKET_PROTECTED, (name, rows[name])
    assert rows["org_abcdef"]["bucket"] == BUCKET_KEPT_NOT_NOMINATED
    assert report["counts"].get(BUCKET_PROTECTED) == len(protected_names)

    reapable = {n for n, r in rows.items() if r["bucket"] == BUCKET_REAPABLE}
    assert reapable.isdisjoint(protected_names)
    assert reapable == {
        "test_stale",
        "legacy_live_old",
        "test_abc",
        "registry_test_123_control_plane",
        "test_lme_q",
        "scan3689_x",
        "probe_wave1_probe",
    }

    # Dry run: no snapshot, no delete.
    for store in stores:
        assert store.snapshot_calls == [] and store.deleted == []

    # Even --apply never touches a protected graph.
    held = {s.name: set(s.graphs) for s in stores}
    outcome = apply_plan(report, stores=stores, backup_dir=tmp_path / "backups", now=NOW)
    assert outcome["exit_code"] == 0
    for store in stores:
        assert set(store.deleted).isdisjoint(protected_names)
        for name in set(protected_names) & held[store.name]:
            assert name in store.graphs, (store.name, name)


# ── 4. age gate ──────────────────────────────────────────────────────────────


def test_deleted_name_recreated_does_not_inherit_its_old_age(tmp_path):
    store = FakeStore("c", {"test_old": {"nodes": 0}})
    ledger = tmp_path / "seen.json"
    _write_ledger(ledger, ["c:test_old"], OLD)
    cfg = _config(min_age=24.0)
    report = build_report(config=cfg, state_file=ledger, now=NOW, containers=[store])
    assert report["containers"][0]["graphs"][0]["bucket"] == BUCKET_REAPABLE
    outcome = apply_plan(
        report, stores=[store], backup_dir=tmp_path / "b", now=NOW, state_file=ledger
    )
    assert outcome["containers"][0]["deleted"] == ["test_old"]
    assert "c:test_old" not in json.loads(ledger.read_text())["seen"]

    recreated = FakeStore("c", {"test_old": {"nodes": 0}})
    after = build_report(config=cfg, state_file=ledger, now=NOW + 60, containers=[recreated])
    assert after["containers"][0]["graphs"][0]["bucket"] == BUCKET_KEPT_TOO_YOUNG


def test_age_gate_never_reaps_a_graph_younger_than_the_floor(tmp_path):
    store = FakeStore("c", {"test_new": {"nodes": 0}})
    ledger = tmp_path / "seen.json"
    cfg = _config(min_age=24.0)

    first = build_report(config=cfg, state_file=ledger, now=NOW, containers=[store])
    row = first["containers"][0]["graphs"][0]
    assert row["bucket"] == BUCKET_KEPT_TOO_YOUNG
    assert json.loads(ledger.read_text())["seen"]["c:test_new"] == NOW
    assert store.deleted == []

    one_hour = build_report(config=cfg, state_file=ledger, now=NOW + 3600, containers=[store])
    assert one_hour["containers"][0]["graphs"][0]["bucket"] == BUCKET_KEPT_TOO_YOUNG

    later = build_report(config=cfg, state_file=ledger, now=NOW + 25 * 3600, containers=[store])
    assert later["containers"][0]["graphs"][0]["bucket"] == BUCKET_REAPABLE


def test_negative_or_non_finite_min_age_is_refused(tmp_path):
    import pytest

    store = FakeStore("c", {"test_x": {"nodes": 0}})
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(Refusal):
            build_report(
                config=_config(),
                state_file=tmp_path / "seen.json",
                now=NOW,
                containers=[store],
                min_age_hours=bad,
            )


def test_refused_unreadable_graph_exits_2(tmp_path, monkeypatch):
    from tools import reap_local_test_graphs as reaper

    cfg = tmp_path / "reaper.yml"
    cfg.write_text("nominate: ['test_*']\ncontainers: [c]\n", encoding="utf-8")
    store = FakeStore("c", {"test_x": {"nodes": 0, "content_error": True}})
    monkeypatch.setattr(reaper, "resolve_containers", lambda _cfg, docker=None: [store])
    rc = reaper.main(
        ["--config", str(cfg), "--state-file", str(tmp_path / "seen.json")]
    )
    assert rc == 2


def test_a_corrupt_age_ledger_refuses_the_run(tmp_path):
    import pytest

    ledger = tmp_path / "seen.json"
    ledger.write_text("{not json", encoding="utf-8")
    store = FakeStore("c", {"test_old": {"nodes": 0}})
    with pytest.raises(Refusal):
        build_report(config=_config(), state_file=ledger, now=NOW, containers=[store])


# ── 5. deletes route through safe_graph_delete (#2961) ───────────────────────


def test_unprovable_content_never_authorises_a_delete():
    import pytest

    class _EmptyCountGraph:
        def query(self, cypher, *a, **k):
            return types.SimpleNamespace(result_set=[])

    class _PresenceDb:
        def __init__(self, names):
            self.names = names
            self.connection = _FakeConn()

        def list_graphs(self):
            return list(self.names)

        def select_graph(self, name):
            return _EmptyCountGraph()

    # An empty result_set is unreadable, never 0 nodes.
    store = DockerFalkorContainer(
        "c", host="127.0.0.1", port=6379, db=_PresenceDb(["test_present"])
    )
    with pytest.raises(RuntimeError):
        store.read_content("test_present")

    # An absent graph is never read (a read would materialise a phantom, #2961).
    absent = DockerFalkorContainer("c", host="127.0.0.1", port=6379, db=_PresenceDb([]))
    with pytest.raises(GraphAbsent):
        absent.read_content("test_absent")

    # A malformed row is unreadable, not an absence.
    class _MalformedCountGraph(_EmptyCountGraph):
        def query(self, cypher, *a, **k):
            return types.SimpleNamespace(result_set=[[]])

    class _MalformedDb(_PresenceDb):
        def select_graph(self, name):
            return _MalformedCountGraph()

    malformed = DockerFalkorContainer(
        "c", host="127.0.0.1", port=6379, db=_MalformedDb(["test_bad"])
    )
    with pytest.raises(Exception) as excinfo:
        malformed.read_content("test_bad")
    assert not isinstance(excinfo.value, GraphAbsent)


def test_graph_that_vanishes_before_the_read_is_skipped_not_refused(tmp_path):
    class _VanishingDb(_FakeDb):
        def __init__(self):
            super().__init__({"test_gone": {"nodes": 0}})
            self._lists = 0

        def list_graphs(self):
            self._lists += 1
            return ["test_gone"] if self._lists == 1 else []

    store = DockerFalkorContainer(
        "c", host="127.0.0.1", port=6379, db=_VanishingDb()
    )
    ledger = tmp_path / "seen.json"
    _write_ledger(ledger, ["c:test_gone"], OLD)
    report = build_report(config=_config(), state_file=ledger, now=NOW, containers=[store])
    assert report["containers"][0]["graphs"] == []
    assert "c:test_gone" not in json.loads(ledger.read_text())["seen"]


def test_connect_falls_back_to_the_docker_lane_default_password(monkeypatch):
    from redis.exceptions import AuthenticationError

    import tortoise.cypher_guard as cg
    from tools import reap_local_test_graphs as reaper

    tried: list[str | None] = []

    class _Db:
        def list_graphs(self):
            return []

    def fake_guarded_client(_cls, *, host, port, password=None, **kwargs):
        tried.append(password)
        if password != "falkordb":
            raise AuthenticationError("WRONGPASS")
        return _Db()

    monkeypatch.setattr(cg, "guarded_client", fake_guarded_client)
    monkeypatch.delenv("FALKORDB_PASSWORD", raising=False)
    db = reaper._connect(ContainerSpec("falkordb"), "127.0.0.1", 6379)
    assert isinstance(db, _Db)
    assert tried == ["falkordb"]


def test_delete_routes_through_safe_graph_delete_no_blind_detach():
    db = _FakeDb({"test_present": {"nodes": 0}})
    store = DockerFalkorContainer("c", host="127.0.0.1", port=6379, db=db)

    # An absent graph transmits NO graph command (the #2961 AOF-poisoning shape).
    assert store.delete_graph("test_absent") is False
    assert not [c for c in db.calls if c[0] == "select"]

    # A present graph is detached then dropped.
    assert store.delete_graph("test_present") is True
    assert ("select", "test_present") in db.calls
    assert ("delete", "test_present") in db.calls
    assert "test_present" not in db.graphs


# ── 6. schedule installer ────────────────────────────────────────────────────


def test_installer_renders_the_apply_job_and_refuses_a_worktree_install(tmp_path):
    installer = ROOT / "tools" / "install-local-graph-reaper-schedule.sh"

    def fake_repo(base: Path) -> Path:
        (base / "tools").mkdir(parents=True)
        (base / ".venv" / "bin").mkdir(parents=True)
        py = base / ".venv" / "bin" / "python"
        py.write_text("#!/bin/sh\n")
        py.chmod(0o755)
        (base / "tools" / "reap_local_test_graphs.py").write_text("")
        script = base / "tools" / installer.name
        script.write_text(installer.read_text(encoding="utf-8"), encoding="utf-8")
        return script

    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_")}
    env["HOME"] = str(tmp_path / "home")
    env["TORTOISE_TEST_DOCKER_PASSWORD"] = "s3cret-pw"

    repo = tmp_path / "checkout"
    dry = subprocess.run(
        ["bash", str(fake_repo(repo))],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=env,
    )
    assert dry.returncode == 0, dry.stderr
    assert "com.tortoise.local-graph-reaper" in dry.stdout
    assert "--apply" in dry.stdout
    assert "tools/reap_local_test_graphs.py" in dry.stdout
    assert "s3cret-pw" not in dry.stdout
    assert "REDACTED" in dry.stdout
    assert not (tmp_path / "home" / "Library" / "LaunchAgents").exists()

    # A worktree install would name a directory the worktree reaper deletes.
    lane = tmp_path / ".worktrees" / "lane"
    refused = subprocess.run(
        ["bash", str(fake_repo(lane)), "--apply"],
        cwd=str(lane),
        capture_output=True,
        text=True,
        env=env,
    )
    assert refused.returncode == 2
    assert "refusing to install from a lane worktree" in refused.stderr
    assert not (tmp_path / "home" / "Library" / "LaunchAgents").exists()


# ── 7. CI selection ──────────────────────────────────────────────────────────


def test_tool_config_and_installer_diffs_select_their_safety_suite():
    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    for path in (
        "tools/reap_local_test_graphs.py",
        "config/local-graph-reaper.yml",
        "tools/install-local-graph-reaper-schedule.sh",
    ):
        selection = ci_selection.select([path], "pull_request", manifest)
        assert "core" in (selection.get("surfaces") or []), (path, selection)
        files = selection.get("test_files")
        assert files != "ALL" or selection.get("full") is True
        if files != "ALL":
            assert "test_reap_local_test_graphs.py" in files, (path, files)
