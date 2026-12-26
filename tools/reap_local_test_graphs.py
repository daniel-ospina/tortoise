#!/usr/bin/env python3
"""Reap STALE test/eval graphs from LOCAL FalkorDB containers (DRY-RUN by default).

WHY THIS EXISTS
---------------
Three local FalkorDB containers (`falkordb-16379`, `falkordb`, `falkordb-eval`)
accumulated 2,911 test/eval graphs with no reaper at all, and two hit
``OOM command not allowed when used memory > 'maxmemory'`` — a local test-failure
generator whose failures look like product bugs (tortoise#4103 / agent-infra#4543).

The safe keep-set is NOT derivable from names: ``tortoise_hnsw`` holds 177 nodes
of real event history (a ``PointRetracted`` GraphEvent) and matches no test
pattern. So this tool's gates are:

1. **Content confirms, names only nominate.** A graph is residue only when its
   name matches a residue family in ``config/local-graph-reaper.yml`` AND it
   holds **no** node at all (so no ``Point`` / ``Event`` / ``Subject`` /
   ``Object`` / ``GraphEvent``). An unreadable count is a refusal, never an
   assumption of emptiness.
2. **Protected set in config.** The names in ``config/local-graph-reaper.yml``
   are never reaped, and the tool unions them with the mandatory floor below,
   so an edited config cannot silently unprotect the known keep-set.
3. **Snapshot before any delete.** For each container that has at least one
   reapable graph, ``BGSAVE`` must complete with ``rdb_last_bgsave_status:ok``
   AND advance ``LASTSAVE``, and the RDB must be copied out of the container by
   ``docker cp`` and verified as an RDB (``REDIS`` magic). If any step fails,
   NOTHING is deleted from that container and the run exits 2.
4. **Age-gated by an observation ledger.** A graph is never reaped until this
   tool has continuously observed it for ``min_age_hours`` (default 24 h). A
   graph first seen on this run is recorded and kept — a live test run cannot be
   raced by a sweep that has never seen its graph before.
5. **DRY-RUN by default; ``--apply`` deletes.** Deletion goes ONLY through
   ``tortoise.graph_delete_guard.safe_graph_delete`` (presence-gated inside a
   cross-process lock): a blind ``DETACH`` + ``GRAPH.DELETE`` on a stale name
   poisons the shared AOF and crash-loops the container (#2961, PR #3354).

⚠️ The observation ledger IS written on a dry run (that is how ages accumulate);
the ledger write is the only write a dry run performs. It is atomic
(temp-file + replace) and a corrupt ledger REFUSES the run rather than silently
resetting every age.

USAGE
-----
    uv run python tools/reap_local_test_graphs.py                  # DRY RUN
    uv run python tools/reap_local_test_graphs.py --json           # machine-readable
    uv run python tools/reap_local_test_graphs.py --apply          # delete (after snapshot)
    uv run python tools/reap_local_test_graphs.py --container falkordb --apply
    uv run python tools/reap_local_test_graphs.py --min-age-hours 48

Exit codes: 0 = complete report (dry run, or applied with every delete ok);
1 = at least one delete failed; 2 = the report could not be produced (config /
ledger / docker / GRAPH.LIST unreadable) OR a snapshot could not be completed
(refusal — nothing deleted on that container).

SCHEDULED USE
-------------
``tools/install-local-graph-reaper-schedule.sh --apply`` installs a launchd job
(``com.tortoise.local-graph-reaper``) running this tool with ``--apply`` from the
primary checkout's own interpreter (TCC denies a launchd ``bash`` a script under
``~/Documents`` — the precedent is ``install-graph-write-repair-schedule.sh``).
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE every other import — a later
# 3.11+-only import would fail with an unattributed error first.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/reap_local_test_graphs.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "`uv run python tools/reap_local_test_graphs.py`",
        file=sys.stderr,
    )
    raise SystemExit(2)

import argparse
import contextlib
import fnmatch
import json
import math
import os
import subprocess
import time
import types
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "local-graph-reaper.yml"
DEFAULT_STATE = Path.home() / ".tortoise" / "local-graph-reaper" / "seen.json"
DEFAULT_BACKUP_DIR = Path.home() / ".tortoise" / "backups"

#: The labels that make a graph DATA. Any node at all also keeps the graph; this
#: tuple exists so the report can name what it found (the `tortoise_hnsw` shape).
CORE_LABELS = ("Point", "Event", "Subject", "Object", "GraphEvent")

#: The MICROSECOND-FREE floor. The config lists the protected set; the tool
#: unions it with this one so a config edit cannot silently unprotect the
#: known keep-set named by tortoise#4103.
MANDATORY_PROTECTED = (
    "tortoise",
    "tortoise_hnsw",
    "tortoise_test_matrix",
    "registry_tortoise",
    "registry_control_plane",
    "endometriosis_melasma",
    "team_default__default__mini_*",
)

BUCKET_REAPABLE = "reapable"
BUCKET_PROTECTED = "protected"
BUCKET_KEPT_DATA = "kept-data-bearing"
BUCKET_KEPT_TOO_YOUNG = "kept-too-young"
BUCKET_KEPT_NOT_NOMINATED = "kept-not-nominated"
BUCKET_REFUSED_UNREADABLE = "refused-unreadable"
BUCKETS = (
    BUCKET_REAPABLE,
    BUCKET_PROTECTED,
    BUCKET_KEPT_DATA,
    BUCKET_KEPT_TOO_YOUNG,
    BUCKET_KEPT_NOT_NOMINATED,
    BUCKET_REFUSED_UNREADABLE,
)

STATE_VERSION = 1


class Refusal(Exception):
    """The run cannot produce an honest report — exit 2, never a clean report."""


class GraphAbsent(Exception):
    """The graph disappeared between GRAPH.LIST and the in-lock presence check."""


# ── config ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ContainerSpec:
    name: str
    password: str | None = None


@dataclass(frozen=True)
class Config:
    protected: tuple[str, ...]
    nominate: tuple[str, ...]
    containers: tuple[ContainerSpec, ...]
    min_age_hours: float


def load_config(path: Path | None = None) -> Config:
    """Load and validate the reaper config; union in the mandatory protected floor."""
    path = Path(path) if path is not None else DEFAULT_CONFIG
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        raise Refusal(f"config {path} unreadable: {type(e).__name__}: {e}") from e
    if not isinstance(raw, dict):
        raise Refusal(f"config {path} is not a mapping")
    raw_protected = raw.get("protected") or []
    if not isinstance(raw_protected, list):
        raise Refusal("config `protected` must be a list of names/globs")
    protected = tuple(dict.fromkeys([*MANDATORY_PROTECTED, *(str(p) for p in raw_protected)]))
    raw_nominate = raw.get("nominate") or []
    if not isinstance(raw_nominate, list) or not raw_nominate:
        raise Refusal(
            "config `nominate` must be a non-empty list of residue name globs — "
            "without it nothing can be classified as residue"
        )
    nominate = tuple(str(p) for p in raw_nominate)
    containers: list[ContainerSpec] = []
    for entry in raw.get("containers") or []:
        if isinstance(entry, str) and entry:
            containers.append(ContainerSpec(entry))
        elif isinstance(entry, dict) and entry.get("name"):
            pw = entry.get("password")
            if pw is None and entry.get("password_env"):
                pw = os.environ.get(str(entry["password_env"]))
            containers.append(ContainerSpec(str(entry["name"]), pw))
        else:
            raise Refusal(f"bad `containers` entry: {entry!r}")
    if not containers:
        raise Refusal("config `containers` is empty — nothing to sweep")
    try:
        min_age = float(raw.get("min_age_hours", 24))
    except (TypeError, ValueError) as e:
        raise Refusal(f"config `min_age_hours` is not a number: {e}") from e
    if not math.isfinite(min_age) or min_age < 0:
        raise Refusal(f"config `min_age_hours` must be finite and >= 0 (got {min_age})")
    return Config(
        protected=protected, nominate=nominate, containers=tuple(containers), min_age_hours=min_age
    )


# ── classification (pure) ────────────────────────────────────────────────────


def _matches_any(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in patterns)


def classify_graph(
    name: str,
    *,
    protected: tuple[str, ...],
    nominate: tuple[str, ...],
    node_count: int | None,
    core_labels: list[str],
    age_hours: float | None,
    min_age_hours: float,
) -> tuple[str, str]:
    """``(bucket, reason)`` for ONE graph — the whole decision, pure and testable.

    Order fails CLOSED first: protected -> not nominated -> unreadable content
    -> data-bearing -> age. An unreadable node count never authorises a delete.
    """
    if _matches_any(name, protected):
        return (BUCKET_PROTECTED, "matches the protected set (config/local-graph-reaper.yml)")
    if not _matches_any(name, nominate):
        return (
            BUCKET_KEPT_NOT_NOMINATED,
            "name matches no residue family — classified, never assumed",
        )
    if node_count is None:
        return (BUCKET_REFUSED_UNREADABLE, "node-count read failed — emptiness is never assumed")
    if node_count != 0:
        labels = f" ({', '.join(core_labels)})" if core_labels else ""
        return (
            BUCKET_KEPT_DATA,
            f"holds {node_count} node(s){labels} — data-bearing, never residue",
        )
    age = 0.0 if age_hours is None else float(age_hours)
    if age < min_age_hours:
        return (
            BUCKET_KEPT_TOO_YOUNG,
            f"empty but observed for {age:.1f}h < the {min_age_hours:g}h age floor",
        )
    return (BUCKET_REAPABLE, "nominated, unprotected, empty and older than the age floor")


# ── the age ledger ────────────────────────────────────────────────────────────


def load_seen(path: Path) -> dict[str, float]:
    """Load ``{"container:graph": first_seen_epoch}``; corrupt state is a REFUSAL."""
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(doc, dict)
            or doc.get("version") != STATE_VERSION
            or not isinstance(doc.get("seen"), dict)
        ):
            raise ValueError("unexpected ledger shape")
        return {str(k): float(v) for k, v in doc["seen"].items()}
    except Exception as e:
        raise Refusal(
            f"age ledger {path} is unreadable ({type(e).__name__}: {e}) — "
            "refusing rather than resetting every graph's age"
        ) from e


def save_seen(path: Path, seen: dict[str, float]) -> None:
    """Atomically persist the observation ledger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps({"version": STATE_VERSION, "seen": seen}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(tmp, path)


# ── container access ──────────────────────────────────────────────────────────


def _docker_runner(*args: str, timeout: float = 30.0):
    try:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=False, timeout=timeout
        )
    except Exception as e:
        return types.SimpleNamespace(returncode=1, stdout="", stderr=str(e))


class ContainerUnavailable(Exception):
    """Container not swept, with the status the report carries."""

    def __init__(self, name: str, status: str, detail: str) -> None:
        super().__init__(detail)
        self.name = name
        self.status = status
        self.detail = detail


@dataclass
class SnapshotResult:
    ok: bool
    detail: str
    path: str | None = None


def _parse_port(text: str) -> int | None:
    for token in text.replace("\n", " ").split():
        if ":" in token:
            try:
                port = int(token.rsplit(":", 1)[1])
            except ValueError:
                continue
            if 0 < port < 65536:
                return port
    return None


def _persistence_info(conn) -> dict:
    info = getattr(conn, "info", None)
    if callable(info):
        d = info("persistence")
        if isinstance(d, dict):
            return d
    raw = conn.execute_command("INFO", "persistence")
    if isinstance(raw, dict):
        return raw
    out: dict = {}
    for line in str(raw).splitlines():
        if ":" in line and not line.startswith("#"):
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def _config_get(conn, key: str) -> str | None:
    try:
        getter = getattr(conn, "config_get", None)
        raw = getter(key) if callable(getter) else conn.execute_command("CONFIG", "GET", key)
    except Exception:
        return None
    if isinstance(raw, dict):
        val = raw.get(key, raw.get(key.encode()))
        if isinstance(val, (list, tuple)) and val:
            val = val[-1]
        return None if val is None else str(val)
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        return str(raw[1])
    return None if raw is None else str(raw)


class DockerFalkorContainer:
    """One local FalkorDB container: client over its published port + docker RDB copy.

    The ``db`` handle is what ``safe_graph_delete`` gates deletes on, and its
    ``connection`` carries BGSAVE / INFO persistence / CONFIG GET.
    """

    def __init__(self, name: str, *, host: str, port: int, db, docker=None) -> None:
        self.name = name
        self.host = host
        self.port = port
        self._db = db
        self._docker = docker or _docker_runner

    # ── reads ──
    def list_graphs(self) -> list[str]:
        return [str(g) for g in (self._db.list_graphs() or [])]

    def read_content(self, graph: str) -> tuple[int, list[str]]:
        """Node count + core labels, read only after proving the graph is present.

        A Cypher read on an absent graph auto-creates an empty, record-less phantom
        (#2961); deleting that phantom would poison the shared AOF. Presence is
        checked inside the same cross-process lock ``safe_graph_delete`` takes.
        """
        from tortoise.graph_delete_guard import _raw_connection, graph_delete_lock, graph_exists

        with graph_delete_lock(self._db) as acquired:
            if not acquired and _raw_connection(self._db) is not None:
                raise RuntimeError(
                    "graph-delete lock unavailable — refusing to read a graph without "
                    "guaranteeing it is present"
                )
            if not graph_exists(self._db, graph):
                raise GraphAbsent(f"graph {graph!r} is absent — skipped without reading")
            g = self._db.select_graph(graph)
            rows = g.query("MATCH (n) RETURN count(n)").result_set
            if not rows:
                raise RuntimeError("empty result_set for node count — refusing to assume empty")
            total = int(rows[0][0])
            if total == 0:
                return 0, []
            present: list[str] = []
            for label in CORE_LABELS:
                try:
                    r = g.query(f"MATCH (n:{label}) RETURN count(n)").result_set
                    if r and int(r[0][0]) > 0:
                        present.append(label)
                except Exception:
                    # A failed label count cannot authorise a delete: total > 0 keeps it.
                    continue
            return total, present

    def graph_exists(self, graph: str) -> bool:
        return graph in set(self.list_graphs())

    # ── delete (the ONLY mutating path) ──
    def delete_graph(self, graph: str) -> bool:
        from tortoise.graph_delete_guard import safe_graph_delete

        return safe_graph_delete(self._db, graph)

    # ── snapshot ──
    def snapshot(
        self,
        backup_dir: Path,
        *,
        now: float | None = None,
        timeout_s: float = 60.0,
        poll_s: float = 1.0,
    ) -> SnapshotResult:
        """BGSAVE -> prove ok + new LASTSAVE -> docker cp -> verify RDB magic.

        Any failure returns ``ok=False``; callers must delete nothing.
        """
        conn = getattr(self._db, "connection", None)
        if conn is None or not hasattr(conn, "execute_command"):
            return SnapshotResult(
                False, "no raw connection for BGSAVE/INFO — cannot prove a snapshot"
            )
        try:
            before = int(conn.execute_command("LASTSAVE"))
        except Exception as e:
            return SnapshotResult(False, f"LASTSAVE pre-read failed: {type(e).__name__}: {e}")
        try:
            conn.execute_command("BGSAVE")
        except Exception as e:
            if "in progress" not in str(e).lower():
                return SnapshotResult(False, f"BGSAVE failed: {type(e).__name__}: {e}")
        deadline = time.monotonic() + timeout_s
        detail = ""
        while True:
            try:
                pers = _persistence_info(conn)
            except Exception as e:
                return SnapshotResult(False, f"INFO persistence failed: {type(e).__name__}: {e}")
            in_progress = str(pers.get("rdb_bgsave_in_progress", "")).strip()
            status = str(pers.get("rdb_last_bgsave_status", "")).strip().lower()
            if in_progress == "0":
                if status != "ok":
                    return SnapshotResult(
                        False, f"BGSAVE did not report ok (rdb_last_bgsave_status={status!r})"
                    )
                try:
                    lastsave = int(conn.execute_command("LASTSAVE"))
                except Exception as e:
                    return SnapshotResult(
                        False, f"LASTSAVE post-read failed: {type(e).__name__}: {e}"
                    )
                if lastsave > before:
                    detail = f"BGSAVE ok (LASTSAVE {before} -> {lastsave})"
                    break
            if time.monotonic() >= deadline:
                return SnapshotResult(False, f"BGSAVE did not complete within {timeout_s:.0f}s")
            time.sleep(poll_s)

        dir_ = _config_get(conn, "dir")
        fname = _config_get(conn, "dbfilename")
        if not dir_ or not fname:
            return SnapshotResult(
                False, "CONFIG GET dir/dbfilename unreadable — cannot locate the RDB"
            )
        src = f"{dir_.rstrip('/')}/{fname}"
        backup_dir = Path(backup_dir)
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return SnapshotResult(
                False, f"backup dir {backup_dir} unusable: {type(e).__name__}: {e}"
            )
        ts = datetime.fromtimestamp(time.time() if now is None else float(now), tz=UTC).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        dest = backup_dir / f"{self.name}-pre-reap-{ts}.rdb"
        r = self._docker("cp", f"{self.name}:{src}", str(dest), timeout=120.0)
        if r.returncode != 0:
            err = (getattr(r, "stderr", "") or getattr(r, "stdout", "") or "").strip()
            return SnapshotResult(False, f"docker cp failed (rc={r.returncode}): {err[:240]}")
        if not dest.is_file() or dest.stat().st_size == 0:
            return SnapshotResult(False, f"snapshot copy missing or empty: {dest}")
        try:
            with open(dest, "rb") as fh:
                magic = fh.read(5)
        except OSError as e:
            return SnapshotResult(False, f"snapshot copy unreadable: {e}")
        if magic != b"REDIS":
            with contextlib.suppress(OSError):
                dest.unlink()
            return SnapshotResult(False, f"snapshot copy is not an RDB (magic {magic!r}): {dest}")
        return SnapshotResult(
            True, f"{detail}; copied {dest.name} ({dest.stat().st_size} bytes)", str(dest)
        )


def _connect(spec: ContainerSpec, host: str, port: int):
    """Open the FalkorDB client for a container; auth failure names the remedy."""
    from falkordb import FalkorDB
    from redis.exceptions import AuthenticationError

    from tortoise.cypher_guard import guarded_client
    from tortoise.projection import _bounded_server_socket_kwargs

    candidates: list[str | None] = []
    if spec.password is not None:
        candidates.append(spec.password)
    env_pw = os.environ.get("FALKORDB_PASSWORD")
    if env_pw is not None:
        candidates.append(env_pw)
    # The docker-lane default password (tests/_live_utils.docker_password).
    candidates.append("falkordb")
    candidates.append(None)
    last: Exception | None = None
    for pw in dict.fromkeys(candidates):
        try:
            db = guarded_client(
                FalkorDB,
                host=host,
                port=port,
                password=pw or None,
                **_bounded_server_socket_kwargs(),
            )
            db.list_graphs()
            return db
        except AuthenticationError as e:
            last = e
            continue
    raise Refusal(
        f"container {spec.name!r} at {host}:{port} refused authentication "
        f"({type(last).__name__}: {last}) — set `password` / `password_env` for "
        "it in config/local-graph-reaper.yml or export FALKORDB_PASSWORD"
    )


def resolve_containers(config: Config, *, docker=None) -> list:
    """Resolve each configured container to a store, or an ``Unavailable`` row."""
    docker = docker or _docker_runner
    out: list = []
    for spec in config.containers:
        try:
            out.append(_open_container(spec, docker=docker))
        except ContainerUnavailable as e:
            out.append(e)
        except Refusal as e:
            out.append(ContainerUnavailable(spec.name, "unreadable", str(e)))
        except Exception as e:
            out.append(
                ContainerUnavailable(spec.name, "unreadable", f"{type(e).__name__}: {e}")
            )
    return out


def _open_container(spec: ContainerSpec, *, docker) -> DockerFalkorContainer:
    r = docker("inspect", "--format", "{{.State.Running}}", spec.name)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        if "no such container" in err.lower() or "no such object" in err.lower():
            raise ContainerUnavailable(spec.name, "absent", err[:240])
        raise Refusal(f"docker inspect {spec.name} failed (rc={r.returncode}): {err[:240]}")
    if (r.stdout or "").strip().lower() != "true":
        raise ContainerUnavailable(
            spec.name, "not-running", "docker reports the container is not running"
        )
    p = docker("port", spec.name, "6379/tcp")
    port = _parse_port(p.stdout or "") if p.returncode == 0 else None
    if port is None:
        err = (p.stderr or p.stdout or "").strip()
        raise Refusal(
            f"container {spec.name!r} has no readable published 6379/tcp port "
            f"(rc={p.returncode}): {err[:200]}"
        )
    db = _connect(spec, "127.0.0.1", port)
    return DockerFalkorContainer(spec.name, host="127.0.0.1", port=port, db=db, docker=docker)


# ── report ────────────────────────────────────────────────────────────────────


def build_report(
    *,
    config: Config,
    state_file: Path,
    now: float | None = None,
    containers: list | None = None,
    docker=None,
    min_age_hours: float | None = None,
    save_state: bool = True,
) -> dict:
    """Classify every graph on every configured container. NEVER deletes."""
    now = time.time() if now is None else float(now)
    min_age = config.min_age_hours if min_age_hours is None else float(min_age_hours)
    if not math.isfinite(min_age) or min_age < 0:
        raise Refusal(f"min_age_hours must be finite and >= 0 (got {min_age})")
    seen = load_seen(Path(state_file))
    stores = containers if containers is not None else resolve_containers(config, docker=docker)
    new_seen = dict(seen)
    container_rows: list[dict] = []
    counts: dict[str, int] = {}

    for store in stores:
        if isinstance(store, ContainerUnavailable):
            container_rows.append(
                {
                    "container": store.name,
                    "status": store.status,
                    "detail": store.detail,
                    "graphs": [],
                    "counts": {},
                }
            )
            continue
        cname = store.name
        try:
            names = sorted(store.list_graphs())
        except Exception as e:
            container_rows.append(
                {
                    "container": cname,
                    "status": "unreadable",
                    "detail": f"GRAPH.LIST failed: {type(e).__name__}: {e}",
                    "graphs": [],
                    "counts": {},
                }
            )
            continue
        # Rebuild this container's ledger entries from the current observation;
        # an unreadable container keeps its old entries so its ages do not reset.
        for key in [k for k in new_seen if k.startswith(cname + ":")]:
            new_seen.pop(key, None)
        rows: list[dict] = []
        for name in names:
            key = f"{cname}:{name}"
            first_seen = seen.get(key, now)
            new_seen[key] = first_seen
            age_hours = max(0.0, (now - first_seen) / 3600.0)
            node_count: int | None = None
            core_labels: list[str] = []
            if _matches_any(name, config.protected) or not _matches_any(
                name, config.nominate
            ):
                # Name settles protected / not-nominated: never issue a content read
                # (a read on an absent graph materialises a phantom, #2961).
                bucket, reason = classify_graph(
                    name,
                    protected=config.protected,
                    nominate=config.nominate,
                    node_count=0,
                    core_labels=[],
                    age_hours=age_hours,
                    min_age_hours=min_age,
                )
            else:
                try:
                    node_count, core_labels = store.read_content(name)
                except GraphAbsent:
                    # The graph vanished between list and read (concurrent teardown):
                    # absent, not unreadable. Forget its age and skip the row.
                    new_seen.pop(key, None)
                    continue
                except Exception:
                    node_count, core_labels = None, []
                bucket, reason = classify_graph(
                    name,
                    protected=config.protected,
                    nominate=config.nominate,
                    node_count=node_count,
                    core_labels=core_labels,
                    age_hours=age_hours,
                    min_age_hours=min_age,
                )
            rows.append(
                {
                    "graph": name,
                    "bucket": bucket,
                    "reason": reason,
                    "node_count": node_count,
                    "core_labels": list(core_labels),
                    "age_hours": round(age_hours, 3),
                    "first_seen": first_seen,
                }
            )
        ccounts: dict[str, int] = {}
        for row in rows:
            ccounts[row["bucket"]] = ccounts.get(row["bucket"], 0) + 1
        for bucket, n in ccounts.items():
            counts[bucket] = counts.get(bucket, 0) + n
        container_rows.append(
            {"container": cname, "status": "ok", "detail": "", "graphs": rows, "counts": ccounts}
        )

    if save_state:
        # Persist BEFORE any delete: a ledger that cannot be written would reset
        # every age on the next run and silently disable the age floor.
        try:
            save_seen(Path(state_file), new_seen)
        except Exception as e:
            raise Refusal(
                f"could not persist the age ledger {state_file}: {type(e).__name__}: {e}"
            ) from e

    return {
        "containers": container_rows,
        "counts": counts,
        "total": sum(len(r["graphs"]) for r in container_rows),
        "min_age_hours": min_age,
        "generated_at": now,
    }


def apply_plan(
    report: dict,
    *,
    stores: list,
    backup_dir: Path,
    snapshot_timeout: float = 60.0,
    now: float | None = None,
    state_file: Path | None = None,
) -> dict:
    """Snapshot each container with a reapable graph, then delete those graphs.

    A container whose snapshot is not COMPLETED deletes nothing. Returns the
    per-container outcome plus the exit code the caller should use.
    """
    by_name = {s.name: s for s in stores if not isinstance(s, ContainerUnavailable)}
    outcomes: list[dict] = []
    exit_code = 0
    for crow in report["containers"]:
        if crow["status"] != "ok":
            continue
        reapable = [r["graph"] for r in crow["graphs"] if r["bucket"] == BUCKET_REAPABLE]
        if not reapable:
            continue
        store = by_name[crow["container"]]
        snap = store.snapshot(backup_dir, now=now, timeout_s=snapshot_timeout)
        entry: dict = {
            "container": crow["container"],
            "snapshot": {"ok": snap.ok, "detail": snap.detail, "path": snap.path},
            "deleted": [],
            "failed": [],
            "not_attempted": [],
            "refused": False,
        }
        if not snap.ok:
            entry["refused"] = True
            entry["not_attempted"] = list(reapable)
            entry["error"] = f"REFUSED to prune: {snap.detail}"
            outcomes.append(entry)
            exit_code = 2
            continue
        for graph in reapable:
            try:
                deleted = store.delete_graph(graph)
            except Exception as e:
                entry["failed"].append({"graph": graph, "error": f"{type(e).__name__}: {e}"})
                continue
            if deleted:
                entry["deleted"].append(graph)
            elif store.graph_exists(graph):
                entry["failed"].append(
                    {
                        "graph": graph,
                        "error": "delete refused (lock unavailable or failed) — "
                        "graph is still present",
                    }
                )
            else:
                entry["deleted"].append(graph)  # already absent
        if entry["failed"]:
            exit_code = max(exit_code, 1)
        outcomes.append(entry)
    if state_file is not None:
        # Forget deleted names so a graph later recreated under the same name starts
        # a fresh observation window instead of inheriting its predecessor's age.
        seen = load_seen(Path(state_file))
        removed = False
        for entry in outcomes:
            for graph in entry["deleted"]:
                if seen.pop(f"{entry['container']}:{graph}", None) is not None:
                    removed = True
        if removed:
            save_seen(Path(state_file), seen)
    return {"applied": True, "containers": outcomes, "exit_code": exit_code}


# ── output ────────────────────────────────────────────────────────────────────


def _print_human(output: dict) -> None:
    report = output["report"]
    print(f"min_age_hours: {report['min_age_hours']:g}")
    for crow in report["containers"]:
        if crow["status"] != "ok":
            print(f"container {crow['container']}: {crow['status']} — {crow['detail']}")
            continue
        counted = ", ".join(f"{b}={n}" for b, n in sorted(crow["counts"].items()))
        print(f"container {crow['container']}: ok ({len(crow['graphs'])} graphs: {counted})")
        for row in crow["graphs"]:
            if row["bucket"] in (BUCKET_REAPABLE, BUCKET_REFUSED_UNREADABLE):
                print(f"  [{row['bucket']}] {row['graph']} — {row['reason']}")
    applied = output.get("applied")
    if not applied:
        n = report["counts"].get(BUCKET_REAPABLE, 0)
        print(f"\nDRY RUN — nothing deleted. Re-run with --apply to delete {n} reapable graph(s).")
        return
    print()
    for entry in applied["containers"]:
        print(
            f"container {entry['container']}: snapshot "
            f"{'ok' if entry['snapshot']['ok'] else 'FAILED'} — "
            f"{entry['snapshot']['detail']}"
        )
        if entry["refused"]:
            print(
                f"  REFUSED: {entry.get('error', '')} "
                f"(not attempted: {len(entry['not_attempted'])})"
            )
            continue
        print(f"  {len(entry['deleted'])} deleted, {len(entry['failed'])} failed")
        for item in entry["failed"]:
            print(f"  FAILED {item['graph']} — {item['error']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Reap stale test/eval graphs from LOCAL FalkorDB containers "
        "(dry-run by default)."
    )
    ap.add_argument(
        "--apply", action="store_true", help="delete the reapable graphs (default: dry run)"
    )
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument(
        "--container",
        action="append",
        default=[],
        metavar="NAME",
        help="limit to this container (repeatable)",
    )
    ap.add_argument(
        "--min-age-hours", type=float, default=None, help="override config min_age_hours"
    )
    ap.add_argument("--state-file", default=str(DEFAULT_STATE))
    ap.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    ap.add_argument("--snapshot-timeout", type=float, default=60.0)
    args = ap.parse_args(argv)

    try:
        config = load_config(Path(args.config))
        if args.container:
            wanted = set(args.container)
            selected = tuple(c for c in config.containers if c.name in wanted)
            if not selected:
                raise Refusal(f"no configured container matches {sorted(wanted)}")
            config = replace(config, containers=selected)
        stores = resolve_containers(config)
        report = build_report(
            config=config,
            state_file=Path(args.state_file),
            containers=stores,
            min_age_hours=args.min_age_hours,
        )
    except Refusal as e:
        print(f"REFUSED — {e}", file=sys.stderr)
        return 2

    exit_code = 0
    for crow in report["containers"]:
        if crow["status"] == "unreadable" or any(
            row["bucket"] == BUCKET_REFUSED_UNREADABLE for row in crow["graphs"]
        ):
            exit_code = 2
    applied = None
    if args.apply:
        applied = apply_plan(
            report,
            stores=stores,
            backup_dir=Path(args.backup_dir),
            snapshot_timeout=args.snapshot_timeout,
            state_file=Path(args.state_file),
        )
        exit_code = max(exit_code, applied["exit_code"])

    output = {"report": report, "applied": applied}
    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        _print_human(output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
