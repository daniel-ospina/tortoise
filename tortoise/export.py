"""Self-serve graph export — ``tortoise export`` (#1388, epic #1230 Task 1).

Wraps the production-verified logical dump engine (``hosted_backup.dump_graph``,
``tortoise-logical-dump-v1``) in a versioned, encrypted artifact envelope
(``tortoise-export-v1``). Encrypt-by-default: AES-256-GCM via the backup
engine; the artifact key is caller-supplied (``TORTOISE_BACKUP_KEY``) or a
fresh ephemeral key printed once on stdout at export time (never written to
disk — the artifact itself never carries key material, only its fingerprint).

Artifact (single JSON document):
    clear header (ZERO graph content):
        format, artifact_version, encrypted, algorithm, key_fingerprint,
        exporter_version, exported_at, source_surface, blob_sha256
    blob_b64: base64 of AES-256-GCM(canonical JSON of the inner envelope)

Inner envelope (encrypted)::
    {format: "tortoise-export-v1", payload_sha256, payload: {logical dump verbatim}}

Integrity is a two-link chain:
    blob_sha256    (clear header)      = sha256 of the encrypted blob
                                         — verifiable PRE-decrypt (tamper/truncate)
    payload_sha256 (inside, encrypted) = sha256 of the canonical plaintext dump
                                         — verifiable POST-decrypt

Canonical serialization is byte-stable: ``json.dumps(sort_keys=True,
separators=(",", ":"))`` — the frozen contract the hosted import side (#1389)
builds against.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from collections.abc import Collection, Mapping
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tortoise.hosted_backup import DUMP_FORMAT, decrypt_backup, dump_graph, encrypt_backup

EXPORT_FORMAT = "tortoise-export-v1"
ARTIFACT_VERSION = 1
EXPORTER_VERSION = "1.0.0"
ALGORITHM = "AES-256-GCM"
KEY_FINGERPRINT_HEX = 8  # sha256 prefix length in hex chars (clear-header identity)
_EPHEMERAL_KEY_BYTES = 32  # AES-256
PORTABLE_EXPORT_FORMATS = ("tortoise", "jsonld", "turtle")
_PORTABLE_PAYLOAD_FORMATS = {
    "jsonld": "tortoise-portable-jsonld-v1",
    "turtle": "tortoise-portable-turtle-v1",
}

# Clear-header keys that MUST contain zero graph content (asserted in tests).
HEADER_KEYS = (
    "format",
    "artifact_version",
    "encrypted",
    "algorithm",
    "key_fingerprint",
    "exporter_version",
    "exported_at",
    "source_surface",
    "blob_sha256",
)


class ExportError(RuntimeError):
    """Artifact envelope error — malformed, tampered, or wrong artifact key."""


# ── canonical serialization ──────────────────────────────────────────────────


def _importable_pack_status(status: str | None) -> str:
    """#1936: clamp an exported status to the set the IMPORTER accepts.

    The exporter used to write ``:PackInstall.status`` verbatim while the
    importer's shape gate accepts only ``active`` | ``disabled`` | ``removed``
    — so a graph holding any other value produced an artifact its own importer
    rejected pre-restore, and an artifact is sha-pinned and usually the only
    surviving copy of a graph that is gone. "Export your graph, restore it"
    has to be total.

    No in-product writer can produce an out-of-vocabulary status (``pack_state``
    and ``pack_manifest_store`` both validate), so this is a residual against
    an out-of-band graph write — which is exactly the case a restore exists
    for.

    A non-empty unknown status clamps to ``disabled``: it never WIDENS a
    tenant's vocabulary on restore, and it agrees with the ``activated``
    boolean emitted beside it, which is ``(status or "active") == "active"``
    — False for any such value. A FALSY status (absent, ``None``, ``""``)
    clamps to ``active`` for the same reason: it is what ``activated``
    already says, and it is how ``pack_state`` itself normalises a missing
    status (``status or PACK_STATUS_ACTIVE``).
    """
    if status in ("active", "disabled", "removed"):
        return status
    return "disabled" if status else "active"


def collect_pack_config(proj) -> dict:
    """#1936: the pack-config block carried INSIDE the encrypted payload.

    Reads the graph's ``PackInstall`` activation records (namespace, version,
    source, status) plus the ``:PackManifest`` nodes' YAML (custom packs only —
    starter packs live in the shared catalog, yaml=null). Shape (v1):
    ``{schema_version: 1, packs: [{namespace, version, activated, status,
    yaml}]}`` — ``activated`` mirrors the record's status/active, ``status``
    carries the FULL activation state (``active`` | ``disabled`` |
    ``removed``), ``yaml`` is the custom manifest text or null for starter
    packs.

    ``selection`` (#2728) carries the graph's ``:PackSelection`` marker —
    ``{revision, configured_at, updated_by}`` or null when the graph was never
    configured — so a restore into a store that does not carry the graph's
    config nodes (the record-first export) still preserves a deliberate pack
    set, including an explicit EMPTY one.

    ``status`` is what makes restore parity (#1936 indicator 2) expressible:
    ``activated`` alone collapses ``disabled`` and ``removed`` into one
    boolean, so an importer could not tell "the tenant switched this pack
    off" (carry it, write ``disabled``) from "the tenant removed this pack".

    ⛔ A REMOVED PACK STILL CARRIES ITS MANIFEST, and the docs elsewhere say so:
    a live graph removes through ``pack_state.set_graph_packs``, which only sets
    ``:PackInstall.status='removed'`` and KEEPS the ``:PackManifest`` — so a real
    export is ``status: removed`` WITH ``yaml``. The ``yaml: null`` removal shape
    comes from the caller-less ``delete_tenant_manifest``. Either way the entry
    must be SKIPPED on import: never re-installed ``active`` (the tombstone-
    erasing widening this PR fixes, which is what the with-yaml shape did before
    it), and never failed as an unknown starter (all the ``yaml: null`` shape
    could raise). Additive within v1: the shape validator leaves unknown keys
    unconstrained, so a pre-``status`` importer ignores it.
    """
    records = []
    selection = None
    try:
        rows = proj.g.query(
            "MATCH (p:PackInstall) RETURN p.namespace, p.version, "
            "p.source, p.status ORDER BY p.namespace"
        ).result_set
        for ns, version, source, status in rows:
            yaml_text = None
            if source == "custom":
                mrows = proj.g.query(
                    "MATCH (m:PackManifest {namespace: $ns}) RETURN m.yaml",
                    params={"ns": ns},
                ).result_set
                yaml_text = mrows[0][0] if mrows else None
            records.append({
                "namespace": ns,
                "version": version or "0.1.0",
                "activated": (status or "active") == "active",
                "status": _importable_pack_status(status),
                "yaml": yaml_text,
            })
        # #2728: the :PackSelection marker — presence makes an explicit set
        # (including an EMPTY one) distinguishable from "never configured".
        # Additive within schema_version 1, like `status` (#1936).
        srows = proj.g.query(
            "MATCH (s:PackSelection) "
            "RETURN s.revision, s.configured_at, s.updated_by LIMIT 1"
        ).result_set
        if srows:
            _rev, _cfg, _by = srows[0]
            try:
                _rev_int = int(_rev or 0)
            except (TypeError, ValueError):
                _rev_int = 0
            selection = {
                "revision": _rev_int,
                "configured_at": _cfg if isinstance(_cfg, str) else None,
                "updated_by": _by if isinstance(_by, str) else None,
            }
    except Exception:
        # failure must not fail the export (the graph dump is the payload).
        return {"schema_version": 1, "packs": [], "selection": None}
    return {"schema_version": 1, "packs": records, "selection": selection}


def _json_scalar_default(value: Any) -> Any:
    """Canonical-JSON fallback for the RECORD's own column types.

    ⛔ psycopg2 returns `timestamptz` as a `datetime`, and the record reader places
    those columns straight into node props — so `json.dumps` raised
    `TypeError: Object of type datetime is not JSON serializable` and the CLI's
    DEFAULT `--format tortoise` record export produced no artifact at all (review
    P1). The sqlite-shaped test doubles store TEXT, which is why the suite never
    saw it. Decimals and bytes get the same treatment for the same reason.
    """
    import datetime as _dt
    from decimal import Decimal as _Decimal

    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, _Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def canonical_json_bytes(payload: dict) -> bytes:
    """Byte-stable canonical serialization (frozen design decision #4).

    ⛔ `default=` is a TYPE adapter only: `sort_keys` + the separators still decide
    every byte, so the same payload still serializes identically on every run.
    """
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=_json_scalar_default
    ).encode("utf-8")


def key_fingerprint(key: bytes) -> str:
    """8-hex-char sha256 prefix of the artifact key (clear-header identity)."""
    return hashlib.sha256(key).hexdigest()[:KEY_FINGERPRINT_HEX]


def resolve_export_key(env_key: str | None) -> tuple[bytes, bool]:
    """Resolve the artifact key.

    Returns (key, ephemeral). ``TORTOISE_BACKUP_KEY`` (base64 32 bytes, same
    validation as the backup engine) wins when set; otherwise a fresh 32-byte
    key is generated. The ephemeral key must be printed to stdout exactly once
    by the caller and never persisted.
    """
    if env_key:
        from tortoise.hosted_backup import _get_backup_key
        return _get_backup_key(), False
    return secrets.token_bytes(_EPHEMERAL_KEY_BYTES), True


# ── envelope build ───────────────────────────────────────────────────────────


def build_inner_envelope(dump: dict) -> dict:
    """Inner (encrypted) envelope: the logical dump + payload_sha256 link."""
    payload_sha256 = hashlib.sha256(canonical_json_bytes(dump)).hexdigest()
    return {
        "format": EXPORT_FORMAT,
        "payload_sha256": payload_sha256,
        "payload": dump,
    }


def build_artifact(
    dump: dict,
    key: bytes | None = None,
    *,
    source_surface: str = "selfhost",
    encrypted: bool = True,
    exported_at: str | None = None,
) -> dict:
    """Build a full ``tortoise-export-v1`` artifact dict from a logical dump.

    ``key`` is required when ``encrypted``. The clear header carries zero
    graph content; only the (encrypted) blob carries nodes/edges/props.
    """
    inner = build_inner_envelope(dump)
    if encrypted:
        blob = encrypt_backup(canonical_json_bytes(inner), key=key)
    else:
        blob = canonical_json_bytes(inner)
    return {
        "format": EXPORT_FORMAT,
        "artifact_version": ARTIFACT_VERSION,
        "encrypted": encrypted,
        "algorithm": ALGORITHM if encrypted else None,
        "key_fingerprint": key_fingerprint(key) if encrypted else None,
        "exporter_version": EXPORTER_VERSION,
        "exported_at": exported_at or datetime.now(timezone.utc).isoformat(),  # noqa: UP017
        "source_surface": source_surface,
        "blob_sha256": hashlib.sha256(blob).hexdigest(),
        "blob_b64": base64.b64encode(blob).decode("ascii"),
    }


def artifact_bytes(artifact: dict) -> bytes:
    """Serialize an artifact dict to its canonical on-disk bytes."""
    return canonical_json_bytes(artifact)


# ── envelope verification (shared with the hosted import side, #1389) ────────


def parse_artifact(data: bytes) -> dict:
    """Parse artifact bytes and validate format/version (fail closed)."""
    try:
        artifact = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ExportError(f"Artifact is not valid JSON: {e}") from e
    if not isinstance(artifact, dict):
        raise ExportError("Artifact root must be a JSON object")
    fmt = artifact.get("format")
    ver = artifact.get("artifact_version")
    if fmt != EXPORT_FORMAT or ver != ARTIFACT_VERSION:
        raise ExportError(
            f"Unsupported artifact {fmt!r} v{ver!r} — expected "
            f"{EXPORT_FORMAT} v{ARTIFACT_VERSION}"
        )
    for key in ("blob_b64", "blob_sha256", "encrypted"):
        if key not in artifact:
            raise ExportError(f"Artifact missing required header field {key!r}")
    return artifact


def verify_blob(artifact: dict) -> bytes:
    """Pre-decrypt integrity: recompute sha256 of the blob; fail closed."""
    try:
        blob = base64.b64decode(artifact["blob_b64"], validate=True)
    except (ValueError, TypeError) as e:
        raise ExportError(f"blob_b64 is not valid base64: {e}") from e
    actual = hashlib.sha256(blob).hexdigest()
    if actual != artifact["blob_sha256"]:
        raise ExportError(
            f"blob_sha256 mismatch: header {artifact['blob_sha256']} != computed "
            f"{actual} — artifact truncated or tampered"
        )
    return blob


def open_payload(artifact: dict, key: bytes | None = None) -> dict:
    """Decrypt/parse an artifact and return the inner logical dump dict.

    Fail-closed chain: pre-decrypt blob_sha256 → decrypt (wrong key raises
    ``ValueError``) → payload_sha256 vs canonical plaintext.
    """
    blob = verify_blob(artifact)
    if artifact.get("encrypted"):  # noqa: SIM108
        plaintext = decrypt_backup(blob, key=key)
    else:
        plaintext = blob
    try:
        inner = json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ExportError(f"Decrypted payload is not valid JSON: {e}") from e
    if not isinstance(inner, dict) or inner.get("format") != EXPORT_FORMAT:
        raise ExportError("Inner envelope has an unexpected format")
    dump = inner.get("payload")
    if not isinstance(dump, dict) or dump.get("format") != DUMP_FORMAT:
        raise ExportError(f"Payload is not a {DUMP_FORMAT} logical dump")
    payload_sha256 = hashlib.sha256(canonical_json_bytes(dump)).hexdigest()
    if payload_sha256 != inner.get("payload_sha256"):
        raise ExportError(
            f"payload_sha256 mismatch: {inner.get('payload_sha256')} != "
            f"{payload_sha256} — payload tampered"
        )
    return dump


def write_secure_bytes(path: Path | str, data: bytes) -> None:
    """Write ``data`` to ``path`` with strict owner-only ``0o600`` permissions.

    ⛔ ATOMIC REPLACE, never a write-through (review P2). `os.open(..., O_TRUNC)` on
    the target follows a planted symlink or hard link and truncates the LINKED
    inode in place before the `0o600` ever lands — the class this repo already
    resolves with `capture_install._atomic_bytes` ("it replaces the directory entry
    rather than writing through a planted symlink or hard link"). Reusing that
    helper also means a crash mid-write cannot leave a half-written artifact.
    """
    from tortoise.capture_install import _atomic_bytes

    _atomic_bytes(Path(os.fspath(path)), data, 0o600)


def build_portable_artifact(
    content_bytes: bytes,
    *,
    content_format: str,
    key: bytes | None = None,
    source_surface: str = "selfhost",
    encrypted: bool = True,
    exported_at: str | None = None,
) -> dict:
    """Wrap serialized ``jsonld`` or ``turtle`` bytes in a ``tortoise-export-v1`` envelope."""
    payload_fmt = _PORTABLE_PAYLOAD_FORMATS.get(content_format)
    if payload_fmt is None:
        raise ExportError(f"Unsupported portable export format: {content_format!r}")
    payload = {
        "format": payload_fmt,
        "content_format": content_format,
        "encoding": "utf-8",
        "content": content_bytes.decode("utf-8"),
        "content_sha256": hashlib.sha256(content_bytes).hexdigest(),
    }
    inner = build_inner_envelope(payload)
    if encrypted:
        blob = encrypt_backup(canonical_json_bytes(inner), key=key)
    else:
        blob = canonical_json_bytes(inner)
    return {
        "format": EXPORT_FORMAT,
        "artifact_version": ARTIFACT_VERSION,
        "encrypted": encrypted,
        "algorithm": ALGORITHM if encrypted else None,
        "key_fingerprint": key_fingerprint(key) if encrypted else None,
        "exporter_version": EXPORTER_VERSION,
        "exported_at": exported_at or datetime.now(timezone.utc).isoformat(),  # noqa: UP017
        "source_surface": source_surface,
        "blob_sha256": hashlib.sha256(blob).hexdigest(),
        "blob_b64": base64.b64encode(blob).decode("ascii"),
    }


def open_portable_or_dump_payload(
    artifact: dict,
    key: bytes | None = None,
) -> tuple[str, bytes]:
    """Decrypt/verify any ``tortoise-export-v1`` artifact and return ``(format, bytes)``."""
    blob = verify_blob(artifact)
    if artifact.get("encrypted"):  # noqa: SIM108
        plaintext = decrypt_backup(blob, key=key)
    else:
        plaintext = blob
    try:
        inner = json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ExportError(f"Decrypted payload is not valid JSON: {e}") from e
    if not isinstance(inner, dict) or inner.get("format") != EXPORT_FORMAT:
        raise ExportError("Inner envelope has an unexpected format")
    payload = inner.get("payload")
    if not isinstance(payload, dict):
        raise ExportError("Inner envelope payload must be a JSON object")
    payload_sha256 = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    if payload_sha256 != inner.get("payload_sha256"):
        raise ExportError(
            f"payload_sha256 mismatch: {inner.get('payload_sha256')} != "
            f"{payload_sha256} — payload tampered"
        )

    fmt = payload.get("format")
    if fmt == DUMP_FORMAT:
        return "tortoise", (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")

    content_fmt = payload.get("content_format")
    if fmt == _PORTABLE_PAYLOAD_FORMATS.get(content_fmt):
        content_str = payload.get("content")
        if not isinstance(content_str, str):
            raise ExportError("Portable export payload missing string 'content'")
        raw_bytes = content_str.encode("utf-8")
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != payload.get("content_sha256"):
            raise ExportError("Portable export content_sha256 mismatch — payload tampered")
        return str(content_fmt), raw_bytes

    raise ExportError(f"Unsupported inner payload format: {fmt!r}")


# ── Authoritative Postgres System-of-Record snapshot reader (#15704) ─────────


def _fetch_dict_rows(cur: Any, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    from tortoise.cache_projection import _rows

    return [dict(r) for r in _rows(cur, sql, params)]


def _keyset_page_rows(
    cur: Any,
    *,
    table: str,
    org_id: str,
    graph_id: str,
    key_column: str = "node_key",
    page_size: int = 1000,
) -> list[dict[str, Any]]:
    """Keyset-paged tenant-scoped SELECT over ``public.<table>``."""
    out: list[dict[str, Any]] = []
    cursor: Any = None
    while True:
        if cursor is None:
            sql = (
                f"SELECT * FROM public.{table} "
                f"WHERE org_id = %s AND graph_id = %s "
                f"ORDER BY {key_column} LIMIT %s"
            )
            params: tuple[Any, ...] = (org_id, graph_id, page_size)
        else:
            sql = (
                f"SELECT * FROM public.{table} "
                f"WHERE org_id = %s AND graph_id = %s AND {key_column} > %s "
                f"ORDER BY {key_column} LIMIT %s"
            )
            params = (org_id, graph_id, cursor, page_size)
        rows = _fetch_dict_rows(cur, sql, params)
        if not rows:
            break
        out.extend(rows)
        cursor = rows[-1][key_column]
        if len(rows) < page_size:
            break
    return out


def _keyset_page_node_identity(
    cur: Any,
    *,
    org_id: str,
    graph_id: str,
    page_size: int = 1000,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    last_label: str | None = None
    last_key: str | None = None
    while True:
        if last_label is None:
            sql = (
                "SELECT org_id, graph_id, node_label, node_key "
                "FROM public.node_identity "
                "WHERE org_id = %s AND graph_id = %s "
                "ORDER BY node_label, node_key LIMIT %s"
            )
            params: tuple[Any, ...] = (org_id, graph_id, page_size)
        else:
            sql = (
                "SELECT org_id, graph_id, node_label, node_key "
                "FROM public.node_identity "
                "WHERE org_id = %s AND graph_id = %s "
                "AND (node_label > %s OR (node_label = %s AND node_key > %s)) "
                "ORDER BY node_label, node_key LIMIT %s"
            )
            params = (org_id, graph_id, last_label, last_label, last_key, page_size)
        rows = _fetch_dict_rows(cur, sql, params)
        if not rows:
            break
        out.extend(rows)
        last_label = str(rows[-1]["node_label"])
        last_key = str(rows[-1]["node_key"])
        if len(rows) < page_size:
            break
    return out


def _keyset_page_relations(
    cur: Any,
    *,
    org_id: str,
    graph_id: str,
    page_size: int = 1000,
) -> list[dict[str, Any]]:
    """Keyset-paged tenant-scoped SELECT over ``public.relation``."""
    out: list[dict[str, Any]] = []
    last_id: int | None = None
    while True:
        if last_id is None:
            sql = (
                "SELECT * FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s "
                "ORDER BY id LIMIT %s"
            )
            params: tuple[Any, ...] = (org_id, graph_id, page_size)
        else:
            sql = (
                "SELECT * FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s AND id > %s "
                "ORDER BY id LIMIT %s"
            )
            params = (org_id, graph_id, last_id, page_size)
        rows = _fetch_dict_rows(cur, sql, params)
        if not rows:
            break
        out.extend(rows)
        last_row_id = rows[-1].get("id")
        if last_row_id is None:
            break
        last_id = int(last_row_id)
        if len(rows) < page_size:
            break
    return out


def _optional_table_exists(cur: Any, table_name: str) -> bool:
    """Safely check whether an optional Postgres table exists without aborting tx."""
    from tortoise.cache_projection import _rows

    try:
        rows = _rows(cur, "SELECT to_regclass(%s) AS reg", (f"public.{table_name}",))
        return bool(rows and rows[0].get("reg"))
    except Exception:
        # Fallback for fake/non-Postgres test cursors that lack to_regclass.
        try:
            _rows(cur, f"SELECT 1 FROM public.{table_name} LIMIT 0", ())
            return True
        except Exception:
            return False


def _decode_json_field(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return val


def _concept_props_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a ``public.concept`` row into graph-shaped node properties."""
    tail = _decode_json_field(row.get("props"), {})
    props: dict[str, Any] = dict(tail) if isinstance(tail, Mapping) else {}
    mapping = (
        ("id", "id"),
        ("scheme_id", "schemeId"),
        ("slug", "slug"),
        ("pref_label", "prefLabel"),
        ("alt_labels", "altLabels"),
        ("definition", "definition"),
        ("scope_note", "scopeNote"),
        ("status", "status"),
        ("origin", "origin"),
        ("pack_id", "packId"),
        ("behavior", "behavior"),
        ("superseded_by", "supersededBy"),
        ("superseded_at", "supersededAt"),
        ("created_at", "createdAt"),
        ("updated_at", "updatedAt"),
    )
    for col, prop in mapping:
        val = row.get(col)
        if val is None:
            continue
        if col == "alt_labels":
            val = _decode_json_field(val, [])
        elif col == "behavior":
            beh = _decode_json_field(val, {})
            if isinstance(beh, Mapping) and beh:
                props["behaviorJson"] = json.dumps(beh, sort_keys=True)
            continue
        elif hasattr(val, "isoformat"):
            val = val.isoformat()
        props[prop] = val
    return props


def _scheme_dict_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col, prop in (
        ("id", "id"),
        ("slug", "slug"),
        ("role", "role"),
        ("governance_mode", "governanceMode"),
        ("title", "title"),
        ("description", "description"),
        ("created_at", "createdAt"),
        ("updated_at", "updatedAt"),
    ):
        val = row.get(col)
        if val is None:
            continue
        if hasattr(val, "isoformat"):
            val = val.isoformat()
        out[prop] = val
    return out


def _relation_props_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a ``public.relation`` row (including Concept endpoints)."""
    from tortoise.cache_projection import RELATION_TABLE, _props_from_row

    props = _props_from_row(
        RELATION_TABLE,
        row,
        skip=frozenset({"rel_type", "src_label", "src_key", "tgt_label", "tgt_key", "idx", "id"}),
    )
    if row.get("idx") is not None:
        props.setdefault("idx", int(row["idx"]))
    return props


def export_snapshot_from_record(
    conn: Any,
    org_id: str,
    graph_id: str,
    *,
    graph_name: str | None = None,
    page_size: int = 1000,
    allow_empty: bool = False,
) -> dict:
    """Authoritative keyset-paged Postgres System-of-Record snapshot reader.

    Enforces strict ``(org_id, graph_id)`` tenant isolation at the SQL boundary
    via ``record_projection.scope_connection`` (RLS GUC + non-bypassing role)
    and parameterized ``WHERE org_id = %s AND graph_id = %s`` across
    ``public.node_identity``, ``public.point``, ``public.subject``,
    ``public.object``, ``public.event``, ``public.source``, ``public.session``,
    ``public.relation``, plus ``public.concept_scheme`` and ``public.concept``
    when present.

    Emits the exact same intermediate logical dump shape as
    ``hosted_backup.dump_graph``.

    ⛔ AN EMPTY READ IS REFUSED, NOT RETURNED (``allow_empty=False``). A
    ``(org_id, graph_id)`` pair the System of Record does not hold reads back as
    ZERO rows across every table — no error, no cursor complaint, and nothing that
    distinguishes it from a tenant whose graph really is empty. Serialized, that is
    a confidently EMPTY JSON-LD/Turtle artifact: for a portability/DR reader the
    worst possible answer, because the artifact is the thing a restore copies. It
    is the same class the sibling graph path refuses rather than empties
    (``hosted_api._export_graph_snapshot`` — "an empty event list would be
    indistinguishable from an empty feed", #13094). ``allow_empty=True`` is the
    explicit opt-in for a caller that genuinely wants an empty artifact.
    """
    if not isinstance(org_id, str) or not org_id.strip():
        raise ExportError("org_id must be a non-empty string for record export")
    if not isinstance(graph_id, str) or not graph_id.strip():
        raise ExportError("graph_id must be a non-empty string for record export")
    if page_size < 1:
        raise ValueError(f"page_size must be >= 1, got {page_size!r}")

    from tortoise.cache_projection import (
        EVENT_STREAM_FOLDS,
        NODE_TABLES,
        RecordNode,
        _explicit_type_pins,
        _lifecycle_events,
        _restore_source_history,
        _session_binding_pins,
        _source_edit_bindings,
        _source_recovery_props,
        apply_event_stream_folds,
        node_from_row,
    )
    from tortoise.record_projection import scope_connection

    cur = scope_connection(conn, org_id)

    identities = _keyset_page_node_identity(
        cur, org_id=org_id, graph_id=graph_id, page_size=page_size
    )

    record_nodes: list[RecordNode] = []
    pin_nodes: list[tuple[str, str, dict[str, Any]]] = []
    # ⛔ NO `cache_tier` FILTER HERE (review P1). `cache_tier='record_only'` means
    # "§9.1: the RECORD holds it, the graph must not" — those rows are exactly the
    # data the SOR uniquely owns (raw captured turns), so skipping them made the
    # System-of-Record export silently LOSE the only copy of them, and
    # `excluded_node_count` then counted the dropped rows as "not empty", which let
    # a record holding nothing else pass the empty-pair REFUSAL as a confident
    # zero-entity artifact. The tier decides what the GRAPH may hold
    # (`cache_projection` filters it for the rebuild); it is not an export
    # eligibility rule. `--exclude-episodic` is the caller's way to omit turns.
    for label, table in NODE_TABLES.items():
        rows = _keyset_page_rows(
            cur, table=table, org_id=org_id, graph_id=graph_id, page_size=page_size
        )
        for row in rows:
            r_node = node_from_row(label, row)
            record_nodes.append(r_node)
            assignments = _explicit_type_pins(row)
            if label == "Source":
                assignments |= _source_recovery_props(r_node.props)
            if assignments:
                # Mirror the projection's disconnected metadata for full native
                # restores. Scoped and portable serializers omit this state.
                owner = r_node.key
                if label == "Event" and r_node.props.get("eventId") is not None:
                    owner = r_node.props["eventId"]
                pin_key = f"skos:{label}:{owner}"
                pin_nodes.append(("Meta", pin_key, {"key": pin_key, **assignments}))

    if _optional_table_exists(cur, "source_edit_binding"):
        edits = _keyset_page_rows(
            cur, table="source_edit_binding", org_id=org_id, graph_id=graph_id,
            key_column="edit_key", page_size=page_size,
        )
        bindings = _source_edit_bindings(edits)
        if _optional_table_exists(cur, "journal_event"):
            _restore_source_history(cur, org_id, graph_id, bindings)
        for token, bound_id in bindings.items():
            props = {"key": token}
            if bound_id is not None:
                props["owner"] = bound_id
            pin_nodes.append(("Meta", token, props))

    if _optional_table_exists(cur, "session_delivery_binding"):
        present = {node.key for node in record_nodes if node.label == "Session"}
        deliveries, states = _session_binding_pins(
            cur, org_id, graph_id, present,
        )
        for props in (*deliveries, *states):
            pin_nodes.append(("Meta", props["key"], dict(props)))

    # Apply event-stream lifecycle folds (Object/Subject status) when journal_event exists
    if any(n.label in EVENT_STREAM_FOLDS for n in record_nodes) and _optional_table_exists(
        cur, "journal_event"
    ):
        lifecycle_events = _lifecycle_events(cur, org_id=org_id, graph_id=graph_id)
        record_nodes = list(apply_event_stream_folds(record_nodes, lifecycle_events))

    # Optional SKOS ConceptScheme & Concept tables (#15781 / #15783 / #15784 hooks)
    skos_schemes: list[dict[str, Any]] = []
    if _optional_table_exists(cur, "concept_scheme"):
        scheme_rows = _keyset_page_rows(
            cur,
            table="concept_scheme",
            org_id=org_id,
            graph_id=graph_id,
            key_column="id",
            page_size=page_size,
        )
        skos_schemes = [_scheme_dict_from_row(r) for r in scheme_rows]

    concept_nodes: list[tuple[str, str, dict[str, Any]]] = []
    if _optional_table_exists(cur, "concept"):
        concept_rows = _keyset_page_rows(
            cur,
            table="concept",
            org_id=org_id,
            graph_id=graph_id,
            key_column="node_key",
            page_size=page_size,
        )
        for row in concept_rows:
            c_key = str(row.get("node_key") or row.get("id") or "")
            if not c_key:
                continue
            concept_nodes.append(("Concept", c_key, _concept_props_from_row(row)))

    # Build deterministic node list + (label, key) -> dump_id lookup
    all_entries: list[tuple[str, str, dict[str, Any]]] = [
        (rn.label, rn.key, dict(rn.props)) for rn in record_nodes
    ] + concept_nodes + pin_nodes
    all_entries.sort(key=lambda item: (item[0], item[1]))

    nodes: list[dict] = []
    coord_to_dump_id: dict[tuple[str, str], int] = {}
    for idx, (label, key, props) in enumerate(all_entries, start=1):
        nodes.append({
            "dump_id": idx,
            "labels": [label],
            "props": props,
        })
        coord_to_dump_id[(label, key)] = idx

    raw_relations = _keyset_page_relations(
        cur, org_id=org_id, graph_id=graph_id, page_size=page_size
    )
    edges: list[dict] = []
    skipped_edge_count = 0
    for rel_row in raw_relations:
        src_coord = (str(rel_row.get("src_label") or ""), str(rel_row.get("src_key") or ""))
        tgt_coord = (str(rel_row.get("tgt_label") or ""), str(rel_row.get("tgt_key") or ""))
        src_id = coord_to_dump_id.get(src_coord)
        dst_id = coord_to_dump_id.get(tgt_coord)
        if src_id is None or dst_id is None:
            skipped_edge_count += 1
            continue
        edges.append({
            "src": src_id,
            "dst": dst_id,
            "type": str(rel_row.get("rel_type") or "related"),
            "props": _relation_props_from_row(rel_row),
        })

    if not allow_empty and not (nodes or edges or identities or skos_schemes):
        raise ExportError(
            "the System of Record holds NO rows for "
            f"(org_id={org_id!r}, graph_id={graph_id!r}) — refusing to emit an "
            "empty artifact: either the graph really is empty, or this pair does "
            "not belong to the store this reader is bound to, and the two are "
            "indistinguishable once serialized (#15704)"
        )

    return {
        "format": DUMP_FORMAT,
        "dump_revision": 2,
        "dumped_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
        "graph_name": graph_name or f"org_{org_id}",
        "org_id": org_id,
        "graph_id": graph_id,
        "source_store": "postgres_record",
        "node_count": len(nodes),
        "edge_count": len(edges),
        # Kept for the v2 payload shape (a consumer may read it); it is ZERO now
        # that the tier no longer excludes rows — see the reader's comment.
        "excluded_node_count": 0,
        "skipped_edge_count": skipped_edge_count,
        "node_identity_count": len(identities),
        "nodes": nodes,
        "edges": edges,
        "skos_schemes": skos_schemes,
    }


def export_snapshot(
    *,
    conn: Any = None,
    org_id: str | None = None,
    graph_id: str | None = None,
    proj: Any = None,
    graph_name: str | None = None,
) -> dict:
    """Shared logical snapshot adapter: Postgres System of Record first, FalkorDB fallback."""
    if conn is not None:
        if not org_id or not graph_id:
            raise ExportError("org_id and graph_id are required for Postgres record export")
        snap = export_snapshot_from_record(
            conn, org_id, graph_id, graph_name=graph_name
        )
        if proj is not None:
            snap["pack_config"] = collect_pack_config(proj)
        return snap
    if proj is not None:
        snap = dump_graph(proj.g, graph_name=graph_name or getattr(proj, "graph_name", None))
        snap["pack_config"] = collect_pack_config(proj)
        snap["source_store"] = "falkordb"
        if org_id:
            snap["org_id"] = org_id
        if graph_id:
            snap["graph_id"] = graph_id
        return snap
    raise ExportError("Either a Postgres record connection or a FalkorProjection is required")


def serialize_export(
    snapshot: Mapping[str, Any],
    *,
    fmt: str = "tortoise",
    live_only: bool = False,
    exclude_episodic: bool = False,
    redact: bool = True,
    visible_ids: Collection[str] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Serialize ``snapshot`` into ``tortoise``, ``jsonld``, or ``turtle`` bytes.

    ⛔ ONE NORMALIZATION PASS PER CALL. Earlier revisions normalized here for the
    stats and then handed the RAW snapshot to ``serialize_jsonld`` /
    ``serialize_turtle_star``, which normalize again — two full strip/redact passes
    over every node and edge (``redact_secrets`` is a regex sweep per string, so the
    cost is real on a large graph) — while the ``tortoise`` arm normalized, computed
    stats from that tree, and then THREW IT AWAY because that arm keeps the
    ``DUMP_FORMAT`` shape itself. The normalized tree is now the single input to
    both portable arms, and the ``tortoise`` arm never builds one.
    """
    from tortoise.ep_visibility import (
        ep_visibility_scope,
        resolve_visible_ids,
        strip_internal_ep_props,
    )
    from tortoise.export_formats import (
        _jsonld_from_normalized,
        _turtle_from_normalized,
        normalize_snapshot,
    )

    if fmt not in PORTABLE_EXPORT_FORMATS:
        raise ExportError(f"Unsupported export format: {fmt!r}")

    vis = resolve_visible_ids(visible_ids)

    if fmt in ("jsonld", "turtle"):
        scope_cm = ep_visibility_scope(vis) if visible_ids is not None else nullcontext()
        with scope_cm:
            normalized = normalize_snapshot(
                snapshot,
                live_only=live_only,
                exclude_episodic=exclude_episodic,
                redact=redact,
                visible_ids=vis,
            )
        stats = {
            "node_count": len(normalized["nodes"]),
            "edge_count": len(normalized["edges"]),
            "redacted": normalized["redacted"],
            "redaction_total": normalized["redaction_total"],
            "redaction_counts": normalized["redaction_counts"],
        }
        text = (
            _jsonld_from_normalized(normalized)
            if fmt == "jsonld"
            else _turtle_from_normalized(normalized)
        )
        return text.encode("utf-8"), stats

    # fmt == "tortoise": preserve DUMP_FORMAT shape while applying requested filters/redaction
    # and stripping internal EP accumulators (#16596).
    from tortoise.export_formats import (
        _collect_episodic_session_refs,
        _is_bookkeeping_node,
        _is_episodic_node,
        _is_non_live_node,
        _strip_episodic_session_provenance,
    )
    from tortoise.security import redact_secrets

    def _redact_obj(val: Any, counts_map: dict[str, int]) -> Any:
        if isinstance(val, str):
            if not redact:
                return val
            redacted, c = redact_secrets(val)
            for k, n in c.items():
                counts_map[k] = counts_map.get(k, 0) + n
            return redacted
        if isinstance(val, list):
            return [_redact_obj(x, counts_map) for x in val]
        if isinstance(val, Mapping):
            # ⛔ ALWAYS a fresh dict/list, even with `redact=False`: the episodic
            # scrub recurses into nested `payload` dicts, and handing back the
            # caller's own nested objects would mutate the snapshot in place
            # (a second export of the same snapshot would then see scrubbed data).
            return {k: _redact_obj(v, counts_map) for k, v in val.items()}
        return val

    def _strip_ep_props_copy(props_map: Mapping[str, Any]) -> dict[str, Any]:
        cleaned = strip_internal_ep_props(dict(props_map), visible_ids=vis)
        payload = cleaned.get("payload")
        if isinstance(payload, Mapping):
            stripped_payload = strip_internal_ep_props(dict(payload), visible_ids=vis)
            if stripped_payload != payload:
                cleaned = dict(cleaned)
                cleaned["payload"] = stripped_payload
        return cleaned

    raw_nodes = list(snapshot.get("nodes") or ())
    raw_edges = list(snapshot.get("edges") or ())
    if not live_only and not exclude_episodic and not redact:
        clean_nodes: list[dict] = []
        for n in raw_nodes:
            props = n.get("props")
            if isinstance(props, Mapping):
                stripped = _strip_ep_props_copy(props)
                if stripped != props:
                    n = dict(n)
                    n["props"] = stripped
            clean_nodes.append(n)
        clean_edges: list[dict] = []
        for e in raw_edges:
            eprops = e.get("props")
            if isinstance(eprops, Mapping):
                stripped = strip_internal_ep_props(dict(eprops), visible_ids=vis)
                if stripped != eprops:
                    e = dict(e)
                    e["props"] = stripped
            clean_edges.append(e)
        dump_out = dict(snapshot)
        dump_out["nodes"] = clean_nodes
        dump_out["edges"] = clean_edges
        return canonical_json_bytes(dump_out), {
            "node_count": len(clean_nodes),
            "edge_count": len(clean_edges),
            "redacted": False,
            "redaction_total": 0,
            "redaction_counts": {},
        }

    counts: dict[str, int] = {}
    kept_nodes: list[dict] = []
    kept_ids: set[Any] = set()
    excluded_episodic_refs: set[str] = set()
    kept_episodic_session_refs: set[str] = set()
    if exclude_episodic:
        (
            excluded_episodic_refs,
            kept_episodic_session_refs,
        ) = _collect_episodic_session_refs(raw_nodes)
    for n in raw_nodes:
        labels = [str(l) for l in (n.get("labels") or ())]  # noqa: E741
        props = dict(n.get("props") or {})
        if (live_only or exclude_episodic) and _is_bookkeeping_node(labels, props):
            continue
        if live_only and _is_non_live_node(props):
            continue
        if exclude_episodic and _is_episodic_node(labels, props):
            continue
        props = _strip_ep_props_copy(props)
        clean_props = _redact_obj(props, counts)
        if exclude_episodic:
            _strip_episodic_session_provenance(
                clean_props,
                excluded_episodic_refs,
                kept_episodic_session_refs,
            )
        did = n.get("dump_id")
        kept_ids.add(did)
        kept_nodes.append({"dump_id": did, "labels": labels, "props": clean_props})

    kept_edges: list[dict] = []
    for e in raw_edges:
        if e.get("src") not in kept_ids or e.get("dst") not in kept_ids:
            continue
        raw_eprops = strip_internal_ep_props(dict(e.get("props") or {}), visible_ids=vis)
        clean_eprops = _redact_obj(raw_eprops, counts)
        if exclude_episodic:
            _strip_episodic_session_provenance(
                clean_eprops,
                excluded_episodic_refs,
                kept_episodic_session_refs,
            )
        kept_edges.append({
            "src": e.get("src"),
            "dst": e.get("dst"),
            "type": e.get("type"),
            "props": clean_eprops,
        })

    dump_out = dict(snapshot)
    dump_out["nodes"] = kept_nodes
    dump_out["edges"] = kept_edges
    dump_out["node_count"] = len(kept_nodes)
    dump_out["edge_count"] = len(kept_edges)
    if isinstance(dump_out.get("pack_config"), Mapping):
        dump_out["pack_config"] = _redact_obj(dict(dump_out["pack_config"]), counts)
    stats = {
        "node_count": len(kept_nodes),
        "edge_count": len(kept_edges),
        "redacted": redact,
        "redaction_total": sum(counts.values()),
        "redaction_counts": dict(sorted(counts.items())),
    }
    return canonical_json_bytes(dump_out), stats
