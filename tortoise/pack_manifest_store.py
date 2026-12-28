"""Per-tenant custom pack manifests (#1935, epic #1891 slice 4).

Extends the #318 pack-isolation model with TENANT-AUTHORED manifests:
the shared catalog stays read-only for tenants; a tenant's custom packs
are stored graph-natively as ``(:PackManifest {namespace, name, version,
yaml, sha256, status, installed_at})`` nodes in the tenant's OWN graph
(``org_{org_id}`` — the LANDED isolation boundary, so cross-tenant
access is structurally impossible, same as #318).

Design (plan §4/§5, test-design #1898 surfaces 7/8):

- **Ontology-only v1**: tenant uploads reject connector/tool entrypoints —
  the only code-execution surface stays allowlisted (starter packs).
- **Reserved-namespace rejection**: a tenant manifest whose namespace is in
  the starter set → 422 (one guard mirrors the CLI scaffold guard).
- **Shared validator**: uploads run the SAME validation as the filesystem
  catalog (schema + cross-pack vs core+starter) via a temp-dir
  ``PackRegistry`` — no second validator to drift.
- **#1154 resolution (process-global singleton leak)**: the shared catalog
  stays cached-global read-only; the TENANT VIEW (catalog + tenant's
  manifests) is memoized per ``(tenant_identity, pack_config_version)``
  where the version is a hash of the tenant's ``(namespace, version,
  sha256)`` manifest tuples **plus the #2714 approval-set key** (the
  graph's ``:PackInstall`` namespaces unioned with the namespaces already
  present in its data, or ``"*"`` when there are no records) — invalidated
  on any ``:PackManifest`` write or approval-set change.
  NEVER cached globally; the cache key includes tenant identity, so
  isolation is preserved. This also avoids the #1350 perf class (per-call
  manifest re-parse on the hosted extraction hot path).
- **Idempotent additive activation**: ``PackInstall`` MERGE per
  (graph, namespace) with source='custom', serialized by the existing
  per-(graph, namespace) lock (#1307).
"""
from __future__ import annotations

import hashlib
import logging
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

import yaml

from tortoise import pack_state as _pack_state
from tortoise.pack_state import (
    _CONFIGURABLE_STATUSES,
    PACK_INSTALL_LABEL,
    _pack_install_lock,
    _resolved_graph_name,
    _target_graph,
)

log = logging.getLogger(__name__)

PACK_MANIFEST_LABEL = "PackManifest"
MAX_MANIFEST_BYTES = 64 * 1024  # 64KB cap (plan §6)

# #2029: wire cap for POST /v1/packs/manifests — 6x the yaml cap + slack.
# 6x covers the WORST legal JSON escape inflation (control chars U+0000..1F
# → \uXXXX = 6 bytes per 1-byte char; non-ASCII ≤3x; `"`/`\`/newline 2x), so
# every legal JSON encoding of any <=64KB manifest clears the wire layers
# (the exact len(manifest_yaml.encode()) check remains the authoritative
# gate). Memory bound ~397KB/request — trivial vs the 64MiB import cap.
MANIFEST_WIRE_CAP_BYTES = MAX_MANIFEST_BYTES * 6 + 4096

# Ontology-only v1: tenant uploads must not carry code entrypoints.
_ONTOLOGY_ONLY_KEYS = ("connectors", "tools")


def _tenant_fold_declarations(raw: dict) -> list[str]:
    """Kind names carrying a #2729 ``statuses``/``folds`` declaration.

    Used by the tenant policy below to REFUSE the declaration on the hosted
    (graph-native) route, whose fold index never sees it.
    """
    ont = raw.get("ontology")
    if not isinstance(ont, dict):
        return []
    found: set[object] = set()
    kind_defs = ont.get("kindDefs")
    if isinstance(kind_defs, dict):
        for k, spec in kind_defs.items():
            if isinstance(spec, dict) and ("statuses" in spec or "folds" in spec):
                found.add(k)
    concepts = ont.get("concepts")
    if concepts:
        from tortoise.pack_registry import _iter_concepts_entries

        ns = str(raw.get("namespace") or "").strip()
        for _ks, _rs, full_slug, _sc, _sr, item in _iter_concepts_entries(concepts, ns):
            bhv = item.get("behavior")
            has_fold = ("statuses" in item or "folds" in item) or (
                isinstance(bhv, dict) and ("statuses" in bhv or "folds" in bhv)
            )
            if has_fold:
                found.add(full_slug.split(":", 1)[-1])
    # `key=str`: a YAML map may carry a non-string key (`1:`), and `sorted()`
    # over a mixed key set raises `TypeError` — out of a helper that runs
    # BEFORE the shared validator, so the raise would replace its diagnostic
    # (and surface as an unhandled error on the tenant upload route). The
    # shared validator reports the offending key by name.
    return sorted(found, key=str)

# ── Tenant-view memoization (#1154 + #1350) ────────────────────────────────
# Key: (tenant_identity, pack_config_version) → compiled view. The shared
# catalog is NOT in the key (it is cached-global read-only, safe to share);
# the tenant's manifest set IS (isolation + invalidation), and so is the
# #2714 approval set (rows ∪ already-in-data; see tenant_view), which the
# reader computes BEFORE the memo lookup — so a memo hit still pays that
# reader. tenant_identity
# = the SDK's resolved graph name (org_{org_id}) — the #2031 consumer
# path derives it from the tenant-scoped SDK, never from a caller-supplied
# id (a mismatched id/identity pairing is structurally impossible).
_TENANT_VIEWS: dict[tuple[str, str], dict] = {}
_TENANT_VIEWS_GUARD = Lock()
# Monotonic bump: any :PackManifest write invalidates the tenant's entry.
_TENANT_VIEW_DIRTY: set[str] = set()
# Fleet bound (#2031 review): the memo keeps one entry per (gid, version)
# and is never evicted beyond the per-gid prune — a long-lived multi-tenant
# process would otherwise accumulate one compiled brief + manifest YAML set
# per tenant ever seen. Cap the distinct-gid count; a dropped tenant simply
# recompiles on its next capture (the dirty-set + sha256 key stay intact).
_MAX_TENANT_VIEWS = 1024


@dataclass(frozen=True)
class ManifestValidation:
    """Result of validating one uploaded manifest."""
    ok: bool
    namespace: str | None = None
    errors: list[str] = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.errors is None:
            object.__setattr__(self, "errors", [])


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


# ── Validation (shared validator — one source of truth) ────────────────────

def _safe_namespace(ns: str) -> bool:
    """The #2029 namespace charset guard, shared by every temp-dir writer."""
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", ns))


def _catalog_manifests_by_namespace() -> dict[str, Path]:
    """Shipped catalog: declared ``namespace`` → its ``manifest.yaml`` path.

    Keyed by the DECLARED namespace, not the directory name — the catalog's
    dir names are not the namespaces (``packs/project-management/`` declares
    ``namespace: pm``), so a dir-name lookup silently misses `pm` and every
    pack that depends on it. A manifest that cannot be parsed is skipped: the
    catalog's own load is the authority on its validity, and a parse failure
    here must not turn into an install-time 500.
    """
    from tortoise.pack_registry import default_packs_dir

    out: dict[str, Path] = {}
    for path in sorted(default_packs_dir().glob("*/manifest.yaml")):
        if path.parent.name.startswith(("_", ".")):
            continue
        try:
            raw = yaml.safe_load(path.read_text()) or {}
        except Exception:  # unparseable catalog entry: skip
            continue
        if isinstance(raw, dict) and isinstance(raw.get("namespace"), str):
            out.setdefault(raw["namespace"], path)
    return out


def _seed_available_packs(
    td_root: Path, new_ns: str,
    installed_manifests: Mapping[str, str] | None,
) -> None:
    """Write every pack the uploading tenant may ALREADY reference into
    ``td_root`` so the temp registry resolves cross-pack references against the
    tenant's real installed set instead of against nothing (#2781).

    Two legs, and the asymmetry is deliberate:

    * the shipped **starter catalog** (``DEFAULT_STARTER_PACKS`` ∩ the resolved
      catalog dir) — every tenant has these, by construction
      (``pack_state.ensure_tenant_packs``);
    * the tenant's **own** manifests (``installed_manifests``, read by the
      caller from the graph) — so a second custom pack can reference the first.

    NOT the whole shipped catalog: a tenant is not entitled to reference a pack
    it has not installed (#2714 — the hosted extractor's vocabulary is the
    installed set, so a reference outside it could never be built, and the
    install is refused fail-closed rather than accepted as a dead edge).

    Entries that fail the charset/containment guard are SKIPPED with a warning,
    never written: a namespace is a directory name here, and the #2029
    traversal defence is per-writer, not per-route.
    """
    from tortoise.pack_state import DEFAULT_STARTER_PACKS

    catalog = _catalog_manifests_by_namespace()
    seeded: set[str] = set()
    for ns in DEFAULT_STARTER_PACKS:
        src = catalog.get(ns)
        if ns == new_ns or src is None:
            continue
        dest = (td_root / ns).resolve()
        if not dest.is_relative_to(td_root):
            continue
        dest.mkdir(parents=True, exist_ok=True)
        dest.joinpath("manifest.yaml").write_text(src.read_text())
        seeded.add(ns)
    for ns, yaml_text in (installed_manifests or {}).items():
        if not isinstance(ns, str) or ns == new_ns or ns in seeded:
            continue
        if not _safe_namespace(ns) or not isinstance(yaml_text, str):
            log.warning(
                "tenant manifest namespace %r is not a safe identifier — not "
                "seeded into the install validator (it cannot have been "
                "stored by a successful upload)", ns)
            continue
        dest = (td_root / ns).resolve()
        if not dest.is_relative_to(td_root):
            continue
        dest.mkdir(parents=True, exist_ok=True)
        dest.joinpath("manifest.yaml").write_text(yaml_text)
        seeded.add(ns)


def validate_manifest(
    manifest_yaml: str, *,
    installed_manifests: Mapping[str, str] | None = None,
) -> ManifestValidation:
    """Validate a single uploaded manifest against the registry schema.

    Runs the SAME validation as the filesystem catalog: writes the manifest
    to a temp packs dir and loads via ``PackRegistry`` (schema + cross-pack
    refs + per-pack isolation), then applies the tenant-specific policy:
    reserved starter namespace → error; connector/tool entrypoints
    (ontology-only v1) → error; size cap enforced by the caller (413).

    #2781 — the temp registry is no longer ISOLATED. It is seeded with the
    packs the tenant can already reference (the starter catalog plus
    ``installed_manifests``; see ``_seed_available_packs``), so a manifest that
    references another INSTALLED pack resolves and installs. The install is
    still FAIL-CLOSED: a reference — or a ``depends_on`` entry — that the
    tenant's installed set cannot satisfy is refused with an error naming the
    missing pack. Before #2781 every cross-pack reference failed here, because
    the temp registry held exactly one manifest and nothing to resolve against.
    """
    if len(manifest_yaml.encode()) > MAX_MANIFEST_BYTES:
        return ManifestValidation(False, errors=["manifest exceeds 64KB"])
    try:
        raw = yaml.safe_load(manifest_yaml) or {}
    except yaml.YAMLError as e:
        return ManifestValidation(False, errors=[f"invalid YAML: {e}"])
    except RecursionError:
        # #2040 Task 4: a deeply-nested payload-controlled yaml raises
        # RecursionError (NOT a YAMLError subclass) through safe_load — catch
        # it as a clean validation failure (422-class), never a 500 post-swap.
        return ManifestValidation(False, errors=["invalid YAML: nesting too deep"])
    if not isinstance(raw, dict):
        return ManifestValidation(False, errors=["manifest must be a YAML mapping"])
    ns = str(raw.get("namespace", "")).strip()
    if not ns:
        return ManifestValidation(False, errors=["missing required field: namespace"])
    if ":" in ns:
        return ManifestValidation(False, errors=["namespace must not contain ':'"])
    # #2029 review gate (security P1): ns becomes a DIRECTORY NAME in the
    # temp registry below — a traversal namespace ("../x", "a/b", "..")
    # would mkdir/write OUTSIDE the tempdir (arbitrary file write for an
    # authenticated tenant). Charset guard is the first line; the
    # resolve()+is_relative_to containment check backstops it regardless —
    # a single regex is one bug away from admitting a `..` component (or a
    # future relaxation), so containment is defense in depth, not ceremony.
    if not _safe_namespace(ns):
        return ManifestValidation(
            False, namespace=ns,
            errors=["namespace must be a safe identifier "
                    "(letters, digits, '_', '-', '.')"])

    # Tenant policy (plan §4): reserved namespaces. The starter set is the
    # canonical collision surface (a tenant pack named `dev` would collide
    # with the starter `dev` PackInstall); ``core`` and the brief's RESERVED
    # non-kind sections (``value_extractor.RESERVED_BRIEF_KEYS`` —
    # ``memory_granularity``, ``pack_hints``, ``pack_refs``,
    # ``pack_document_kinds``) are reserved because
    # the #2031 tenant-view compile overlays tenant kinds onto
    # ``compile_value_brief``'s dicts, where a tenant ``core`` namespace would
    # shadow the canonical core vocabulary and a namespace named after a
    # reserved brief section would shadow that section's key. The tuple is
    # written out rather than imported so this module stays free of the pack
    # compile (the #4894 test pins the two lists against each other).
    from tortoise.pack_state import DEFAULT_STARTER_PACKS
    if ns in DEFAULT_STARTER_PACKS:
        return ManifestValidation(
            False, namespace=ns,
            errors=[f"namespace '{ns}' is a reserved starter pack — pick a different name"])
    # #2728: every namespace the shipped catalog declares is reserved too — a
    # tenant pack reusing one (e.g. `venture`) would split one namespace's
    # identity between the catalog's compile paths (#3419 review), not merely
    # collide with a starter record.
    from tortoise.pack_registry import shipped_catalog_namespaces
    if ns in shipped_catalog_namespaces():
        return ManifestValidation(
            False, namespace=ns,
            errors=[f"namespace '{ns}' is a reserved catalog pack — pick a different name"])
    if ns in ("core", "memory_granularity", "pack_hints", "pack_refs",
              "pack_document_kinds"):
        return ManifestValidation(
            False, namespace=ns,
            errors=[f"namespace '{ns}' is a reserved namespace — pick a different name"])

    # Ontology-only v1: reject connector/tool entrypoints (code surfaces).
    for key in _ONTOLOGY_ONLY_KEYS:
        if raw.get(key):
            return ManifestValidation(
                False, namespace=ns,
                errors=[f"connector/tool entrypoints are not allowed on tenant "
                        f"packs (ontology-only v1) — remove '{key}'"])

    # #2729 review P2 — the per-kind status fold is a CATALOG-only surface.
    # `status_folds.build_status_fold_index` compiles from `PackRegistry.packs`
    # (the filesystem catalog). A hosted manifest is graph-native: this module
    # stores it as a `:PackManifest` and `value_extractor.compile_value_brief(
    # tenant_manifests=...)` compiles it per graph. It never enters a
    # `PackRegistry`, so a fold declared here would install, mint its kinds,
    # and then be completely INERT — no fold fires and `status_fold_unapplied`
    # is unreachable (it only reports folds present in the index). That is the
    # silent no-op `validate_status_decl` refuses for the core-kind case, and
    # acceptance is the signal the declaration will work. Refuse it on THIS
    # route with the limitation named, so a pack author is told rather than
    # left with a pack that validates and never folds.
    # #12060 guards — INERT ON THIS ROUTE, so they do not install (`statuses`/
    # `folds` above is the same reasoning, and the same function). The write door
    # runs `kind_guards.resolve(...)` with NO pack confusions, so the table it
    # consults is `CORE_CONFUSIONS + _catalog_pack_guards()`, and the latter reads
    # `domain_loader._get_registry()` — the process FILESYSTEM catalog. A hosted
    # manifest lives as a `:PackManifest` in the tenant graph and never enters
    # that registry, so a guard declared here is compiled by nothing at write
    # time: measured (round-8 review P1) `resolve("w-12", "object", None,
    # installed={"acme"})` ACCEPTED the write with the tenant guard absent from
    # the table, and forcing it in made every own-namespace target skip
    # `no-usable-home` because tenant kinds never enter `kind_index_sections()`.
    # Acceptance is the signal the declaration will work, so refuse it here and
    # name the limitation rather than ship a guard that cannot fire.
    #
    # ⛔ THIS READ MUST NOT RAISE, AND THE SHAPE IS **NOT** CHECKED HERE.
    # (round-9 review P2 measured the RAISE: `ontology:` null / `core` / `[1,2]`
    # became an unhandled `AttributeError` out of a bare `.get(...)`, i.e. a 500
    # on the REST pre-check, which `hosted_api` calls with no try.)
    # (round-13 review P3): this route refused those shapes with its own wording
    # while `PackRegistry._validate` — the shared validator both surfaces use —
    # still answered some of them with a raw `AttributeError` string, which is two
    # owners of one rule and, measured, a divergence (`ontology.extraction` was
    # refused here and accepted there). The registry now names the field, so this
    # route inherits the message through `reg.errors[ns]` below.
    _ont = raw.get("ontology")
    if isinstance(_ont, dict) and _ont.get("guards"):
        return ManifestValidation(
            False, namespace=ns,
            errors=["ontology.guards is not supported on a hosted (graph-native) "
                    "tenant pack — the write-time guard table is compiled from "
                    "the process filesystem catalog, which a tenant manifest "
                    "never enters, so the guard would install and then be "
                    "completely INERT. Install the pack self-hosted under "
                    "TORTOISE_PACKS_DIR (where `tortoise pack validate` also "
                    "gates it), or drop the guards block "
                    "(tortoise#12060 hosted wiring is tracked separately)"])
    _fold_decls = _tenant_fold_declarations(raw)
    if _fold_decls:
        return ManifestValidation(
            False, namespace=ns,
            errors=[
                f"kindDefs '{k}': 'statuses'/'folds' is not supported on a "
                f"hosted (graph-native) tenant pack — the fold index is "
                f"compiled from the process filesystem catalog, which a "
                f"tenant manifest never enters, so the declaration would "
                f"install and then be inert. Remove 'statuses'/'folds' from "
                f"this kind, or install the pack self-hosted under "
                f"TORTOISE_PACKS_DIR"
                for k in _fold_decls])
    # Shared validator via temp-dir registry (schema + cross-pack).
    with tempfile.TemporaryDirectory(prefix="tortoise-manifest-") as td:
        td_root = Path(td).resolve()
        # #2781: seed the packs the tenant can already reference BEFORE the new
        # manifest, so a reference to an installed pack RESOLVES here. The new
        # manifest wins any namespace collision (it is written last).
        _seed_available_packs(td_root, ns, installed_manifests)
        pack_dir = (td_root / ns).resolve()
        if not pack_dir.is_relative_to(td_root):
            return ManifestValidation(False, namespace=ns,
                                      errors=["invalid namespace path"])
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / "manifest.yaml").write_text(manifest_yaml)
        from tortoise.pack_registry import PackRegistry
        reg = PackRegistry(Path(td))
        reg.load_all()
        if ns in reg.errors:
            return ManifestValidation(False, namespace=ns, errors=reg.errors[ns])
        if ns not in reg.packs:
            return ManifestValidation(False, namespace=ns,
                                      errors=["manifest failed to register"])
        # #2781 FAIL-CLOSED: an unresolved reference (or a declared dependency
        # outside the installed set) refuses the INSTALL, naming the pack. The
        # self-hosted registry load deliberately does not fail closed here — it
        # keeps such a pack loaded and reports it — because availability of the
        # catalog and admissibility of an install are different questions.
        unresolved = reg.unresolved_refs.get(ns) or []
        if unresolved:
            return ManifestValidation(
                False, namespace=ns,
                errors=[f"cannot install — {m}" for m in unresolved])
    return ManifestValidation(True, namespace=ns)


# ── Storage (graph-native :PackManifest in the tenant graph) ───────────────

def validate_manifest_for_tenant(
    sdk, manifest_yaml: str, *,
    extra_manifests: Mapping[str, str] | None = None,
) -> ManifestValidation:
    """``validate_manifest`` with the tenant's OWN installed manifests seeded.

    The single entry point for every install route (the REST upload pre-check,
    the MCP tool and the import/restore path via ``upsert_tenant_manifest``)
    so the tenant-visible installed set cannot diverge between the routes: a
    pre-check and an install that disagree on what the new manifest may
    reference turns one of them into a no-op gate. Reads the tenant's
    ``:PackManifest`` YAMLs (one query) and delegates — no second validator, no
    parallel copy.

    ``extra_manifests`` are packs available to THIS validation but not yet in
    the graph — the import path's siblings, which the restore installs as a
    set. They WIN over the graph read for a shared namespace (the incoming
    set is the authoritative one for the artifact being validated).
    """
    available = dict(_get_tenant_manifest_yamls(sdk))
    available.update(extra_manifests or {})
    return validate_manifest(manifest_yaml, installed_manifests=available)


def _seed_tenant_manifest_skos(
    sdk,
    manifest_data: Mapping[str, Any],
    *,
    record_conn: Any | None = None,
    record_tenant: tuple[str, str] | None = None,
    available_manifests: Mapping[str, str] | None = None,
) -> None:
    """Best-effort SKOS Concept seeding for a just-installed tenant manifest (#16502).

    Seeds the custom manifest's concepts/links into BOTH the FalkorDB hot cache
    (after core schemes are ensured) and the Postgres record (after core schemes
    are ensured, with ``HAS_KIND``/``HAS_GENRE`` backfilled).  Graph and
    writer-owned Postgres failures are logged, never raised: the manifest
    install itself has already landed.  A CALLER-owned ``record_conn`` seeding
    failure DOES propagate, because the caller's transaction may now be aborted
    and must not mistake that for a successful seed (#16537).
    """
    import contextlib

    proj = None
    try:
        proj = sdk._get_proj()
    except Exception as exc:  # noqa: BLE001, RUF100
        log.warning("pack manifest %s: graph projection unavailable for SKOS "
                    "seeding (%s)", manifest_data.get("namespace"), exc)
    if proj is not None:
        try:
            from tortoise.projection import _live_write_scope
            from tortoise.skos_type_seeder import (
                ensure_graph_type_schemes_seeded,
                seed_custom_manifest_to_store,
            )

            with _live_write_scope("pack_manifest_seed"):
                ensure_graph_type_schemes_seeded(proj)
            seed_custom_manifest_to_store(
                manifest_data, projection=proj,
                available_manifests=available_manifests,
            )
        except Exception as exc:  # noqa: BLE001, RUF100
            log.warning(
                "pack manifest %s: FalkorDB SKOS seeding did not run (%s: %s) "
                "— the manifest is installed; re-upload or restore the pack to retry",
                manifest_data.get("namespace"), type(exc).__name__, exc,
            )

    scope = record_tenant
    if scope is None:
        try:
            scope_fn = getattr(sdk, "_pg_record_scope", None)
            if callable(scope_fn):
                scope = scope_fn()
        except Exception:  # noqa: BLE001, RUF100
            scope = None
    # Only fall back to a carried `sdk._record_tenant` when the caller
    # explicitly handed in `record_conn`: when both `record_conn` and
    # `record_tenant` are omitted, `sdk._pg_record_scope()` is the single
    # authority so an unarmed SDK (`TORTOISE_RECORD_DSN` unset) exits cleanly
    # without opening Postgres or logging spurious warnings.
    if scope is None and record_conn is not None:
        try:
            carried = getattr(sdk, "_record_tenant", None)
            if (isinstance(carried, tuple) and len(carried) == 2
                    and all(isinstance(x, str) and x for x in carried)):
                scope = (carried[0], carried[1])
        except Exception:  # noqa: BLE001, RUF100
            scope = None

    if (isinstance(scope, (tuple, list)) and len(scope) == 2
            and isinstance(scope[0], str) and isinstance(scope[1], str)
            and scope[0] and scope[1]):
        org_id, graph_id = scope[0], scope[1]
    else:
        try:
            from tortoise import record_writer

            armed = record_writer.record_dsn() is not None
        except Exception as exc:  # noqa: BLE001, RUF100
            log.warning(
                "pack manifest %s: Postgres SKOS seeding skipped — the record "
                "DSN is malformed/refused (%s: %s)",
                manifest_data.get("namespace"), type(exc).__name__, exc,
            )
            return
        if armed:
            log.warning(
                "pack manifest %s: Postgres SKOS seeding skipped — no record "
                "tenant (org_id/graph_id) was resolved for this route",
                manifest_data.get("namespace"),
            )
        return

    def _apply_record(conn: Any, *, owns_conn: bool) -> None:
        from tortoise.skos_type_seeder import (
            _SeedConnectionUnsupported,
            ensure_record_type_schemes_seeded,
            mark_record_type_schemes_seeded,
            seed_custom_manifest_to_store,
        )

        cache_key = "pack_manifest"
        try:
            from tortoise import record_writer

            cache_key = record_writer.record_dsn() or cache_key
        except Exception:  # noqa: BLE001, RUF100
            pass
        core_seeded_ok = False
        try:
            try:
                ensure_record_type_schemes_seeded(
                    conn, org_id=org_id, graph_id=graph_id,
                    cache_key=cache_key, defer_mark=True,
                )
                core_seeded_ok = True
            except _SeedConnectionUnsupported as seed_exc:
                # A test double is not a driver; core seeding is skipped, but
                # the manifest's own seeding below is still attempted (and is
                # itself idempotent). `core_seeded_ok` stays False so the
                # tenant is NEVER marked seeded when core seeding failed.
                log.warning(
                    "pack manifest %s: core SKOS seeding did not run for %s/%s "
                    "(%s: %s)",
                    manifest_data.get("namespace"), org_id, graph_id,
                    type(seed_exc).__name__, seed_exc,
                )
            except Exception:
                # A real core-seed failure may have aborted the transaction.
                # The outer except rolls back an OWNED connection; a
                # caller-owned transaction is left to the caller, and the
                # error propagates so the caller knows it is aborted rather
                # than getting a success that fails on its next statement
                # (25P02).
                raise
            seed_custom_manifest_to_store(
                manifest_data, record_conn=conn, org_id=org_id,
                graph_id=graph_id, backfill_relations=True,
                available_manifests=available_manifests,
            )
            if owns_conn:
                conn.commit()
        except Exception:
            if owns_conn:
                with contextlib.suppress(Exception):
                    conn.rollback()
            raise
        else:
            if owns_conn and core_seeded_ok:
                with contextlib.suppress(Exception):
                    mark_record_type_schemes_seeded(
                        org_id=org_id, graph_id=graph_id, cache_key=cache_key,
                    )

    if record_conn is not None:
        # Caller-owned transaction: NEVER commit/rollback/mark, and propagate a
        # seeding error so the caller does not mistake an aborted transaction
        # for a successful seed (#16537 round-3 P2).
        _apply_record(record_conn, owns_conn=False)
        return
    opener = getattr(sdk, "_open_pg_record", None)
    if not callable(opener):
        return
    try:
        with opener() as conn:
            _apply_record(conn, owns_conn=True)
    except Exception as exc:  # noqa: BLE001, RUF100
        log.warning(
            "pack manifest %s: Postgres SKOS seeding did not run (%s: %s) "
            "— the manifest is installed; re-upload or restore the pack to retry",
            manifest_data.get("namespace"), type(exc).__name__, exc,
        )


def upsert_tenant_manifest(
    sdk, manifest_yaml: str, *,
    extra_manifests: Mapping[str, str] | None = None,
    status: str = "active",
    record_conn: Any | None = None,
    record_tenant: tuple[str, str] | None = None,
) -> dict:
    """Validate + store a tenant manifest and record its activation state.

    Returns the record.

    Raises ValueError on validation failure (caller maps to 422) — the
    graph is never touched on a failed validation.  With a caller-owned
    ``record_conn``, a SKOS seeding error propagates AFTER the graph writes
    have landed (the caller's transaction may be aborted); writer-owned and
    graph seeding failures are only logged.

    ``status`` (#1936) is the ``:PackInstall`` activation state to write, and
    defaults to ``active`` — the upload/provision routes' behaviour, unchanged.
    The import/restore path passes the artifact's own state so a tenant who had
    switched a custom pack OFF gets it back off: hard-coding ``active`` made
    every restore silently re-activate the whole custom vocabulary (the
    widening class #8648 fixed on the seed side). Restricted to the settable
    vocabulary — ``removed`` is a tombstone expressed by omission, never a
    status a writer accepts.
    """
    if not isinstance(status, str) or status not in _CONFIGURABLE_STATUSES:
        raise ValueError(
            f"invalid pack status {status!r} (expected one of "
            f"{sorted(_CONFIGURABLE_STATUSES)})")
    result = validate_manifest_for_tenant(
        sdk, manifest_yaml, extra_manifests=extra_manifests)
    if not result.ok:
        raise ValueError("; ".join(result.errors or ["invalid manifest"]))
    ns = result.namespace
    assert ns is not None
    raw = yaml.safe_load(manifest_yaml)
    # Other installed tenant manifests + this import's siblings are link
    # targets for the custom manifest's SKOS edges; exclude this namespace so
    # it is compiled fresh below.
    available_manifests = dict(_get_tenant_manifest_yamls(sdk))
    available_manifests.update(extra_manifests or {})
    available_manifests.pop(ns, None)
    g = _target_graph(sdk, None)
    lock_graph = _resolved_graph_name(sdk, None)
    sha = _sha256(manifest_yaml)
    now = _now()
    with _pack_install_lock(lock_graph, ns):
        g.query(
            f"MERGE (m:{PACK_MANIFEST_LABEL} {{namespace: $ns}}) "
            "SET m.name = $name, m.version = $version, m.yaml = $yaml, "
            "    m.sha256 = $sha, m.status = 'active', m.installed_at = $now",
            params={
                "ns": ns,
                "name": raw.get("name", ns),
                "version": str(raw.get("version", "0.1.0")),
                "yaml": manifest_yaml,
                "sha": sha,
                "now": now,
            },
        )
        # Activate (PackInstall source='custom') — idempotent additive MERGE.
        # The manifest node itself stays status='active': it records that the
        # manifest is INSTALLED, while :PackInstall carries the activation
        # state (the same split set_graph_packs relies on).
        g.query(
            f"MERGE (p:{PACK_INSTALL_LABEL} {{namespace: $ns}}) "
            "SET p.version = $version, p.status = $status, "
            "    p.source = 'custom', p.installed_at = coalesce(p.installed_at, $now)",
            params={"ns": ns, "version": str(raw.get("version", "0.1.0")),
                    "status": status, "now": now},
        )
    # Invalidate the tenant-view memo (#1154/#1350).
    with _TENANT_VIEWS_GUARD:
        _TENANT_VIEW_DIRTY.add(_graph_identity(sdk))
    # #16502: seed the custom manifest's SKOS Concepts/links into both stores
    # so a custom pack kind's HAS_KIND edge is never silently dropped in
    # Postgres and the graph cache resolves the custom vocabulary immediately.
    _seed_tenant_manifest_skos(
        sdk, raw, record_conn=record_conn, record_tenant=record_tenant,
        available_manifests=available_manifests,
    )
    return {"namespace": ns, "version": str(raw.get("version", "0.1.0")),
            "status": status, "source": "custom"}


def _graph_identity(sdk) -> str:
    """Physical graph identity for the tenant-view cache key.

    #2031 review fix: ``_resolved_graph_name`` takes ``(sdk, graph_name)`` —
    passing ``None`` resolves the SDK's namespace-scoped graph name (e.g.
    ``org_org-xxx``). The pre-#2031 one-arg call TypeError'd into the
    catch-all, collapsing EVERY tenant's key to "default" (one shared memo
    entry + one global dirty flag) — activated once tenant_view gained its
    first real consumer on the hosted capture hot path. The fallback is
    logged (never silent): if graph resolution ever fails again, the
    collapse is visible in the logs rather than quietly reinstated."""
    try:
        return _resolved_graph_name(sdk, None)
    except Exception as e:  # noqa: BLE001, RUF100
        log.warning("tenant-view graph identity resolution failed — "
                    "falling back to 'default' (cross-tenant memo key "
                    "collapse risk): %s", e)
        return "default"


def get_tenant_manifests(sdk) -> list[dict]:
    """Read the tenant's :PackManifest nodes (namespace/name/version/status/
    sha256). sha256 is the manifest content fingerprint — the #1935
    version-hash omits it and #2031 adds it to the tenant-view cache key
    (the cross-process staleness signal; the dirty-set is process-local)."""
    g = _target_graph(sdk, None)
    rows = g.query(
        f"MATCH (m:{PACK_MANIFEST_LABEL}) "
        "RETURN m.namespace, m.name, m.version, m.status, m.sha256 "
        "ORDER BY m.namespace",
    ).result_set
    return [{"namespace": r[0], "name": r[1], "version": r[2], "status": r[3],
             "sha256": r[4]}
            for r in rows]


def _get_tenant_manifest_yamls(sdk) -> dict[str, str]:
    """namespace → full manifest YAML text for every :PackManifest node
    (the #2031 consumer-path vocab source — fed through
    ``compile_value_brief(tenant_manifests=...)``, never a parallel compile)."""
    g = _target_graph(sdk, None)
    rows = g.query(
        f"MATCH (m:{PACK_MANIFEST_LABEL}) RETURN m.namespace, m.yaml "
        "ORDER BY m.namespace",
    ).result_set
    return {r[0]: r[1] for r in rows if r[0] and r[1]}


def delete_tenant_manifest(sdk, namespace: str) -> bool:
    """Remove a tenant manifest + its activation (additive-reverse, explicit)."""
    g = _target_graph(sdk, None)
    lock_graph = _resolved_graph_name(sdk, None)
    with _pack_install_lock(lock_graph, namespace):
        g.query(f"MATCH (m:{PACK_MANIFEST_LABEL} {{namespace: $ns}}) DELETE m",
                params={"ns": namespace})
        g.query(f"MATCH (p:{PACK_INSTALL_LABEL} "
                "{namespace: $ns, source: 'custom'}) "
                "SET p.status = 'removed'", params={"ns": namespace})
    with _TENANT_VIEWS_GUARD:
        _TENANT_VIEW_DIRTY.add(_graph_identity(sdk))
    return True


# ── Tenant-view compile (#1154/#1350) ──────────────────────────────────────

def tenant_view(sdk) -> dict:
    """The tenant's pack view: shared catalog + tenant manifests, memoized.

    Cache key: ``(graph_identity, pack_config_version)`` — a TWO-tuple; the
    approval set is folded INTO ``version``. The version is a hash of the
    tenant's ``(namespace, version, sha256)`` manifest tuples AND the
    approval-set key (``repr(sorted(...))`` of the graph's ``:PackInstall``
    namespaces unioned with the namespaces already present in its data, or
    ``"*"`` when there are no records). sha256 is
    in the key since #2031 — the view is the hosted extraction vocabulary
    source, and the hash is the only cross-process staleness signal; the
    dirty-set is process-local. Invalidated by any :PackManifest write
    (dirty-set). The shared catalog is read from the global registry
    (read-only, safe to share — #1154).

    The tenant identity is the SDK's resolved graph name — callers must
    pass the tenant-scoped SDK (``_make_sdk(namespace=org_id)``); there is
    no separate identity argument to mismatch (#2031 review: the pre-#2031
    ``org_id`` parameter was dead — every caller could pair any id with
    any sdk).

    #2031 consumer wiring: the memoized view now also carries the manifest
    YAMLs (``yaml``) and the COMPILED value brief (``brief`` — shared
    catalog + this tenant's manifests, via ``compile_value_brief`` per the
    epic plan §4 "no parallel compile path"). ``build_master_list`` reads
    the brief on the hosted path, so the COMPILE happens once per
    ``(graph_identity, pack_config_version)`` — the key that carries the
    approval set inside its version. ⚠️ The #1350
    perf guard no longer covers the whole call: the approval-set leg is
    computed BEFORE the memo lookup, and on a graph that HAS
    ``:PackInstall`` records that is the record read plus one whole-graph
    kind scan per property (8), paid again on every memo hit. A graph with
    NO records returns ``None`` after the single record read, so the
    union-fallback path — every pre-#318 graph, the class indicator 3
    protects — pays no scans. An index on the kind properties, or a
    data-version signal in the key, is the optimization.

    #2714 layer 1: the brief is narrowed to the graph's INSTALLED pack set
    (``installed_namespaces`` on the returned view holds what was used;
    ``None`` = no ``:PackInstall`` records, catalog union). Because
    ``build_master_list(sdk)`` renders its ``pack_kinds`` from
    ``view["brief"]``, narrowing the brief narrows the extractor prompt —
    without editing ``extractor_v2.py`` (owned by lane L3, #5095). The
    approval set is part of the memo key, so a NEW namespace appearing in
    the graph's data recompiles. (An UNINSTALL recompiles because the
    ``:PackManifest`` tuple changes, not because of the approval set alone:
    ``delete_tenant_manifest`` flips the record to ``status='removed'``,
    which this resolver deliberately KEEPS in the set.)
    """
    gid = _graph_identity(sdk)
    manifests = get_tenant_manifests(sdk)
    # #2714 layer 1 (APPROVAL): the graph's installed pack set gates the
    # compile. ``None`` ⇒ the graph has NO :PackInstall records ⇒ the catalog
    # union (back-compat, indicator 3 — every pre-#318 graph).
    #
    # The FULL approval set (records ∪ namespaces already present in the
    # data) is part of the memo key, not just the records. A memoized value
    # must be a function of its key; a data union excluded from the key would
    # let the key stay put while the value should change — an imported or
    # restored graph, or (until #5163 lands) a commit through a write door
    # that does not yet consult the gate. Keying on it removes that staleness
    # by construction. Cost: the union runs one whole-graph kind scan
    # (measured ~6 ms at 300 nodes); an index on the kind properties, or a
    # cheap data-version signal, is the optimization — correctness first.
    installed = _pack_state.graph_installed_namespaces(sdk)
    # repr(sorted(...)) is INJECTIVE over the namespace set; a comma-joined
    # string is not (a namespace may contain ',', and the data leg derives
    # namespaces without charset-validating them), and "value is a function
    # of its key" is the property that keeps this memo from serving a stale
    # approval set.
    _installed_key = "*" if installed is None else repr(sorted(installed))
    version = hashlib.sha1(
        repr([*sorted((m["namespace"], m["version"], m["sha256"])
                      for m in manifests), _installed_key]).encode()
    ).hexdigest()[:12]
    key = (gid, version)
    with _TENANT_VIEWS_GUARD:
        if key in _TENANT_VIEWS and gid not in _TENANT_VIEW_DIRTY:
            return _TENANT_VIEWS[key]
    # Compile: shared catalog summaries + tenant manifests + the value brief.
    from tortoise.domain_loader import _get_registry
    reg = _get_registry()
    catalog = reg.pack_summaries() if reg is not None else {}
    yamls = _get_tenant_manifest_yamls(sdk)
    from tortoise.value_extractor import compile_value_brief
    brief = compile_value_brief(tenant_manifests=yamls,
                               installed_namespaces=installed)
    view = {"catalog": catalog, "tenant": manifests, "yaml": yamls,
            "brief": brief, "installed_namespaces": installed}
    with _TENANT_VIEWS_GUARD:
        _TENANT_VIEW_DIRTY.discard(gid)
        # #2031 review fix: evict this tenant's prior (gid, version) entries
        # on insert — the sha256-in-key change makes every content revision a
        # NEW key, so without eviction a churn-heavy tenant accumulates one
        # compiled brief + YAML set per revision forever. The versioned key
        # only needs the CURRENT entry for the dirty-set to work.
        for old_key in [k for k in _TENANT_VIEWS if k[0] == gid]:
            del _TENANT_VIEWS[old_key]
        _TENANT_VIEWS[key] = view
        # Fleet bound (#2031 review): evict oldest gids past the cap (dict
        # insertion order = recency) and drop their dirty flags (a stale
        # dirty flag only forces a recompile, but the set should stay
        # bounded with the memo). pop() returns the VALUE — extract the gid
        # from the KEY tuple before deleting.
        while len(_TENANT_VIEWS) > _MAX_TENANT_VIEWS:
            evicted_key = next(iter(_TENANT_VIEWS))
            _TENANT_VIEW_DIRTY.discard(evicted_key[0])
            del _TENANT_VIEWS[evicted_key]
    return view
