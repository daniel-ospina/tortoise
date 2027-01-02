"""#318 — per-tenant pack activation state (``PackInstall`` install records).

Multi-tenant pack isolation: a shared pack catalog (``pack_registry``) plus
per-tenant activation records stored graph-natively in each tenant's graph
(``graph_name=org_{org_id}``, the LANDED isolation boundary). The tenant
graph itself is the isolation boundary, so cross-tenant access is
structurally impossible — a query with tenant B's identity reads tenant B's
graph (auth-only scoping; no tenant selector exists on any surface).

Design decisions (locked 2026-08-15, issue #318 — decision comment
5287515660, plan docs/plans/2026-08-15-318-pack-isolation-plan.md):

- D1  Fixed default starter set for ALL tenants; selection UI later.
- D2  Activation records, not file copies — the shared catalog is read-only
      for tenants (industry pattern: shared catalog + per-tenant install-state).
- D3  Enterprise governance (kind lifecycle, schema versioning) DEFERRED —
      ``tier: enterprise`` is a manifest validation error today, so
      governance hooks would be phantom work. Re-open when an enterprise
      tier exists (pricing/GTM decision).
- D4  Read-only introspection surface (REST ``GET /v1/packs`` + MCP
      ``packs_list``) — this module is the shared ensure-then-read core.
- D4a (#9583, recorded 2026-10-22) — D4's *"read-only"* is a statement of
      what the surface is FOR, and it is not a guarantee the mechanism keeps:
      this module is the shared ensure-then-READ core, so a
      ``get_tenant_packs`` read can MERGE a missing starter ``:PackInstall``
      (the #318 self-heal, one per starter namespace, suppressed when the graph
      carries a ``:PackSelection`` marker — #2728/#8648). Both surfaces
      advertised D4's word as a guarantee: the MCP ``packs_list`` description
      was corrected under #9575 and the REST ``GET /v1/packs`` OpenAPI
      description — served from that route's docstring — under #9583. D4 is
      kept VERBATIM above rather than reworded: it is a locked decision list,
      and an unmarked edit would read as history being tidied. D4's intent
      (these two endpoints exist to EXPOSE state, not to change it at a
      caller's request) stands; the ensure half is recorded here, where the
      next reader of D4 will see it.
- D5  Existing-tenant backfill handles ``org_{name}`` vs ``org_{id}``
      naming via the RECORDED graph_name (graph-scripts/backfill_pack_installs.py).
- D6  Existence masking — empty result when nothing to see; errors only for
      auth failures.

Semantics:

- **Idempotent additive MERGE** per namespace — re-running activation
  (provision retry, self-heal, backfill) is a no-op and never duplicates.
  MERGE is atomic per statement on server-side engines; the embedded
  FalkorDBLite engine serializes activation in-process per (graph,
  namespace) instead (#1307) — concurrent ensures converge to exactly ONE
  ``PackInstall`` per namespace either way.
- **Additive-only removal** — removing a pack from ``TORTOISE_STARTER_PACKS``
  does NOT uninstall existing installs (non-destructive; Backlex/decree
  reseed-no-op precedent). Explicit uninstall/deactivation belongs to the
  deferred governance slice.
- **Best-effort** — activation failure never blocks provisioning (Backlex
  precedent) and never raises into the provisioning path; the introspection
  surface self-heals on first read.
- **Env validation** — starter names are validated against the catalog at
  call time (not cached at import); unknown names are skipped with a logged
  warning, never fail provisioning. Unset/empty ``TORTOISE_STARTER_PACKS``
  → built-in default set.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock

from tortoise._gate_memo import GateMemo
from tortoise.domain_loader import (
    _BUCKET_ATTRS as _BUCKET_KIND_ATTRS,  # the declared twin of _KIND_PROP_PACK_ATTR
)
from tortoise.sdk import TortoiseSDK, UnapprovedKindNamespace

log = logging.getLogger(__name__)

PACK_INSTALL_LABEL = "PackInstall"

#: The per-graph selection marker (#2728) — exactly one per graph:
#: ``(:PackSelection {revision, configured_at, updated_by, updated_at})``.
#: Its PRESENCE is the semantic payload: it means "this graph's pack set was
#: DELIBERATELY configured", which is what makes an intentional empty set
#: expressible (the self-heal cannot be told apart from a user's "no packs"
#: otherwise) and what carries the optimistic-concurrency revision.
PACK_SELECTION_LABEL = "PackSelection"

#: ``:PackInstall`` status vocabulary (#2728). ``active`` = approved AND
#: enforced; ``disabled`` = approved but extraction-off — its namespace leaves
#: the resolved approval set, so nothing NEW is minted, while any kinds already
#: in the graph stay readable and writable through the data leg of
#: ``resolved_pack_set``; ``removed`` = deactivated, absent from the
#: introspection list (`get_tenant_packs`) and from the resolved set unless its
#: kinds are in the data.
PACK_STATUS_ACTIVE = "active"
PACK_STATUS_DISABLED = "disabled"
PACK_STATUS_REMOVED = "removed"
#: The statuses a caller may SET. ``removed`` is a derived tombstone the write
#: core applies to records the caller dropped, never a status it accepts —
#: "remove" is expressed by omission from the desired set.
_CONFIGURABLE_STATUSES = frozenset({PACK_STATUS_ACTIVE, PACK_STATUS_DISABLED})

# D1: fixed default starter set for ALL tenants. Namespaces are the pack
# catalog's canonical ids (note: the project-management pack dir declares
# namespace `pm`, not `project-management`). Unknown names (env typo or a
# renamed pack) are skipped with a logged warning — never a failure.
# #1933 (epic #1891): agent-ops joins the starter set (defaults become 5 —
# dev, marketing, product-strategy, pm, agent-ops); #17650 follow-up (owner
# ruling 2026-12-30/31): company-function finance and gtm packs join the
# starter set (defaults become 7); the CI smoke bound derives from
# len(DEFAULT_STARTER_PACKS) so it self-adjusts. Existing tenants converge
# additively via ensure_tenant_packs (idempotent MERGE — R8).
DEFAULT_STARTER_PACKS: tuple[str, ...] = (
    "dev",
    "marketing",
    "product-strategy",
    "pm",
    "agent-ops",
    "finance",
    "gtm",
)

# Test-only escape hatch (#318 coherence P1): disable the read-path
# self-heal so tests can exercise the PURE eager activation path
# (direct graph assertion post-provision, pre-GET).
_SELF_HEAL_DISABLE_ENV = "PACK_STATE_DISABLE_SELF_HEAL"


@dataclass(frozen=True)
class PackInstallRecord:
    """Activation record model (#318 task 1): one per (tenant, namespace).

    Persisted as a ``(:PackInstall {namespace, version, status, source,
    installed_at})`` node in the tenant graph. ``source`` is the provenance
    mark ('starter' for the default set; future slices: 'custom'/'manual').
    """

    namespace: str
    version: str
    status: str
    source: str
    installed_at: str | None = None

    def to_dict(self) -> dict:
        return {
            "namespace": self.namespace,
            "version": self.version,
            "status": self.status,
            "source": self.source,
            "installed_at": self.installed_at,
        }


class PackRevisionConflict(Exception):
    """Optimistic-concurrency refusal (#2728): the caller's
    ``expected_revision`` did not match the graph's current revision, so
    another writer got there first. ``current`` is the revision the graph
    actually holds — it is echoed to the caller so a retry does not need a
    second round trip. Never resolved silently: a last-write-wins PUT is how
    two admins erase each other's pack set.
    """

    def __init__(self, current: int):
        self.current = current
        super().__init__(f"pack set revision conflict (current={current})")


class UnknownPackNamespace(ValueError):
    """A namespace that is neither in the shared catalog nor already recorded
    for this graph. Fail-closed: an unknown namespace is never written by
    accident (a typo must not mint a phantom approval).
    """

    def __init__(self, namespace: str):
        self.namespace = namespace
        super().__init__(f"unknown pack namespace: {namespace!r}")


class InvalidPackStatus(ValueError):
    """A status outside the configurable vocabulary. ``removed`` is NOT
    settable — removal is expressed by omitting the namespace from the desired
    set, so a caller can never hand-write a tombstone.
    """

    def __init__(self, status: str):
        self.status = status
        super().__init__(
            f"invalid pack status: {status!r} (expected one of "
            f"{sorted(_CONFIGURABLE_STATUSES)})")


@dataclass(frozen=True)
class PackSelection:
    """The per-graph ``:PackSelection`` marker (#2728).

    ``revision`` increments on every EFFECTIVE mutation of the graph's
    configurable pack set **made through ``set_graph_packs``** (and starts at 1
    when the marker is first written); it is the optimistic-concurrency token
    and the cache-invalidation signal. Writes that bypass that path — see
    ``docs/EXPANSION_PACKS.md`` §"Per-graph pack selection (#2728)" — do not yet
    move it.
    ``configured_at`` is stamped once, on the first explicit configuration.
    """

    revision: int
    configured_at: str | None = None
    updated_by: str | None = None

    def to_dict(self) -> dict:
        return {
            "revision": self.revision,
            "configured_at": self.configured_at,
            "updated_by": self.updated_by,
        }


@dataclass(frozen=True)
class ResolvedPackSet:
    """The graph's resolved approval set + its revision (#2728/#2714).

    ``namespaces is None`` is the MEANINGFUL back-compat answer (#2714
    indicator 3), not an empty one: the graph was never configured and has no
    ``:PackInstall`` records, so its approval set IS the catalog union.
    ``configured`` reports whether a ``:PackSelection`` marker exists, which
    is what tells an intentional empty set (``namespaces == frozenset()``,
    ``configured is True``) apart from an unconfigured graph.
    """

    namespaces: frozenset[str] | None
    revision: int
    configured: bool

    def to_dict(self) -> dict:
        return {
            "namespaces": None if self.namespaces is None else sorted(self.namespaces),
            "revision": self.revision,
            "configured": self.configured,
        }


def _self_heal_disabled() -> bool:
    return os.environ.get(_SELF_HEAL_DISABLE_ENV) == "1"


def _resolve_catalog() -> dict[str, dict]:
    """Shared-catalog read (read-at-call-time contract, never cached).

    Returns {} (degrade gracefully) when the pack registry is unavailable —
    activation then skips every namespace with a warning and the
    introspection surface returns empty (D6 masking), never an error.
    """
    try:
        from tortoise.domain_loader import _get_registry
        reg = _get_registry()
    except Exception:
        reg = None
    if reg is None:
        return {}
    try:
        return reg.pack_summaries()
    except Exception:
        return {}


def _starter_namespaces(starter: list[str] | tuple[str, ...] | None = None) -> list[str]:
    """Resolve the starter set at call time; dedup, preserve order."""
    if starter is not None:
        names = list(starter)
    else:
        raw = os.environ.get("TORTOISE_STARTER_PACKS", "")
        if not raw.strip():
            names = list(DEFAULT_STARTER_PACKS)
        else:
            names = [token.strip() for token in raw.split(",") if token.strip()]
    out: list[str] = []
    for name in names:
        if name and name not in out:
            out.append(name)
    return out


def _target_graph(sdk: TortoiseSDK, graph_name: str | None):
    """The graph to read/write pack state in.

    ``graph_name=None`` → the SDK's namespace-scoped graph (the LANDED
    isolation boundary ``org_{org_id}`` for org SDKs). An explicit
    ``graph_name`` targets a specific graph — used by the D5 backfill to
    handle legacy ``org_{name}``-named tenant graphs (recorded graph_name).
    """
    proj = sdk._get_proj()
    if graph_name is None:
        return proj.g
    # Epic #1647 (PR #1684 CI-fix): on the DOCKER lane the redirect derives
    # per-path test_<stem>_<hash> names — an explicit legacy name
    # (org_org-k, the D5 backfill's recorded graph_name) does NOT exist
    # as a physical server graph. Routing it raw splits the lock AND the
    # target from the SDK's namespace graph (the #1307 race survives on
    # docker: provision locks derived-X, backfill locks raw-Y, both write
    # the same derived graph). Resolve through the projection's derivation:
    # the redirect's own rule (test-prefixed verbatim, else derived from
    # path+name) applied to the explicit name.
    # Epic #1647 (PR #1684 CI-fix): on the DOCKER TEST lane the redirect
    # derives per-path test_<stem>_<hash> names — an explicit legacy name
    # (org_org-k, the D5 backfill's recorded graph_name) does NOT exist as
    # a physical server graph. Routing it raw splits the lock AND the target
    # from the SDK's namespace graph (the #1307 race survives on docker:
    # provision locks derived-X, backfill locks raw-Y, both write the same
    # derived graph). Resolve through the projection's derivation — BUT ONLY
    # when the redirect actually fired (TEST_MODE=1 + explicit path): in
    # PROD (URI set, no TEST_MODE) the graph IS the real org_<name> and
    # deriving would corrupt the backfill into phantom test_ graphs.
    _test_session = os.environ.get("TORTOISE_TEST_MODE") == "1"
    _explicit = getattr(proj, "_explicit_path", None)
    if (not getattr(proj, "_is_embedded", True) and _test_session
            and _explicit is not None):
        _gn = graph_name
        if not _gn.startswith(("test_", "tortoise_test")):
            import hashlib as _h
            import os as _os
            import re as _re
            _sess = _os.environ.get("TORTOISE_TEST_SESSION", "")
            _path = str(_explicit)
            _stem = _re.sub(r"[^a-zA-Z0-9_]", "_",
                            _os.path.splitext(_os.path.basename(_path))[0])
            _gn = (f"test_{_stem}_"
                   + _h.sha1((_sess + _path + _gn).encode()).hexdigest()[:12])
        return proj.db.select_graph(_gn)
    return proj.db.select_graph(graph_name)


def _resolved_graph_name(sdk: TortoiseSDK, graph_name: str | None) -> str:
    """Resolve the PHYSICAL graph identity a call reads/writes.

    ``graph_name=None`` → the SDK's namespace-scoped graph; the projection
    exposes the LANDED name (``org_{org_id}`` for org SDKs — the #7886
    isolation boundary). An explicit ``graph_name`` (D5 backfill read
    target, ``org_{org_id}``) is already the physical name.

    Locking keys on this RESOLVED name (conf 75, PR #1312): a hosted
    provision (``graph_name=None``) and the backfill (explicit
    ``org_{org_id}``) write the SAME physical graph, so they must
    serialize on the SAME lock. Keying on the passed string instead would
    split one graph across two locks (race survives in the mixed path) and
    collapse every None caller onto one shared ``default`` lock
    (over-serializing distinct tenants).
    """
    proj = sdk._get_proj()
    if graph_name is None:
        return proj.graph_name
    # Epic #1647 (PR #1684 CI-fix): same derivation as _target_graph — an
    # explicit legacy name on the docker lane must resolve to the derived
    # physical graph so the lock matches the target (one lock per physical
    # graph, conf 75).
    _test_session = os.environ.get("TORTOISE_TEST_MODE") == "1"
    _explicit = getattr(proj, "_explicit_path", None)
    if (not getattr(proj, "_is_embedded", True) and _test_session
            and _explicit is not None):
        import hashlib as _h
        import os as _os
        import re as _re
        if not graph_name.startswith(("test_", "tortoise_test")):
            _sess = _os.environ.get("TORTOISE_TEST_SESSION", "")
            _path = str(_explicit)
            _stem = _re.sub(r"[^a-zA-Z0-9_]", "_",
                            _os.path.splitext(_os.path.basename(_path))[0])
            return (f"test_{_stem}_"
                    + _h.sha1((_sess + _path + graph_name).encode()).hexdigest()[:12])
    return graph_name


# #1307: the embedded FalkorDBLite engine does not guarantee server-side
# atomicity of MERGE under thread contention (observed: 8-thread races
# producing duplicate PackInstall nodes). Serialize activation per
# (graph, namespace) in-process — embedded mode is single-writer, so the
# lock is sufficient there; server-side (FalkorDB server/docker) engines
# keep their atomic MERGE. The lock key is the RESOLVED graph name (conf
# 75, PR #1312), so mixed paths (hosted provision ``graph_name=None`` vs
# the backfill's explicit ``org_{org_id}``) hitting the same physical
# graph share one lock, while distinct tenants never serialize against
# each other.
#
# Bounded in practice: one entry per (graph, namespace) — a fixed starter
# set (D1) × active tenants. # TODO (conf 60, PR #1312): evict idle
# entries if tenant churn grows (e.g. drop locks for graphs with no recent
# writers) — under sustained churn this dict would otherwise grow without
# bound.
_PACK_INSTALL_LOCKS: dict[str, Lock] = {}
_PACK_INSTALL_LOCKS_GUARD = Lock()


def _pack_install_lock(graph_name: str, ns: str) -> Lock:
    key = f"{graph_name}\x1f{ns}"
    with _PACK_INSTALL_LOCKS_GUARD:
        lock = _PACK_INSTALL_LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _PACK_INSTALL_LOCKS[key] = lock
        return lock


#: One lock per physical graph for a whole-set mutation (#2728). A
#: ``set_graph_packs`` call reads the current revision, compares it with
#: ``expected_revision`` and writes — a read-modify-write that the embedded
#: engine does not serialize on its own (the #1307 precedent, one level up:
#: there the unit was a namespace, here it is the whole set). Keyed on the
#: RESOLVED graph name, so a hosted call and a CLI/backfill call to the same
#: physical graph share one lock.
_PACK_SELECTION_LOCKS: dict[str, Lock] = {}
_PACK_SELECTION_LOCKS_GUARD = Lock()


def _pack_selection_lock(graph_name: str) -> Lock:
    with _PACK_SELECTION_LOCKS_GUARD:
        lock = _PACK_SELECTION_LOCKS.get(graph_name)
        if lock is None:
            lock = Lock()
            _PACK_SELECTION_LOCKS[graph_name] = lock
        return lock


def ensure_tenant_packs(sdk: TortoiseSDK, *, starter: list[str] | tuple[str, ...] | None = None,
                        graph_name: str | None = None) -> list[dict]:
    """Idempotent activation of the starter set into the tenant graph.

    One ``MERGE (:PackInstall {namespace})`` per starter namespace —
    atomic per statement on server-side engines; the embedded engine's
    activation is serialized in-process per (graph, namespace) (#1307), so
    concurrent ensures converge to exactly ONE node per namespace
    regardless of interleaving. Best-effort: a namespace that
    fails (or is unknown in the catalog) is skipped with a logged warning
    and never raises into the provisioning path. Returns the activation
    records written (or already present) this call.

    #8648 review P2: a ``:PackSelection`` marker means the graph's set was
    DELIBERATELY configured, and this path must not re-seed it. Suppressing
    the self-heal in ``get_tenant_packs`` alone left this second seeding path
    (provision retry, ``graph-scripts/backfill_pack_installs.py``, the
    Supabase control plane) re-activating every starter namespace with
    ``status='active'`` — silently resurrecting packs a user had removed or
    disabled, and WITHOUT moving the revision, so a client holding
    ``revision=1`` could not even detect the widening. Activation therefore
    skips (with a log line) and returns ``[]`` — a configured graph is never
    re-seeded by THIS path. (The rule this PR enforces is the seed-side one:
    every path that can re-seed a configured graph skips it. It is NOT yet
    true that every ``:PackInstall`` writer moves the marker — the
    tenant-manifest and import paths are named `Still open` in
    ``docs/EXPANSION_PACKS.md`` §"Per-graph pack selection (#2728)".)
    """
    catalog = _resolve_catalog()
    g = _target_graph(sdk, graph_name)
    lock_graph = _resolved_graph_name(sdk, graph_name)
    try:
        selection = _read_selection(g)
    except Exception as e:  # noqa: BLE001, RUF100
        # Best-effort means NEVER raise into the provisioning path — and when
        # the marker cannot be read we cannot prove the graph is unconfigured,
        # so activation is SKIPPED rather than risk re-seeding a deliberately
        # configured graph (narrowing, never widening).
        log.warning(
            "pack_state: pack-selection marker read failed for %s — starter "
            "activation skipped (a configured graph must never be re-seeded): "
            "%s", lock_graph, e)
        return []
    if selection is not None:
        log.info(
            "pack_state: graph %s is deliberately configured (revision %s) — "
            "starter activation skipped (a configured graph is never "
            "re-seeded by this path; only set_graph_packs moves the revision)",
            lock_graph, selection.revision)
        return []
    now = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    activated: list[dict] = []
    for ns in _starter_namespaces(starter):
        meta = catalog.get(ns)
        if meta is None:
            log.warning(
                "pack_state: starter pack %r unknown in shared catalog — skipped "
                "(check TORTOISE_STARTER_PACKS)", ns)
            continue
        try:
            with _pack_install_lock(lock_graph, ns):
                g.query(
                    f"MERGE (p:{PACK_INSTALL_LABEL} {{namespace: $ns}}) "
                    "SET p.version = $version, p.status = 'active', "
                "    p.source = 'starter', "
                "    p.installed_at = coalesce(p.installed_at, $now)",
                params={"ns": ns, "version": meta["version"], "now": now},
            )
            activated.append(PackInstallRecord(
                namespace=ns, version=meta["version"], status="active",
                source="starter", installed_at=now,
            ).to_dict())
        except Exception as e:  # noqa: BLE001, RUF100
            log.warning(
                "pack_state: activation of %r failed — skipped (best-effort, "
                "self-heals on next introspection): %s", ns, e)
    _invalidate_sdk_pack_cache(sdk)
    return activated


def get_tenant_packs(sdk: TortoiseSDK, *, graph_name: str | None = None,
                     include_removed: bool = False,
                     ensure_self_heal: bool = True) -> list[dict]:
    """Ensure-then-read introspection: the tenant's active packs.

    ``ensure_self_heal=False`` (#17317) is a PURE READ: no ``ensure_tenant_packs``
    MERGE runs, so a GET/read-only or asymmetric-read caller performs zero
    graph writes. The default keeps the historical self-heal for provisioning
    and legacy readers.

    Reads ``PackInstall`` install-state from the tenant graph and joins the
    shared catalog metadata (name/tier/description). Self-heal (convergence
    safety net): when the tenant graph has NO installs on first read,
    re-ensure the starter set then read again — pre-existing tenants converge
    automatically. Disable under ``PACK_STATE_DISABLE_SELF_HEAL=1`` (test-only).
    #2728: the self-heal is ALSO suppressed when the graph carries a
    ``:PackSelection`` marker — a deliberately configured graph (including one
    whose configured set is EMPTY) must never be re-seeded behind the user's
    back, which is exactly what made "remove all" unreachable.

    D6 masking: returns [] when there is genuinely nothing to see (starter
    set empty/unset, catalog unavailable, or ensure failed) — never an error.
    Graph-unreachable RAISES — callers map that to 503 (never empty-on-outage).

    #2728: ``status='removed'`` records are TOMBSTONES — absent from the list
    (that is what "removed" means on the user surface). ``status='disabled'``
    records ARE listed, with their status, because the user surface must show
    an approved-but-extraction-off pack in order to re-enable it.

    ``include_removed`` is for the ONE caller that must not lose sight of a
    tombstone: the Configured-packs view builds its add-list from the catalog
    UNION the graph's own tombstones, because a tenant-authored pack is in no
    catalog and would otherwise be un-addable once removed (removal is a
    desired-state OMIT, not a re-insertable record). Its default keeps every
    other reader's "removed means gone" contract.
    """
    g = _target_graph(sdk, graph_name)
    rows = _read_installs(g)
    if (ensure_self_heal and not rows and not _self_heal_disabled()
            and _read_selection(g) is None):
        ensure_tenant_packs(sdk, graph_name=graph_name)
        rows = _read_installs(g)
    catalog = _resolve_catalog()
    # #2728 review P2-2: the read must report the SOURCE THE WRITE WOULD STORE.
    # ``set_graph_packs`` writes ``rec.get("source")
    # or ("starter" if ns in starter else "manual")``. This read defaulted a
    # NULL ``source`` to ``starter`` unconditionally, so a record with no source
    # (the import path MERGEs version/status/installed_at only — no source) for
    # a NON-starter namespace read "Starter" and became "Manual" after the first
    # Save: exactly the "column flipped after a Save" defect the Source column
    # exists to prevent. Same derivation on both sides, one authority.
    starter = set(_starter_namespaces())
    out: list[dict] = []
    for ns, version, status, source, installed_at in rows:
        if (status or PACK_STATUS_ACTIVE) == PACK_STATUS_REMOVED and not include_removed:
            continue  # #2728: a tombstone is absent from the list
        meta = catalog.get(ns, {})
        out.append({
            "namespace": ns,
            "name": meta.get("name", ns),
            "version": version,
            "tier": meta.get("tier", "free"),
            "description": meta.get("description", ""),
            "status": status or "active",
            "source": source or ("starter" if ns in starter else "manual"),
            "installed_at": installed_at,
        })
    return sorted(out, key=lambda p: p["namespace"])


def _read_installs(g) -> list[tuple[str, str, str, str, str | None]]:
    """Raw install-state read: (namespace, version, status, source, installed_at)."""
    rows = g.query(
        f"MATCH (p:{PACK_INSTALL_LABEL}) "
        "RETURN p.namespace, p.version, p.status, p.source, p.installed_at "
        "ORDER BY p.namespace",
    ).result_set
    return [tuple(r) for r in rows]


# ── #2714 layer 1 (APPROVAL): the graph's active-namespace set ────────────
#
# The compile seams (``compile_value_brief``, the ``build_master_list`` prompt
# it feeds, and ``compile_vocab``) used to iterate the CATALOG UNION — every
# pack in ``packs/``, in every graph. #2714 gates them on the GRAPH's
# installed set instead. The gating itself is a pure filter; the only thing
# that needs the graph is this reader.

#: The node properties that carry a ``ns:kind`` value. Mirrors the ontology's
#: kind fields (``hosted_api._KIND_PROP_KEYS`` is the import-time twin — kept
#: as a local copy so this reader never depends on the hosted import path).
_KIND_PROP_KEYS: tuple[str, ...] = (
    "objectKind", "pointKind", "eventKind", "sourceKind",
    "documentKind", "subjectKind", "actionKind", "kind",
)

#: The kind properties whose BARE values may be attributed back to a declaring
#: pack (#5184). Exactly ONE — ``eventKind``:
#:
#: * it is the leg #1933's FIX-A strips to bare form in the extraction payload
#:   (``extractor_v2``: ``ekind.rsplit(":", 1)[-1]``), so it is the one kind
#:   family that reaches the graph WITHOUT a namespace and is still
#:   attributable. No bare *pack* point kind is ever written (the classifier's
#:   "points" section is core-only — ``_minted_kind_report``: "pack point
#:   kinds are never writable"), and the pack ``sourceTypes`` in the catalog
#:   are core spellings the core leg already admits;
#: * ``objectKind``/``subjectKind`` are DELIBERATELY absent: #8380 gated
#:   ``POST /v1/objects`` / ``POST /v1/subjects``, #5475 gated the SDK/entity +
#:   point write funnels (``sdk._create_entity``, ``sdk.create_point``) and #5202
#:   added the Layer-1 ``entities[].kind`` membership test. The surviving reason
#:   is that those gates constrain a NAMESPACED spelling while this leg would
#:   attribute a BARE one — and a membership test does not say WHICH pack owns
#:   a bare spelling. Adding them here would turn any bare
#:   ``objectKind='campaign'`` into an approval-set write for whichever pack
#:   declares ``campaign`` — the self-widening #5475 closes, reached without
#:   naming a namespace at all.
_ATTRIBUTABLE_BARE_KIND_KEYS: tuple[str, ...] = ("eventKind",)

#: The labels that may carry an ONTOLOGY kind (#9068).
#:
#: Seven of the eight keys in ``_KIND_PROP_KEYS`` need no such guard: they are
#: SPELLED in the ontology's own vocabulary (``objectKind``, ``pointKind``,
#: ``eventKind``, ``sourceKind``, ``documentKind``, ``subjectKind``,
#: ``actionKind``), so a value under one of them can only have been written as
#: an ontology kind. The bare ``kind`` key is different: ``kind`` is a generic
#: classification slot that OTHER models in the same graph own for their own
#: identity, and each owns it differently: ``:Pipeline`` writes a NAMESPACED
#: string into it (``pipeline._write_pipeline`` stores the pipeline KEY, and
#: pipeline keys are namespaced by convention: ``venture:deal``), while
#: ``:Graph`` owns the slot with a package-independent value of its own
#: (``'default'`` / ``'custom'``, e.g. ``sdk._graph_create`` and
#: ``hosted_api``). Either way the slot is not ontology-owned, so a mining pass
#: must not read an ontology kind out of it on those labels.
#:
#: Reading ``kind`` off those labels CONFLATED a pipeline key with an ontology
#: kind: materialising a graph override for ``venture:deal`` put ``venture``
#: into the graph's approved pack set (measured, #9068) — an ungated live write
#: widening the very set that is supposed to gate it. The conflation is the
#: defect, not the pipeline write: gating ``pipeline.py`` instead would start
#: refusing legitimate pipeline edits (the key IS a real namespaced pipeline
#: name, not a pack kind), so the mining leg is what stops guessing.
#:
#: ``Document`` is the retired D10 label (a document is a ``:Source`` now); it
#: is listed because a dump restored from a pre-v3.15 export can still hold
#: ``:Document`` nodes whose legacy ``kind`` values belong to the union.
_ONTOLOGY_LABELS: tuple[str, ...] = (
    "Object", "Point", "Event", "Subject", "Source", "Document",
)

#: Of ``_KIND_PROP_KEYS``, the keys read ONLY off ``_ONTOLOGY_LABELS`` (#9068).
#: Exactly one — see ``_ONTOLOGY_LABELS`` for why the other seven need no
#: scope. Adding a GENERIC-spelling key here is a widening guard, never a
#: compatibility break: a value it stops seeing on a foreign label was never
#: an ontology kind (the direction is narrowing, the same direction every
#: other leg of the union fails in).
_LABEL_SCOPED_KIND_KEYS: tuple[str, ...] = ("kind",)


def bare_event_kind_owners(packs_dir: str | os.PathLike | None = None
                           ) -> dict[str, frozenset[str]]:
    """``{bare event kind: the namespaces declaring it}``, from the catalog.

    The lookup #5184's attribution needs: a bare ``eventKind`` value found in
    the graph's data is mapped back to the pack(s) that declare it.
    ``PackRegistry`` is the loader ``compile_vocab`` reads, so the map and the
    write gate agree on what a pack declares; a manifest that fails to load
    contributes nothing (``load_all`` keeps healthy packs only) — the map
    NARROWS on a broken manifest, never widens.

    Keys are the kind as DECLARED, compared RAW (the gate compares kinds raw
    — #5339 review P2 — so a case-folded lookup would attribute a spelling the
    gate will never accept), and only bare declarations are keys: a namespaced
    value already carries its namespace. Memoized per resolved packs dir.

    Thin wrapper over ``_declared_kind_owners("event_kinds")`` (#5475 review):
    the write gate's approved-spelling suggestion needs the same read for the
    other buckets, so there is ONE ``PackRegistry`` reader for "which packs
    declare this bare kind" instead of two that could drift.
    """
    return _declared_kind_owners("event_kinds", packs_dir)


def _bare_event_kind_namespaces(bare: set[str]) -> frozenset[str]:
    """The namespaces attributable from the graph's BARE event kinds (#5184).

    A bare value is attributed only when BOTH hold:

    * **it is not core event vocabulary** (``commit_schema.EVENT_KINDS``). The
      core leg of the write gate is never gated, so a core spelling is no
      evidence that any pack was ever installed — attributing it would let a
      bare core-named write widen the approval set. (No pack declares a core
      event kind today; the guard is what keeps a future one from becoming a
      silent widening vector.)
    * **exactly ONE catalog pack declares it.** A bare name that two packs
      declare cannot name a pack — the registry's own rule is that an
      ambiguous bare reference is an error (``PackRegistry._resolve_kind_ref``)
      — so the union never guesses. Pinned by
      ``test_live_catalog_declares_no_ambiguous_bare_event_kind``, which is
      what makes this bound lossless against today's catalog.

    ⚠️ FAILURE DIRECTION — NARROWING, like every other leg here: a catalog
    read that raises contributes NOTHING (logged at WARNING) and must never
    escape, because ``graph_installed_namespaces`` does not catch it — an
    escape would abort the approval-set read rather than narrow it. Pinned by
    ``test_bare_kind_attribution_failure_narrows_never_widens``.
    """
    try:
        from tortoise.commit_schema import EVENT_KINDS
        candidates = {v for v in bare if v and v not in EVENT_KINDS}
        if not candidates:
            # The common case (a graph whose bare event kinds are core, e.g.
            # ``AgentSession``): no catalog read at all.
            return frozenset()
        owners = bare_event_kind_owners()
        out: set[str] = set()
        for value in candidates:
            declaring = owners.get(value)
            if declaring is not None and len(declaring) == 1:
                out.update(declaring)
        return frozenset(out)
    except Exception as e:  # noqa: BLE001, RUF100
        log.warning("pack_state: bare-event-kind attribution failed — the "
                    "bare event kinds contribute no namespace to the "
                    "back-compat union: %s", e)
        return frozenset()


def graph_kind_namespaces(g) -> frozenset[str]:
    """Namespaces already PRESENT IN THE GRAPH'S DATA (the back-compat union).

    A pack that was installed when data was written can stop being installed
    (``delete_tenant_manifest`` flips its ``PackInstall`` to
    ``status='removed'``) while its kinds remain all over the graph. Those
    kinds must stay READABLE and WRITABLE — a gate that rejects vocabulary
    the graph already contains would make old data un-updatable (#2714
    indicator 2).

    Two legs, both required:

    * **A ``ns:kind`` value names its pack directly** — the prefix is the
      namespace that keeps the pack alive.
    * **A BARE pack EVENT kind is attributed back to its declaring pack**
      (#5184). #1933's FIX-A strips the namespace off an event kind before the
      payload is built (``extractor_v2``: ``ekind.rsplit(":", 1)[-1]``), so
      ``agent-ops:ruleRevised`` reaches the graph as bare ``ruleRevised`` and
      the prefix leg cannot see it. Without this leg a graph whose
      ``:PackInstall`` records do not include that pack — but whose data
      carries the pack's events — drops the namespace from the approval set,
      and a NEW write of a kind the graph already holds is 422'd: #2714
      indicator 2 inverted. Only ``eventKind`` is attributable (see
      ``_ATTRIBUTABLE_BARE_KIND_KEYS`` and ``_bare_event_kind_namespaces``).

    Un-namespaced kind values outside that one leg (legacy/core forms, bare
    object/subject/point kinds) contribute nothing: a bare value the CORE leg
    of the write gate admits names no pack, and a bare value no pack declares
    names nothing at all.

    The bare ``kind`` property is read only off the ONTOLOGY labels
    (``_ONTOLOGY_LABELS`` / ``_LABEL_SCOPED_KIND_KEYS``, #9068): ``kind`` is a
    generic slot that ``:Pipeline`` (the pipeline key) and ``:Graph``
    (``kind='default'``) also own, so reading it label-agnostically turned a
    pipeline key into a pack namespace — an ungated live write widening the
    approval set. The seven qualified keys stay label-agnostic: their SPELLING
    is the ontology's.

    Writers this function deliberately does not gate, stated so a reader does
    not take "the write path is closed" literally (#9068):

    * ``rebuild_all`` / ``recover_from_log`` fold a record that came FROM the
      journal — refusing at replay would make a committed record unfoldable,
      strictly worse than the widening;
    * ``retype.py`` / ``tools/retype_snapshot.py`` transform an OFFLINE dump
      and never touch a live graph (they validate the target kind against the
      declared vocabulary instead — ``RetypeError``);
    * ``migrate_kinds.py`` is a deliberate, operator-run re-typing of the
      graph's own historical rows: it is the SANCTIONED way to introduce a
      pack namespace into data written before the pack existed, so its
      ``SET n.<kindProp>`` is a widening BY DESIGN (see its docstring).

    ⚠️ COST: one property scan per key (8) — a whole-graph read. The
    caller's memo does NOT shelter it: ``tenant_view`` folds the approval set
    into its cache key, so the scan runs on every call (measured ~6 ms at
    300 nodes, and O(nodes) in the graph's size). The gate is a compile-time
    decision, not a render-time one — the cost is per capture, not per prompt
    render. An index on the kind properties, or a cheap data-version signal
    feeding the key, is the optimization. The #5184 attribution adds a catalog
    read ONLY when the data holds a non-core bare event kind (a graph whose
    event kinds are all namespaced or core pays nothing), and that read is
    memoized per resolved packs dir (``bare_event_kind_owners``).

    ⚠️ FAILURE DIRECTION — NARROWING, not widening. A property scan that
    raises omits that key's namespaces (logged at WARNING) and the loop
    continues, so the returned union can only be SMALLER than a complete
    scan — never larger. The bare-event attribution narrows the same way: a
    failed catalogue read contributes no namespaces (logged at WARNING) and
    never escapes this function. The consequence is deliberate and bounded: a
    namespace discoverable ONLY through the failed key drops out of the
    back-compat union, so historical data using it could be refused at the
    write gate until a later successful scan. The record leg (the inline
    ``recorded`` set in ``graph_installed_namespaces``) and the core
    vocabulary are unaffected. The alternative — failing open to the catalog
    union — would silently DISABLE the gate on a graph error and re-create
    the exact "every graph mints every pack's kinds" defect #2714 exists to
    fix. Pinned by ``test_kind_scan_failure_narrows_never_widens``.
    """
    out: set[str] = set()
    bare_attributable: set[str] = set()
    # #9068: the label scope is a CONSTANT predicate built once, not a per-key
    # f-string branch — it is the same six labels for every scoped key, and a
    # predicate assembled per call could drift between keys.
    ontology_scope = "(" + " OR ".join(
        f"n:{label}" for label in _ONTOLOGY_LABELS) + ")"
    for key in _KIND_PROP_KEYS:
        # The generic-spelling keys are read ONLY off the ontology labels;
        # the qualified ones keep the label-agnostic scan because their
        # spelling is the ontology's own (`_LABEL_SCOPED_KIND_KEYS`).
        label_predicate = (
            f"{ontology_scope} AND " if key in _LABEL_SCOPED_KIND_KEYS else "")
        try:
            rows = g.query(
                f"MATCH (n) WHERE {label_predicate}n.{key} IS NOT NULL "
                f"RETURN DISTINCT n.{key}",
            ).result_set
        except Exception as e:  # noqa: BLE001, RUF100
            # Narrow the union, never widen it — see FAILURE DIRECTION above.
            log.warning("pack_state: kind-namespace scan failed for %s — "
                        "that key's namespaces are omitted from the "
                        "back-compat union: %s", key, e)
            continue
        try:
            for row in rows:
                val = row[0] if row else None
                if not isinstance(val, str):
                    continue
                if ":" in val:
                    ns = val.split(":", 1)[0].strip()
                    if ns:
                        out.add(ns)
                elif key in _ATTRIBUTABLE_BARE_KIND_KEYS:
                    # #5184: a BARE attributable kind carries no prefix, so
                    # the branch above cannot name its pack. Collected here
                    # and resolved after the scans (below).
                    bare = val.strip()
                    if bare:
                        bare_attributable.add(bare)
        except Exception as e:  # noqa: BLE001, RUF100
            # The DECODE is inside the same NARROWING guard as the scan: a
            # row we cannot decode (a non-subscriptable row, a None
            # result_set) contributes nothing, and everything decoded so
            # far stays. Letting it escape would break the contract the
            # FAILURE DIRECTION note above states — and, because
            # graph_installed_namespaces does not catch it, would abort the
            # approval-set read rather than narrow it.
            log.warning("pack_state: kind-namespace row decode failed for "
                        "%s — the remaining rows for that key are omitted "
                        "from the back-compat union: %s", key, e)
            continue
    # #5184: the bare-event leg, resolved AFTER the scans so a failed scan
    # still contributes whatever the other keys found — narrowing, never
    # widening (the FAILURE DIRECTION contract above).
    out |= _bare_event_kind_namespaces(bare_attributable)
    return frozenset(out)


# ── #2728: per-graph pack SELECTION (state model + write core) ────────────
#
# #318 wrote activation records only into each team's DEFAULT graph, every
# reader was additive, and ``get_tenant_packs`` self-healed an empty read back
# to the starter set — so there was no primitive that could express "this graph
# is configured and its set is EMPTY". #2728 adds the two missing halves:
#
#   * a per-graph ``(:PackSelection {revision, ...})`` marker, whose PRESENCE
#     means "deliberately configured" — it is what makes an intentional empty
#     set expressible, what suppresses the self-heal, and what carries the
#     optimistic-concurrency revision;
#   * one read core, ``resolved_pack_set``, which is status-aware once the
#     marker is present and byte-identical to #2714's contract when it is not.
#
# The marker's precedence is the ratified contract (#2728 scope): **no marker
# → no restriction** (the legacy union — every pre-#318, self-hosted, and
# restored graph); **marker present → the ACTIVE records ∪ the already-in-data
# union**. The data leg is what keeps #2714 indicator 2: a namespace whose
# kinds are already in the graph stays readable and writable after it is
# disabled or removed.


def _read_selection(g) -> PackSelection | None:
    """Read the graph's ``:PackSelection`` marker, or ``None`` when absent.

    At most one node exists per graph (the graph is the isolation boundary,
    so no id property is needed). A malformed/absent ``revision`` reads as 0:
    the marker's PRESENCE is the payload, and a revision we cannot parse must
    not be mistaken for absence.
    """
    rows = g.query(
        f"MATCH (s:{PACK_SELECTION_LABEL}) "
        "RETURN s.revision, s.configured_at, s.updated_by",
    ).result_set
    if not rows:
        return None
    row = rows[0]
    try:
        revision = int(row[0] or 0)
    except (TypeError, ValueError):
        revision = 0
    return PackSelection(revision=revision, configured_at=row[1],
                         updated_by=row[2])


def read_pack_selection(sdk: TortoiseSDK, *,
                        graph_name: str | None = None
                        ) -> PackSelection | None:
    """The graph's selection marker (``None`` = never explicitly configured)."""
    return _read_selection(_target_graph(sdk, graph_name))


def _cas_first_selection(g, *, revision: int, updated_by: str | None,
                         now: str) -> bool:
    """Conditional FIRST configuration — the compare-and-swap for
    ``expected_revision == 0`` (#8648 review P2).

    Creates the marker ONLY when none exists (``MERGE … ON CREATE``) and
    reports whether THIS call created it. The winner is decided by a per-call
    write token: ``ON CREATE`` stamps it, ``ON MATCH`` leaves the node's
    existing token alone, and only the creator reads its own token back. Two
    workers racing a graph's first PUT both pre-read ``None``, but exactly one
    MERGE creates the node — so the loser refuses with ``PackRevisionConflict``
    having written NOTHING, instead of applying a second set under the same
    ``revision = 1`` and renumbering an already-advanced marker backwards.

    Before this, only the existing-marker branch was conditional
    (``_bump_selection``), so the documented cross-worker contract — "a write
    that reports revision N really owns revision N" — did not hold for the
    FIRST configuration.
    """
    token = os.urandom(16).hex()
    rows = g.query(
        f"MERGE (s:{PACK_SELECTION_LABEL}) "
        "ON CREATE SET s.revision = $rev, s.configured_at = $now, "
        "    s.updated_at = $now, s.updated_by = $by, "
        "    s.write_token = $token "
        "RETURN s.write_token",
        params={"rev": int(revision), "now": now, "by": updated_by,
                "token": token},
    ).result_set
    return bool(rows) and rows[0][0] == token


def _bump_selection(g, *, expected: int, revision: int,
                    updated_by: str | None, now: str) -> bool:
    """Conditional revision bump — the compare-and-swap the PUT depends on.

    Bumps ONLY when the marker still holds ``expected``, and reports whether
    it matched. This is the cross-worker half of the concurrency contract:
    the in-process lock serializes one worker's writers, but two API workers
    on one graph would otherwise both pass the same pre-read equality check.
    The bump is a single statement, so on a server-side engine it either wins
    or loses as a whole.

    Called BEFORE any install record is written, so a loser refuses without
    having mutated the graph (a record-first order would leave a partial
    write behind the 409).
    """
    rows = g.query(
        f"MATCH (s:{PACK_SELECTION_LABEL}) WHERE s.revision = $exp "
        "SET s.revision = $rev, s.updated_at = $now, s.updated_by = $by "
        "RETURN s.revision",
        params={"exp": int(expected), "rev": int(revision), "now": now,
                "by": updated_by},
    ).result_set
    return bool(rows)


def _invalidate_sdk_pack_cache(sdk: TortoiseSDK) -> None:
    """Invalidate the cached ``:PackInstall`` namespace set on *sdk*'s projection."""
    proj = getattr(sdk, "_proj", None)
    fn = getattr(proj, "invalidate_pack_namespace_cache", None)
    if callable(fn):
        fn()


def installed_pack_namespaces_for_graph(g) -> frozenset[str] | None:
    """Lightweight ``:PackInstall`` + ``:PackSelection``-only namespace set (#11656).

    Matches ``resolved_pack_set_for_graph``'s tri-state semantics WITHOUT the
    O(nodes) ``graph_kind_namespaces(g)`` scan (so write-path gates never walk
    every node in the graph):
    - no ``:PackInstall`` rows and no ``:PackSelection`` node → ``None``
    - ``:PackInstall`` rows without selection marker → all recorded namespaces
    - ``:PackSelection`` marker present → active recorded namespaces only
      (``frozenset()`` expresses a deliberate empty set)
    """
    rows = _read_installs(g)
    selection = _read_selection(g)
    if not rows and selection is None:
        return None
    if selection is None:
        return frozenset(ns for ns, _v, _status, _src, _at in rows if ns)
    return frozenset(
        ns for ns, _v, status, _src, _at in rows
        if ns and (status or PACK_STATUS_ACTIVE) == PACK_STATUS_ACTIVE
    )


def resolved_pack_set_for_graph(g) -> ResolvedPackSet:
    """#2728/#5475 — the read core over ``:PackInstall`` + selection, for a GRAPH.

    Split out of ``resolved_pack_set`` so a write seam that holds a bare graph
    handle and NO SDK can ask the graph's own approval-set question (#5475:
    ``api.EventAPI`` is exactly that seam — it carries a projection, not an
    SDK). The alternative — each seam re-deriving "records ∪ data" — is how a
    second, subtly different approval set gets minted, which is the drift
    ``graph_installed_namespaces`` exists to prevent (see its "single read
    core" note). The SDK wrapper below resolves the TARGET graph (it applies
    the docker-lane name derivation); everything after that is this function,
    so the two surfaces cannot disagree.

    Graph-unreachable RAISES (same posture as ``get_tenant_packs``).
    """
    rows = _read_installs(g)
    selection = _read_selection(g)
    if not rows and selection is None:
        return ResolvedPackSet(namespaces=None, revision=0, configured=False)
    if selection is None:
        recorded = {ns for ns, _v, _status, _src, _at in rows if ns}
    else:
        recorded = {
            ns for ns, _v, status, _src, _at in rows
            if ns and (status or PACK_STATUS_ACTIVE) == PACK_STATUS_ACTIVE
        }
    return ResolvedPackSet(
        namespaces=frozenset(recorded) | graph_kind_namespaces(g),
        revision=selection.revision if selection is not None else 0,
        configured=selection is not None,
    )


def graph_approval_namespaces(g) -> frozenset[str] | None:
    """#5475 — the graph's APPROVAL set from a bare graph handle.

    The same answer ``graph_installed_namespaces(sdk)`` gives, for the write
    seams that hold no SDK (``api.EventAPI``). ``None`` keeps its meaning: no
    ``:PackInstall`` records — the catalog union, #2714 indicator 3.
    """
    return resolved_pack_set_for_graph(g).namespaces


def resolved_pack_set(sdk: TortoiseSDK, *,
                      graph_name: str | None = None) -> ResolvedPackSet:
    """#2728 — the SINGLE read core over ``:PackInstall`` + the selection marker.

    This is the one place that decides what "this graph's pack set" means, so
    the team-wide introspection surface (``get_tenant_packs``) and the compile
    seams (``graph_installed_namespaces``) cannot disagree.

    * **no marker, no records** → ``namespaces=None`` (the catalog union —
      #2714 indicator 3; every pre-#318/self-hosted/restored graph);
    * **records but no marker** → ``recorded(any status) ∪ data`` — byte-for-byte
      #2714's contract today (the "keep writable union" arm of its decision
      (a)); nothing about an unconfigured graph changes;
    * **marker present** → ``recorded(status='active') ∪ data``, with
      ``revision`` and ``configured=True``. A deliberately disabled/removed
      namespace leaves the set UNLESS its kinds are already in the graph, in
      which case the data leg keeps them writable (indicator 2 inverted would
      make old data un-updatable). An explicit EMPTY set is now expressible:
      ``frozenset()`` with ``configured=True``, never ``None``.

    Deliberately does NOT self-heal: re-seeding here would make "no records"
    indistinguishable from "the starter set installed" and destroy the union
    fallback (#2714's own note). Graph-unreachable RAISES — an outage must
    never read as "this graph has no packs".
    """
    return resolved_pack_set_for_graph(_target_graph(sdk, graph_name))


def set_graph_packs(sdk: TortoiseSDK, *,
                    packs: list[dict],
                    expected_revision: int | None = None,
                    graph_name: str | None = None,
                    updated_by: str | None = None) -> ResolvedPackSet:
    """#2728 — full desired-state replace of a graph's pack set.

    ``packs`` is the COMPLETE desired set: ``[{"namespace": str, "status":
    "active"|"disabled"}, ...]``. A recorded namespace missing from ``packs``
    is tombstoned (``status='removed'``) — never deleted — so the audit trail
    survives and a future reader can still explain why a graph stopped minting
    a kind. Omission is the only way to express removal; ``status='removed'``
    is rejected as an input (``InvalidPackStatus``).

    ``expected_revision`` is the optimistic-concurrency token: when supplied it
    must equal the graph's current revision or ``PackRevisionConflict`` is
    raised (the REST surface makes it REQUIRED — two admins must not silently
    last-write-win). ``None`` is for internal callers that own the graph
    (provisioning, CLI, backfill).

    The mutation is serialized per physical graph (``_pack_selection_lock``)
    within one worker, and the marker moves with a CONDITIONAL compare-and-swap
    BEFORE any install record is written — ``_cas_first_selection`` for the
    FIRST configuration (``expected_revision == 0``) and ``_bump_selection``
    for every later one. (The first-write branch used to be an unconditional
    ``MERGE … SET revision = 1``, so two workers racing a graph's FIRST PUT
    both reported a 200 claiming revision 1 over an interleaved set — the
    cross-worker guarantee below did not hold there.) Together those make the
    caller's contract — "a write that reports revision N really owns revision
    N" — hold across workers: the loser of a race gets a 409 and
    has written nothing. (It is not a multi-statement transaction, so a process
    killed between the bump and the record writes leaves the marker one
    revision ahead; the next successful PUT reconciles it, and this is a
    management-plane action, not a ledger.)

    The marker is written on FIRST configuration even when the desired set is
    already the recorded one — that write is the event that pins the graph
    (suppresses the self-heal) and makes an explicit empty set preservable.
    ``revision`` becomes 1 on that first write and increments on every
    effective change thereafter; a no-op PUT keeps the revision unchanged
    (so an idempotent retry is safe).

    Returns the RESOLVED set (post-write), not the requested one — the caller
    sees the same value the compile seams will.
    """
    g = _target_graph(sdk, graph_name)
    lock_graph = _resolved_graph_name(sdk, graph_name)
    catalog = _resolve_catalog()
    starter = set(_starter_namespaces())

    desired: dict[str, str] = {}
    for entry in packs:
        ns = str((entry or {}).get("namespace") or "").strip()
        if not ns:
            raise UnknownPackNamespace(ns)
        status = str((entry or {}).get("status") or PACK_STATUS_ACTIVE).strip()
        if status not in _CONFIGURABLE_STATUSES:
            raise InvalidPackStatus(status)
        if ns in desired:
            raise ValueError(f"duplicate pack namespace: {ns!r}")
        desired[ns] = status

    with _pack_selection_lock(lock_graph):
        selection = _read_selection(g)
        current_revision = selection.revision if selection is not None else 0
        if (expected_revision is not None
                and int(expected_revision) != current_revision):
            raise PackRevisionConflict(current_revision)

        existing: dict[str, dict] = {
            ns: {"version": version, "status": status, "source": source}
            for ns, version, status, source, _at in _read_installs(g) if ns
        }
        for ns in desired:
            if ns not in catalog and ns not in existing:
                raise UnknownPackNamespace(ns)

        existing_configurable = {
            ns: (rec["status"] or PACK_STATUS_ACTIVE)
            for ns, rec in existing.items()
            if (rec["status"] or PACK_STATUS_ACTIVE) in _CONFIGURABLE_STATUSES
        }
        changed = existing_configurable != desired
        now = datetime.now(timezone.utc).isoformat()  # noqa: UP017

        # The MARKER moves FIRST, and conditionally. Two reasons, both
        # deliberate: (1) a cross-worker loser must refuse BEFORE any install
        # record is touched, or the 409 would sit on top of a partial write;
        # (2) the conditional bump is the compare-and-swap that makes the
        # optimistic-concurrency token more than a pre-read equality check.
        if selection is None:
            if not _cas_first_selection(g, revision=1,
                                        updated_by=updated_by, now=now):
                # A peer created the marker between our read and our write.
                # Report the revision the graph ACTUALLY holds, write nothing.
                latest = _read_selection(g)
                raise PackRevisionConflict(
                    latest.revision if latest is not None else 0)
        elif changed and not _bump_selection(g, expected=current_revision,
                                            revision=current_revision + 1,
                                            updated_by=updated_by, now=now):
            # Lost the race between our read and our write — report the
            # revision the graph ACTUALLY holds now, and write nothing.
            latest = _read_selection(g)
            raise PackRevisionConflict(
                latest.revision if latest is not None
                else current_revision)

        for ns, status in desired.items():
            rec = existing.get(ns) or {}
            meta = catalog.get(ns, {})
            version = meta.get("version") or rec.get("version")
            source = (rec.get("source")
                      or ("starter" if ns in starter else "manual"))
            with _pack_install_lock(lock_graph, ns):
                g.query(
                    f"MERGE (p:{PACK_INSTALL_LABEL} {{namespace: $ns}}) "
                    "SET p.version = coalesce($version, p.version), "
                    "    p.status = $status, p.source = $source, "
                    "    p.installed_at = coalesce(p.installed_at, $now), "
                    "    p.updated_at = $now, p.updated_by = $by",
                    params={"ns": ns, "version": version, "status": status,
                            "source": source, "now": now, "by": updated_by},
                )

        for ns, rec in existing.items():
            if ns in desired:
                continue
            if (rec["status"] or PACK_STATUS_ACTIVE) == PACK_STATUS_REMOVED:
                continue  # already a tombstone — idempotent
            with _pack_install_lock(lock_graph, ns):
                g.query(
                    f"MATCH (p:{PACK_INSTALL_LABEL} {{namespace: $ns}}) "
                    "SET p.status = $removed, p.updated_at = $now, "
                    "    p.updated_by = $by",
                    params={"ns": ns, "removed": PACK_STATUS_REMOVED,
                            "now": now, "by": updated_by},
                )

    _invalidate_sdk_pack_cache(sdk)
    return resolved_pack_set(sdk, graph_name=graph_name)


def graph_installed_namespaces(sdk: TortoiseSDK, *,
                               graph_name: str | None = None
                               ) -> frozenset[str] | None:
    """The graph's APPROVAL set (#2714 layer 1) — which packs this graph allows.

    ``None`` is a MEANINGFUL return, not an empty one:

    * ``None`` — the graph has **no ``:PackInstall`` records at all**. The
      caller MUST fall back to the catalog union (today's behaviour). Every
      pre-#318 graph, every self-hosted graph, and every graph restored
      without pack state has no records — gating those to ``core``-only would
      break them while the new tests still passed (#2714 indicator 3).
    * a frozenset — the graph HAS records. The set is
      ``recorded ∪ already-in-data``: the recorded namespaces (see the removal
      note below for which statuses count) plus every namespace already
      present in the graph's data (``graph_kind_namespaces``).
    * an EMPTY frozenset — a CONFIGURED graph whose deliberate set is empty
      (#2728). Distinct from ``None``: the graph was pinned by a user, so the
      catalog-union fallback above must NOT apply. `user intent is empty` is
      a real answer, and conflating it with `never configured` is exactly the
      defect the ``:PackSelection`` marker exists to prevent.

    ``ensure_tenant_packs``/``get_tenant_packs`` are deliberately NOT used
    here: both SELF-HEAL an empty graph by re-activating the starter set
    (#318 convergence), which would make "no activation records"
    indistinguishable from "starter set installed" and destroy the union
    fallback above. This reads the raw records instead.

    ⚠️ This is a whole-graph read (it runs the per-property kind scans).
    ``tenant_view`` — its only caller — folds the returned set into its memo
    KEY, so the scan runs per call and the memo caches the compiled brief,
    not the scan. That is deliberate: a memo whose key omitted the data leg
    served a stale approval set (an imported graph, or a commit through a
    write door that does not yet consult the gate — see #5163).

    **Removal semantics (#2714 open decision (a) — uninstall vs tombstone):**
    an UNCONFIGURED graph keeps the non-destructive default — a namespace with
    a non-active record (``status='removed'``) STAYS in the set, because its
    kinds are still in the data and the compile seams must keep accepting them.
    #2728 RESOLVES that open decision for a CONFIGURED graph: once a
    ``:PackSelection`` marker exists, only ``status='active'`` records count —
    that is what makes disable/remove take effect — while the data leg keeps a
    removed namespace writable whenever its kinds are already in the graph. A
    graph with no marker is unaffected, so #2714's contract holds verbatim for
    every graph that exists today.

    Thin wrapper over ``resolved_pack_set`` (#2728), which is itself a thin
    wrapper over ``resolved_pack_set_for_graph`` — THE read core. Both entry
    points (this one and the graph-handle reader ``graph_approval_namespaces``)
    delegate to it one line down, so the approval set and the introspection
    surface cannot drift; a THIRD derivation is exactly the drift this note
    forbids (adding a reader is two lines, never a re-implementation of the
    records ∪ data union).

    Graph-unreachable RAISES (same posture as ``get_tenant_packs``: an
    outage must never read as "this graph has no packs" and silently widen
    or narrow the gate).
    """
    return resolved_pack_set(sdk, graph_name=graph_name).namespaces


#: The namespace of the CORE vocabulary — the engine's own kinds, not an
#: ontology pack. ``compile_value_brief`` emits core kinds as ``core:<kind>``
#: and ``pack_registry._resolve_kind_ref`` normalizes that spelling to the bare
#: kind (its ``ref.startswith("core:")`` branch is the twin of this constant —
#: NOT re-derivable from it, because that seam spells the prefix as a literal),
#: so ``core:x`` is a SPELLING OF ``x`` and names no pack (#5475).
CORE_NAMESPACE = "core"

#: Kind property → the ``PackManifest`` attribute declaring that bucket's
#: kinds. DERIVED from ``domain_loader._BUCKET_ATTRS`` — its declared twin
#: (the ``_KIND_PROP_KEYS``/``hosted_api`` relationship, one module over) — so a
#: bucket added or renamed there cannot leave the refusal's suggestion leg
#: quietly naming nothing. ``subjectKind`` drops out because that map points it
#: at ``None``: manifest v3 has no ``subjectKinds`` list, so a suggestion there
#: would invent a bucket the schema does not declare.
_KIND_PROP_PACK_ATTR: dict[str, str] = {
    prop: attr for prop, attr in _BUCKET_KIND_ATTRS.items() if attr
}

#: Memo for ``_declared_kind_owners`` — the ONE reader of "which packs declare
#: this bare kind" (``bare_event_kind_owners`` delegates here). Keyed by
#: ``(resolved packs dir, attr)``: packs are static per process per dir — the
#: ``value_extractor._KIND_SPEC_CACHE`` precedent — and ``GateMemo`` keeps it
#: bounded, LRU and thread-safe.
_DECLARED_KIND_OWNERS = GateMemo()


def _declared_kind_owners(attr: str,
                          packs_dir: str | os.PathLike | None = None
                          ) -> dict[str, frozenset[str]]:
    """``{bare kind: the namespaces declaring it}`` for ONE manifest bucket.

    The lookup ``approved_kind_alternatives`` needs. Read from the same
    ``PackRegistry`` the compile seams read, so a suggestion can never name a
    kind the write gate would then refuse; a manifest that fails to load
    contributes nothing (``load_all`` keeps healthy packs only) — this NARROWS
    the suggestion list, never invents an alternative (#5475).
    """
    if packs_dir is None:
        from tortoise.pack_registry import default_packs_dir
        packs_dir = default_packs_dir()
    cache_key = (str(packs_dir), str(attr))
    cached = _DECLARED_KIND_OWNERS.get(cache_key)
    if cached is not None:
        return cached
    from tortoise.pack_registry import PackRegistry
    registry = PackRegistry(packs_dir)
    registry.load_all()
    owners: dict[str, set[str]] = {}
    for ns, pack in registry.packs.items():
        for kind in getattr(pack, attr, None) or ():
            owners.setdefault(str(kind), set()).add(ns)
    return _DECLARED_KIND_OWNERS.put_if_absent(
        cache_key, {k: frozenset(v) for k, v in owners.items()})


def kind_named_packs(kind: str, *, attribute_bare: bool = False
                     ) -> tuple[str, ...]:
    """The pack namespaces this kind SPELLING names — the ONE home for #5475.

    Every write door needs the same answer to the same question, and the doors
    must not answer it differently (an input constraint that one door applies
    and another does not is the defect this issue closes), so the reading is
    here and the doors only decide what to do with it.

    * a NAMESPACED kind names the pack in its prefix (compared RAW — every
      gate seam compares raw: ``_installed_pack_ns``, ``compile_value_brief``,
      ``compile_kind_index_spec`` and ``compile_vocab``, #5339 review P2);
    * an EMPTY namespace (``":kind"``) names no pack and is not collected by
      ``graph_kind_namespaces`` (``if ns:``);
    * the ``core:`` spelling names NO pack — it is the engine's own vocabulary
      (see ``CORE_NAMESPACE``), so it is admitted exactly as the bare kind it
      spells is;
    * a BARE kind names no pack EITHER — except under ``attribute_bare``,
      where the #5184 leg applies: a bare value that exactly ONE catalog pack
      declares is mined back into that pack's namespace by
      ``graph_kind_namespaces`` when it is an attributable key
      (``_ATTRIBUTABLE_BARE_KIND_KEYS`` = ``eventKind`` only). A door writing
      such a key must constrain the bare spelling too, or it re-opens the
      widening the prefix leg closes (#5475 comment 2026-10-13).

    The ``attribute_bare`` catalog read is memoized per resolved packs dir and
    fails NARROWING (no namespace ⇒ nothing named ⇒ admitted), matching
    ``_bare_event_kind_namespaces``' own contract.
    """
    if not isinstance(kind, str):
        return ()
    ns, sep, _ = kind.partition(":")
    if sep:
        ns = ns.strip()
        if not ns or ns == CORE_NAMESPACE:
            return ()
        return (ns,)
    if not attribute_bare:
        return ()
    bare = kind.strip()
    if not bare:
        return ()
    return tuple(sorted(_bare_event_kind_namespaces({bare})))


def unapproved_kind_pack(kind: str,
                         approved: frozenset[str] | None,
                         *, attribute_bare: bool = False) -> str | None:
    """The UNAPPROVED pack namespace this write names, or ``None``.

    The refusal a write door raises needs the namespace to name in its
    message, so the decision and its explanation come from one call rather
    than from a boolean plus a re-parse in the caller.

    ``approved is None`` (no ``:PackInstall`` records ⇒ the catalog union,
    #2714 indicator 3) and a spelling that names no pack are both ``None`` —
    this is an input constraint on pack namespaces, NOT a blanket ban on
    writes.
    """
    if approved is None:
        return None
    for ns in kind_named_packs(kind, attribute_bare=attribute_bare):
        if ns not in approved:
            return ns
    return None


def approved_kind_alternatives(kind: str,
                              approved: frozenset[str] | None,
                              *, prop: str) -> list[str]:
    """``ns:kind`` spellings this graph MAY write, for the refusal message.

    The owner ruling on #5475 (2026-10-17) asks the system to "normalize to
    approved namespaces and kinds" and to be "fairly smart … user friendly"
    rather than merely blocking. The normalization is offered HERE, as an
    explicit alternative the writer can adopt, and never applied silently: the
    same ruling takes Option A ("never quietly normalise"), a silent rewrite
    would store a kind the caller did not write, and the write would be
    metered/audited under the rewritten kind.

    Only alternatives the graph may actually write are returned: the same bare
    kind declared by a pack whose namespace is in the approval set. Empty when
    ``prop`` has no catalog bucket (``subjectKind``), when the bare kind is
    declared by nobody, or when no declaring pack is approved.

    ⚠️ FAILURE DIRECTION — narrowing, and it must never raise: this runs on a
    REFUSAL path, so a failed catalog read degrades to "no suggestion" (the
    refusal itself still happens) rather than turning a clear rejection into
    an unrelated error.
    """
    attr = _KIND_PROP_PACK_ATTR.get(prop)
    if not attr or approved is None or not isinstance(kind, str):
        return []
    bare = kind.partition(":")[2].strip()
    if not bare:
        return []
    try:
        owners = _declared_kind_owners(attr).get(bare) or frozenset()
    except Exception as e:  # noqa: BLE001, RUF100
        log.warning("pack_state: kind-alternative lookup failed — the "
                    "refusal names no alternative spelling: %s", e)
        return []
    return [f"{ns}:{bare}" for ns in sorted(owners) if ns in approved]


def kind_namespace_is_approved(kind: str,
                               approved: frozenset[str] | None) -> bool:
    """#5475: may a graph WRITE a kind with this spelling?

    The approval set (``graph_installed_namespaces``) decides which packs a
    graph may write, but its DATA leg (``graph_kind_namespaces``) is mined out
    of values already in the graph — so a write door that persisted an
    unvalidated ``ns:kind`` value WIDENED the very set that is supposed to
    gate it, and the gate was advisory for any namespace the caller named
    (#5475: ``objectKind=marketing:contentBrief`` on a ``dev``-only graph made
    the whole ``marketing`` pack writable).

    This is the INPUT constraint that closes it, stated as the closure
    property the set needs: **a write may only use a namespace the set already
    contains**. ``ns`` is compared RAW (no case folding), matching every other
    gate seam — ``_installed_pack_ns``, ``compile_value_brief``,
    ``compile_kind_index_spec`` and ``compile_vocab`` (#5339 review, P2).

    * a BARE kind (no ``:``) names no pack, cannot widen the set, and is
      admitted — the core/legacy leg is never gated (``compile_vocab`` gates
      only its pack legs). That holds for the kind fields THIS constraint
      guards: #5184's bare-kind attribution reads ``eventKind`` only and
      deliberately excludes objectKind/subjectKind (see
      ``_ATTRIBUTABLE_BARE_KIND_KEYS``), so a bare write through these doors
      still cannot widen the approval set;
    * an empty namespace (``":kind"``) contributes nothing to
      ``graph_kind_namespaces`` either, so it is admitted on the same grounds;
    * the ``core:`` spelling names no PACK — it is the engine's own vocabulary
      (``CORE_NAMESPACE``), which ``compile_value_brief`` emits and
      ``pack_registry._resolve_kind_ref`` normalizes to the bare kind. A
      ``core:`` write can therefore add only ``core`` to the mined namespace
      set, which grants no pack, so it is admitted exactly as its bare form
      is. (Without this the SDK/commit door would refuse every
      ``core:Project``-spelled entity kind the extractor produces — the
      spelling catalogued in comment 2026-10-13 as a form the fix must not
      break.)
    * ``approved is None`` is the MEANINGFUL back-compat answer, not an empty
      one: the graph has no ``:PackInstall`` records, so its approval set IS
      the catalog union (#2714 indicator 3) and every namespace is already
      writable.

    Keeping the check against the resolved set (records **∪** data) is what
    preserves #2714 indicator 2: a namespace the graph's own data already
    carries is IN the set, so historical rows stay updatable.
    """
    if approved is None:
        return True
    return all(ns in approved for ns in kind_named_packs(kind))


def _snake_case(name: str) -> str:
    """``objectKind`` → ``object_kind`` (the payload spelling, #5475)."""
    return "".join("_" + c.lower() if c.isupper() else c for c in name)


#: Payload-key spelling → the CANONICAL ``_KIND_PROP_KEYS`` name. TWO spellings,
#: because the projection persists them onto the SAME node property: the SDK /
#: hosted doors write ``objectKind``, while ``EventAPI`` (this module's other
#: journal-first seam) writes ``object_kind`` and ``_upsert_object`` maps it to
#: ``objectKind``. A gate keyed on one spelling is bypassable by the other —
#: the exact defect ``_KIND_PROP_KEYS`` exists to prevent, one layer down.
_KIND_PROP_SPELLINGS: dict[str, str] = {
    **{k: k for k in _KIND_PROP_KEYS},
    **{_snake_case(k): k for k in _KIND_PROP_KEYS},
}

#: Depth bound for ``kind_spellings_in_payload``. Journal payloads nest two or
#: three levels (``point``/``event.uses[]``); the bound only stops a malicious
#: or accidental self-referential structure from walking forever.
_KIND_PAYLOAD_MAX_DEPTH = 8


def kind_spellings_in_payload(payload) -> list[tuple[str, str]]:
    """Every ``(kind PROPERTY, value)`` pair a RECORD payload carries (#5475).

    The journal-first seams (``api.EventAPI``) do not hand their kind in one
    flat ``props`` dict the way the SDK doors do: they pass the RECORD they are
    about to journal, and the kind sits wherever the fold will read it —
    ``PointAdded.point.pointKind``, ``ObjectRegistered.object_kind``,
    ``EventRecorded.uses[].kind`` (which the fold turns into an ``:Object``
    stub's ``objectKind``). A gate that read only the top level would re-open
    the widening one nesting level down, so this walks the payload.

    Keys are matched against ``_KIND_PROP_SPELLINGS`` — the mined key set in
    BOTH spellings — rather than a hand-written per-record list, for the same
    reason ``_KIND_PROP_KEYS`` is mined instead of enumerated per door: a list
    goes stale, a key set cannot (it is the SAME declaration the approval set
    is mined with).

    Only STRING values are reported: a non-string cannot enter
    ``graph_kind_namespaces`` (it collects ``isinstance(val, str)`` only), so it
    names no namespace and there is nothing to refuse.

    ⚠️ FAILURE DIRECTION — REFUSE, not admit. The walk matches the MINED KEY
    NAMES wherever they appear in the record, so a record that happens to carry
    a namespaced value under one of those names for a non-kind purpose would be
    refused too. That is the correct direction for a write gate: the
    alternative (a per-record allowlist of which nesting carries a real kind) is
    a second copy of the fold's knowledge that goes stale silently, and a stale
    ALLOWLIST fails OPEN. The refusal names the approved spellings, so a writer
    that hits this can act on it.

    ONE structural exception, and it is about the REFUSAL'S TEXT, not the
    decision: a ``kind`` inside a ``uses[]`` item is reported as
    ``objectKind``, because that is the property the event fold mints it into
    (``projection/entities.py::_upsert_event`` — ``objectKind = item['kind']``).
    Reporting it as ``kind`` would deny the writer the owner ruling's third
    element on that leg: ``_KIND_GENERAL_FALLBACKS`` has no ``kind`` entry, so
    the refusal would offer no general fallback although ``other`` (the
    ``objectKind`` fallback) is exactly what the fold writes for a bare item.
    """
    out: list[tuple[str, str]] = []
    seen: set[int] = set()
    # ``(node, depth, the key this node was reached THROUGH)`` — the third field
    # exists for the ``uses[]`` leg documented above.
    stack: list[tuple[object, int, str | None]] = [(payload, 0, None)]
    while stack:
        node, depth, via = stack.pop()
        if depth > _KIND_PAYLOAD_MAX_DEPTH:
            continue
        if isinstance(node, dict):
            if id(node) in seen:  # a self-referential payload cannot loop us
                continue
            seen.add(id(node))
            for key, value in node.items():
                prop = _KIND_PROP_SPELLINGS.get(key)
                if prop is not None and isinstance(value, str):
                    # ``uses[].kind`` → the ``objectKind`` the fold mints.
                    if prop == "kind" and via == "uses":
                        prop = "objectKind"
                    out.append((prop, value))
                elif isinstance(value, (dict, list, tuple)):
                    stack.append((value, depth + 1, key))
        elif isinstance(node, (list, tuple)):
            for item in node:
                if isinstance(item, (dict, list, tuple)):
                    stack.append((item, depth + 1, via))
    return out


#: #5475: the general kind a writer can always fall back to, per kind property —
#: all CORE spellings, i.e. the anti-paralysis half of the owner's 2026-10-17
#: ruling ("an 'other' or more general kind … so we don't completely block the
#: writer in paralyzing bureaucracy"). ``objectKind``/``subjectKind`` =
#: ``other`` (the FOLD's ``ON CREATE`` default — `projection/entities.py`,
#: #9572 moved it there when the SDK/REST doors stopped fabricating it — and a
#: declared canonical object kind);
#: ``eventKind`` = ``occurrence`` and ``pointKind`` = ``statement`` (the
#: extractor's own fallbacks); ``documentKind`` has no declared general kind, so
#: it names none rather than inventing one.
_KIND_GENERAL_FALLBACKS: dict[str, str] = {
    "objectKind": "other",
    "subjectKind": "other",
    "eventKind": "occurrence",
    "pointKind": "statement",
}


def payload_names_pack(payload) -> tuple[tuple[str, str], ...]:
    """The ``(kind PROPERTY, value)`` pairs that NAME a pack — the cheap pre-check.

    The whole-graph approval read is the expensive half of the write gate
    (``graph_installed_namespaces``' COST note: 8 property scans, ~6 ms at 300
    nodes). A payload whose kind values are all bare / ``core:`` names no pack
    and has nothing to refuse, so it must not pay for that read — which is the
    overwhelming majority of journal records (every core kind, every
    ``core:Project``-spelled extraction result, every ``PointRetracted``).

    Returns the pairs rather than a bool ON PURPOSE: the caller passes them
    straight to ``refuse_unapproved_kinds_in_payload``, so the payload is WALKED
    once (the classification is re-run per pair inside
    ``unapproved_kind_refusal`` — a pure string partition plus one memoized
    catalog read, so that half is cheap; a SECOND walk is what the pair return
    exists to avoid). A separate bool pre-check would walk twice, and any future
    change to one half and not the other would silently turn the pre-check into
    a skip (the #5475 review of this diff). Empty tuple = nothing names a pack =
    no read needed.
    """
    return tuple(
        (prop, kind) for prop, kind in kind_spellings_in_payload(payload)
        if kind_named_packs(
            kind, attribute_bare=prop in _ATTRIBUTABLE_BARE_KIND_KEYS))


def refuse_unapproved_kinds_in_payload(payload, approved, *, spells=None) -> None:
    """Raise the #5475 refusal for the first kind in ``payload`` that names a
    pack this graph has not approved; return ``None`` when every spelling is
    admissible.

    ONE home for "gate a RECORD payload", shared by the seams that journal a
    record they built themselves (``api.EventAPI._emit``, the SDK's
    ``_apply_and_journal`` / ``_doc_write``, ``mining``'s own emitter) — so the
    decision, the message and the key set cannot drift between them. The SDK's
    ``_refuse_unapproved_kinds_in_props`` is the PROPS-shaped sibling (a door
    that hands its kind as a flat keyword), which mines the same key set.

    The caller passes ``approved`` because it is the caller that decides WHEN to
    pay for the read (the read happens once per call, not once per kind), and
    ``spells`` — the pairs ``payload_names_pack`` already computed — so a caller
    that did the cheap pre-check does not walk the payload twice.
    """
    if spells is None:
        spells = payload_names_pack(payload)
    for prop, kind in spells:
        exc = unapproved_kind_refusal(prop, kind, approved)
        if exc is not None:
            raise exc


def unapproved_kind_refusal(prop: str, kind,
                            approved: frozenset[str] | None):
    """The ``UnapprovedKindNamespace`` covering this write, or ``None`` (#5475).

    ONE home for the decision AND its Option-A message, so every write seam
    answers identically: the SDK doors, the hosted commit door, and the
    journal-first ``api.EventAPI`` seam. It was born in ``TortoiseSDK`` when the
    SDK was the only gated seam; a second seam that built its own message would
    be two rules with one name — the failure mode this issue is about, moved
    into the refusal text.

    Pure with respect to the graph: it decides from ``approved`` only, so a
    caller that has ALREADY read the approval set reuses the decision without a
    second whole-graph scan (the hosted commit door resolves the set for
    Layer-1 before its write phase, and a refusal raised mid-write leaves the
    commit ``partial``).
    """
    # The attribution flag is DERIVED from this module's own declaration of
    # which keys attribute a BARE value back to a pack (today: ``eventKind``),
    # never re-spelled by a caller: a second copy would stop constraining a key
    # the mining leg starts attributing — the same widening under a new name.
    pack_ns = unapproved_kind_pack(
        kind, approved, attribute_bare=prop in _ATTRIBUTABLE_BARE_KIND_KEYS)
    if pack_ns is None:
        return None
    approved_ns = ", ".join(sorted(approved or ())) or "none"
    alternatives = approved_kind_alternatives(kind, approved, prop=prop)
    # The remedy is a LIST of what the caller can do (the owner ruling's third
    # element), so the punctuation cannot drift as clauses are added.
    # ⛔ The wording ALSO has to survive the MCP layer's error scrubber
    # (``mcp_server._scrub_error``): it redacts whatever follows ``at ``/``to ``
    # -- with no word boundary, so a SUBSTRING counts (the ``at`` in
    # "th**at **pack") -- unless that token is on its prose stoplist. "What next"
    # and "to this graph" are safe now ("next"/"this" are listed); "that pack" is
    # NOT ("pack" is a plausible label and is redacted). A scrubbed remedy is the
    # one half of Option A a writer acts on, so the message says "install the
    # pack"/"for this graph"/"Next steps:". The rule is mechanical, so it is
    # PINNED: the door tests assert the raw message is a fixed point of
    # ``_scrub_error``.
    remedies = [
        "write a kind from the core vocabulary, or from a pack this graph "
        f"HAS approved ({approved_ns})",
    ]
    if alternatives:
        more = "".join(f" (or {alt!r})" for alt in alternatives[1:])
        remedies.append(
            "the same kind IS declared by an approved pack — write "
            f"{alternatives[0]!r}{more}")
    remedies.append(
        f"with user approval, add the {pack_ns!r} ontology pack for this "
        "graph (PUT /v1/graphs/{graph_id}/packs)")
    what_next = "; ".join(remedies)
    general = _KIND_GENERAL_FALLBACKS.get(prop)
    fallback = (
        f" A kind you cannot classify is never blocked: the bare general "
        f"kind {general!r} names no pack and always writes."
        if general else
        " A kind you cannot classify is never blocked: a bare "
        "(un-namespaced) kind names no pack and always writes.")
    return UnapprovedKindNamespace(
        f"refused {prop}={kind!r}: it names the ontology pack namespace "
        f"{pack_ns!r}, which this graph has not approved — the write was "
        "NOT stored. Why: kinds are namespaced by ontology pack, and this "
        "graph's approved set is mined from the kind values it already "
        "holds, so a write naming an unapproved namespace would install "
        "the pack by writing it — any caller could grant itself any "
        "pack, and the namespace/kind vocabulary would balloon until it "
        f"no longer names anything. Next steps: pick one — {what_next}. "
        f"{fallback.strip()}",
        prop=prop, kind=kind if isinstance(kind, str) else str(kind),
        namespace=pack_ns, installed=approved)
