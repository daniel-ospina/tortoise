"""#16500 — Behavioral regressions for Postgres record-side SKOS tag/topic reads & filters.

Covers ``TORTOISE_RECORD_SERVE=off|prefer|record`` across:
- ``ConceptCache.load_from_record``
- ``record_serve.{read_concept_cache, read_topic_tags, read_entities_by_tag, read_points_filtered}``
- ``TortoiseSDK.{_list_tags, _resolve_filter_concept_ids, _resolve_filter_kind_concept_ids,
  _query_points_by_tag, _get_concept_resolver}`` & ``search_knowledge(mode="tag")``
- ``hosted_api.list_points`` (``GET /v1/points?kind=...&tag=...&limit=...``)

Uses an RLS-enforcing fake Postgres cursor (returning ZERO rows unless scoped via
``TENANT_GUC_SQL`` / ``TENANT_SCOPE_SQL``) paired with empty/poisoned FalkorDB graphs.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests._record_driver_doubles import Psycopg2ConnectionDouble  # noqa: E402
from tortoise import (  # noqa: E402
    hosted_api,
    record_serve,
)
from tortoise import record_projection as rp  # noqa: E402
from tortoise.concept_cache import (  # noqa: E402
    DEFAULT_TOPIC_SCHEME_ID,
    DEFAULT_TOPIC_SCHEME_SLUG,
    ConceptCache,
)
from tortoise.ids import deterministic_concept_id, deterministic_scheme_id  # noqa: E402
from tortoise.sdk import TortoiseSDK  # noqa: E402
from tortoise.skos_kind_resolver import (  # noqa: E402
    CORE_POINT_TYPES_SCHEME,
    resolve_kind_concept_id,
)

ORG_ID = "org-16500"
GRAPH_ID = "graph-16500"
TENANT = (ORG_ID, GRAPH_ID)
VECTOR_384 = [round(0.001 * i, 6) for i in range(384)]


def _make_sdk(tmp_path: Path, name: str) -> TortoiseSDK:
    log_dir = tmp_path / f"{name}_events"
    log_dir.mkdir(parents=True, exist_ok=True)
    return TortoiseSDK(
        str(tmp_path / f"{name}.db"),
        namespace=f"test_16500_{name}_{os.urandom(6).hex()}",
        event_log_path=str(log_dir / "events.jsonl"),
    )


class _PoisonedGraph:
    """FalkorDB graph double that fails loudly if touched."""

    def __init__(self, label: str = "FalkorDB") -> None:
        self.calls: int = 0
        self._label = label

    def query(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError(f"{self._label} must not be queried on this path")

    def ro_query(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError(f"{self._label} must not be queried on this path")


class _FakePgStore:
    """In-memory RLS-enforcing Postgres record store for SKOS + 5 entity tables."""

    def __init__(self, *, org_id: str = ORG_ID, graph_id: str = GRAPH_ID) -> None:
        self.org_id = org_id
        self.graph_id = graph_id
        self.schemes: list[dict[str, Any]] = []
        self.concepts: list[dict[str, Any]] = []
        self.relations: list[dict[str, Any]] = []
        self.tables: dict[str, list[dict[str, Any]]] = {
            "point": [],
            "object": [],
            "subject": [],
            "event": [],
            "source": [],
            "session": [],
        }
        self.journal_events: list[dict[str, Any]] = []
        self.query_count: int = 0
        self.open_count: int = 0
        self.statement_timeouts: list[str] = []

    def open_connection(self) -> _FakePgConn:
        self.open_count += 1
        return _FakePgConn(self)


class _FakePgConn(Psycopg2ConnectionDouble):
    def __init__(self, store: _FakePgStore) -> None:
        self.store = store
        self.tenant_org_id: str | None = None
        self.closed = False

    def cursor(self) -> _FakePgCur:
        return _FakePgCur(self)

    def close(self) -> None:
        self.closed = True


class _FakePgCur:
    def __init__(self, conn: _FakePgConn) -> None:
        self._conn = conn
        self._rows: list[Any] = []
        self.description: list[tuple[str, ...]] | None = None

    def _rls_allowed(self, org_id: str, graph_id: str) -> bool:
        return (
            self._conn.tenant_org_id is not None
            and self._conn.tenant_org_id == self._conn.store.org_id
            and org_id == self._conn.store.org_id
            and graph_id == self._conn.store.graph_id
        )

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> None:
        store = self._conn.store
        if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
            self._conn.tenant_org_id = str(params[0]) if params else None
            self._rows = []
            self.description = None
            return
        if sql == rp.TENANT_SCOPE_SQL:
            self._rows = [(self._conn.tenant_org_id, False)]
            self.description = [("current_setting",), ("rolbypassrls",)]
            return
        if "set_config('statement_timeout'" in sql:
            stmt_val = ""
            if params:
                stmt_idx = sql.split("set_config('statement_timeout', %s", 1)[0].count("%s")
                stmt_val = str(params[stmt_idx])
                store.statement_timeouts.append(stmt_val)
            self._rows = [(stmt_val,)]
            self.description = [("set_config",)]
            return

        store.query_count += 1
        if "FROM public.record_lifecycle_events_for_batch" in sql:
            # #16656: SECURITY DEFINER RPC has ZERO org_id param; tenant comes
            # strictly from the transaction-local GUC (`self._conn.tenant_org_id`).
            org_id = str(self._conn.tenant_org_id or "")
            graph_id = str(params[0]) if len(params) >= 1 else ""
        else:
            org_id = str(params[0]) if len(params) >= 1 else ""
            graph_id = str(params[1]) if len(params) >= 2 else ""

        if not self._rls_allowed(org_id, graph_id):
            self._rows = []
            self.description = None
            return

        if "FROM public.concept_scheme" in sql and "LEFT JOIN" not in sql:
            cols = ("id", "slug", "role", "governance_mode", "title", "description")
            self.description = [(c,) for c in cols]
            self._rows = [tuple(s.get(c) for c in cols) for s in store.schemes]
            return

        if "FROM public.concept c" in sql and "LEFT JOIN public.concept_scheme" in sql:
            scheme_id_param = params[2]
            scheme_role_by_id = {s["id"]: s.get("role") for s in store.schemes}
            out_rows = []
            for c in store.concepts:
                status = c.get("status") or "live"
                if status != "live":
                    continue
                if c.get("scheme_id") != scheme_id_param and scheme_role_by_id.get(c.get("scheme_id")) != "topic":
                    continue
                tagged_entities = {
                    (r["src_label"], r["src_key"])
                    for r in store.relations
                    if r["rel_type"] == "TAGGED"
                    and r["tgt_label"] == "Concept"
                    and r["tgt_key"] == c["id"]
                }
                out_rows.append((c["pref_label"], len(tagged_entities), c["id"], c["slug"]))
            out_rows.sort(key=lambda r: str(r[0] or ""))
            self.description = [("name",), ("count",), ("id",), ("slug",)]
            self._rows = out_rows
            return

        if "FROM public.concept" in sql:
            # Verify embedding / embedding_vec are never requested by load_from_record.
            assert "embedding" not in sql.lower(), f"unexpected embedding column in SQL: {sql}"
            cols = (
                "id", "scheme_id", "slug", "pref_label", "alt_labels", "definition",
                "status", "origin", "pack_id", "behavior", "superseded_by", "props",
            )
            self.description = [(c,) for c in cols]
            self._rows = [tuple(c.get(col) for col in cols) for c in store.concepts]
            return

        if "FROM public.point p" in sql:
            # read_points_filtered SQL evaluation (checked BEFORE public.relation
            # because the EXISTS subquery also references public.relation).
            idx = 2
            excluded_statuses = set(params[idx])
            idx += 1
            kinds_filter = None
            kcids_filter = None
            tag_cids_filter = None
            if "p.point_kind = ANY(%s)" in sql:
                kinds_filter = set(params[idx])
                idx += 1
            if "p.kind_concept_id = ANY(%s)" in sql:
                kcids_filter = set(params[idx])
                idx += 1
            if "r.rel_type = 'TAGGED'" in sql:
                tag_cids_filter = set(params[idx])
                idx += 1
            limit_val = int(params[idx])

            matched: list[dict[str, Any]] = []
            for row in store.tables["point"]:
                if bool(row.get("is_operator")):
                    continue
                if (row.get("status") or "") in excluded_statuses:
                    continue
                if row.get("outdated") is True:
                    continue
                props = row.get("props") or {}
                if isinstance(props, str):
                    props = json.loads(props)
                if props.get("isClosed") not in (None, False):
                    continue
                if props.get("pipelineSlot") == "terminal":
                    continue
                if kinds_filter is not None or kcids_filter is not None:
                    kind_ok = kinds_filter is not None and row.get("point_kind") in kinds_filter
                    kcid_ok = kcids_filter is not None and row.get("kind_concept_id") in kcids_filter
                    if not (kind_ok or kcid_ok):
                        continue
                if tag_cids_filter is not None:
                    has_tag = any(
                        r["rel_type"] == "TAGGED"
                        and r["src_label"] == "Point"
                        and r["src_key"] == row["node_key"]
                        and r["tgt_label"] == "Concept"
                        and r["tgt_key"] in tag_cids_filter
                        for r in store.relations
                    )
                    if not has_tag:
                        continue
                matched.append(dict(row))

            matched.sort(
                key=lambda r: str(r.get("created_at") or r.get("ingested_at") or ""),
                reverse=True,
            )
            self._rows = matched[:limit_val]
            self.description = None
            return

        if "FROM public.relation" in sql and "IN ('BROADER', 'RELATED', 'EXACT_MATCH')" in sql:
            self.description = [("src_key",), ("rel_type",), ("tgt_key",)]
            self._rows = [
                (r["src_key"], r["rel_type"], r["tgt_key"])
                for r in store.relations
                if r["rel_type"] in ("BROADER", "RELATED", "EXACT_MATCH")
                and r["src_label"] == "Concept"
                and r["tgt_label"] == "Concept"
            ]
            return

        if "FROM public.relation" in sql and "rel_type = 'TAGGED'" in sql:
            cids = set(params[2])
            src_labels = set(params[3])
            seen: set[tuple[str, str]] = set()
            for r in store.relations:
                if (
                    r["rel_type"] == "TAGGED"
                    and r["tgt_label"] == "Concept"
                    and r["tgt_key"] in cids
                    and r["src_label"] in src_labels
                ):
                    seen.add((r["src_label"], r["src_key"]))
            self.description = [("src_label",), ("src_key",)]
            self._rows = sorted(seen)
            return

        if "FROM public.journal_event" in sql or "FROM public.record_lifecycle_events_for_batch" in sql:
            cols = (
                "seq", "event_type", "event_kind", "object_name", "target_object_id",
                "about_entities", "about_entities_camel", "label", "node_id",
                "restatus_status", "birth_status",
            )
            self.description = [(c,) for c in cols]
            out_ev = []
            for ev in store.journal_events:
                payload = ev["payload"]
                state = payload.get("state") if isinstance(payload.get("state"), dict) else {}
                out_ev.append((
                    ev["seq"],
                    ev["event_type"],
                    payload.get("eventKind"),
                    payload.get("object"),
                    payload.get("targetObjectId"),
                    payload.get("about_entities"),
                    payload.get("aboutEntities"),
                    payload.get("label"),
                    payload.get("id"),
                    state.get("status") if isinstance(state.get("status"), str) else None,
                    payload.get("status") if isinstance(payload.get("status"), str) else None,
                ))
            self._rows = out_ev
            return

        for tbl in ("point", "object", "subject", "event", "source", "session"):
            if f"FROM public.{tbl} " in sql or sql.endswith(f"FROM public.{tbl}"):
                if "name = ANY(%s)" in sql and (
                        "node_key = ANY(%s)" in sql or "id = ANY(%s)" in sql):
                    wanted_names = set(params[2])
                    wanted_ids = set(params[3])
                    self._rows = [
                        dict(r)
                        for r in store.tables[tbl]
                        if (r.get("name") in wanted_names
                            or r.get("node_key") in wanted_ids
                            or r.get("id") in wanted_ids)
                    ]
                    self.description = None
                    return
                if "node_key = ANY(%s)" in sql:
                    wanted = set(params[2])
                    self._rows = [
                        dict(r) for r in store.tables[tbl] if r["node_key"] in wanted
                    ]
                    self.description = None
                    return

        self._rows = []
        self.description = None

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        return None


def _build_populated_pg_store() -> tuple[_FakePgStore, dict[str, str]]:
    """Populate a fake Postgres store with a rich SKOS DAG + cross-layer evicted entities."""
    store = _FakePgStore()

    custom_topic_scheme_id = deterministic_scheme_id("custom:domains")
    point_scheme_id = deterministic_scheme_id(CORE_POINT_TYPES_SCHEME)

    store.schemes.extend([
        {
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
            "description": "Default topic scheme",
        },
        {
            "id": custom_topic_scheme_id,
            "slug": "custom:domains",
            "role": "topic",
            "governance_mode": "open",
            "title": "Custom Domains",
            "description": None,
        },
        {
            "id": point_scheme_id,
            "slug": CORE_POINT_TYPES_SCHEME,
            "role": "kind",
            "governance_mode": "governed",
            "title": "Point Types",
            "description": None,
        },
    ])

    cid_parent = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "security")
    cid_child = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "authentication")
    cid_grand = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "oauth2")
    cid_exact = deterministic_concept_id("custom:domains", "auth-peer")
    cid_related = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "compliance")
    cid_draft = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "draft-auth")
    cid_sup = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "old-auth")
    cid_statement = resolve_kind_concept_id("statement", table="point", fallback_to_other=False)
    assert cid_statement
    cid_custom_subkind = "cpt_runtime_alert_subkind"

    store.concepts.extend([
        {
            "id": cid_parent,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "security",
            "pref_label": "Security",
            "alt_labels": ["Sec"],
            "definition": "Security domain",
            "status": "live",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": None,
            "props": {"scope_note": "Top-level security topic"},
        },
        {
            "id": cid_child,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "authentication",
            "pref_label": "Authentication",
            "alt_labels": json.dumps(["AuthN"]),
            "definition": "Identity verification",
            "status": "live",
            "origin": "runtime",
            "pack_id": None,
            "behavior": json.dumps({}),
            "superseded_by": None,
            "props": json.dumps({"scope_note": "Covers login and tokens"}),
        },
        {
            "id": cid_grand,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "oauth2",
            "pref_label": "OAuth2",
            "alt_labels": [],
            "definition": None,
            "status": "live",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": None,
            "props": {},
        },
        {
            "id": cid_exact,
            "scheme_id": custom_topic_scheme_id,
            "slug": "auth-peer",
            "pref_label": "Auth Peer",
            "alt_labels": [],
            "definition": None,
            "status": "live",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": None,
            "props": {},
        },
        {
            "id": cid_related,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "compliance",
            "pref_label": "Compliance",
            "alt_labels": [],
            "definition": None,
            "status": "live",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": None,
            "props": {},
        },
        {
            "id": cid_draft,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "draft-auth",
            "pref_label": "Draft Auth",
            "alt_labels": [],
            "definition": None,
            "status": "draft",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": None,
            "props": {},
        },
        {
            "id": cid_sup,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "old-auth",
            "pref_label": "OldAuth",
            "alt_labels": [],
            "definition": None,
            "status": "superseded",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": cid_child,
            "props": {},
        },
        {
            "id": cid_statement,
            "scheme_id": point_scheme_id,
            "slug": "core:statement",
            "pref_label": "Statement",
            "alt_labels": [],
            "definition": None,
            "status": "live",
            "origin": "core",
            "pack_id": None,
            "behavior": {},
            "superseded_by": None,
            "props": {},
        },
        {
            "id": cid_custom_subkind,
            "scheme_id": point_scheme_id,
            "slug": "custom:alert",
            "pref_label": "Custom Alert",
            "alt_labels": [],
            "definition": None,
            "status": "live",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": None,
            "props": {},
        },
    ])

    # SKOS concept relations
    store.relations.extend([
        {"rel_type": "BROADER", "src_label": "Concept", "src_key": cid_child, "tgt_label": "Concept", "tgt_key": cid_parent},
        {"rel_type": "BROADER", "src_label": "Concept", "src_key": cid_grand, "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "EXACT_MATCH", "src_label": "Concept", "src_key": cid_child, "tgt_label": "Concept", "tgt_key": cid_exact},
        {"rel_type": "RELATED", "src_label": "Concept", "src_key": cid_child, "tgt_label": "Concept", "tgt_key": cid_related},
        {"rel_type": "BROADER", "src_label": "Concept", "src_key": cid_draft, "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "BROADER", "src_label": "Concept", "src_key": cid_custom_subkind, "tgt_label": "Concept", "tgt_key": cid_statement},
    ])

    # Points (evicted from FalkorDB — only in Postgres!)
    store.tables["point"].extend([
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "pt-grand", "id": "pt-grand",
            "content": "OAuth2 PKCE is required", "point_kind": "statement",
            "kind_concept_id": cid_statement, "is_operator": False, "status": "live",
            "created_at": "2026-12-10T10:00:00Z", "embedding": VECTOR_384, "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "pt-exact", "id": "pt-exact",
            "content": "Custom alert via exact-match peer", "point_kind": "custom:alert",
            "kind_concept_id": cid_custom_subkind, "is_operator": False, "status": "live",
            "created_at": "2026-12-11T10:00:00Z", "embedding": VECTOR_384, "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "pt-parent", "id": "pt-parent",
            "content": "Parent security policy only", "point_kind": "statement",
            "kind_concept_id": cid_statement, "is_operator": False, "status": "live",
            "created_at": "2026-12-12T10:00:00Z", "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "pt-related", "id": "pt-related",
            "content": "Related compliance claim", "point_kind": "statement",
            "kind_concept_id": cid_statement, "is_operator": False, "status": "live",
            "created_at": "2026-12-09T10:00:00Z", "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "pt-draft-tag", "id": "pt-draft-tag",
            "content": "Draft tag claim", "point_kind": "statement",
            "kind_concept_id": cid_statement, "is_operator": False, "status": "live",
            "created_at": "2026-12-08T10:00:00Z", "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "pt-retracted", "id": "pt-retracted",
            "content": "Retracted auth claim", "point_kind": "statement",
            "kind_concept_id": cid_statement, "is_operator": False, "status": "retracted",
            "created_at": "2026-12-07T10:00:00Z", "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "pt-closed", "id": "pt-closed",
            "content": "Closed auth claim", "point_kind": "statement",
            "kind_concept_id": cid_statement, "is_operator": False, "status": "live",
            "created_at": "2026-12-06T10:00:00Z", "props": {"isClosed": True},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "op-auth", "id": "op-auth",
            "content": "Operator node for auth", "point_kind": "statement",
            "kind_concept_id": cid_statement, "is_operator": True, "op_type": "IMPL",
            "status": "live", "created_at": "2026-12-05T10:00:00Z", "props": {},
        },
    ])

    # Cross-layer entities (Object, Subject, Event, Source, Document)
    store.tables["object"].extend([
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "obj-live", "id": "obj-live",
            "name": "Auth Gateway", "object_kind": "tool", "created_at": "2026-12-10T09:00:00Z",
            "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "obj-archived", "id": "obj-archived",
            "name": "Legacy Auth Proxy", "object_kind": "tool", "created_at": "2026-12-04T09:00:00Z",
            "props": {},
        },
    ])
    store.journal_events.append({
        "seq": 1,
        "event_type": "EntityMutated",
        "payload": {
            "type": "EntityMutated",
            "label": "Object",
            "id": "obj-archived",
            "name": "Legacy Auth Proxy",
            "state": {"status": "archived"},
        },
    })
    store.tables["subject"].append({
        "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "subj-alice", "id": "subj-alice",
        "name": "Alice Sec", "subject_kind": "naturalPerson", "created_at": "2026-12-10T08:00:00Z",
        "props": {},
    })
    store.tables["event"].append({
        "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "evt-audit", "id": "evt-audit",
        "event_id": "evt-audit", "event_kind": "decision",
        "story_arc": "SECRET_PROSE_MUST_NOT_BE_PROJECTED",
        "started_at": "2026-12-10T07:00:00Z",
        "props": {"title": "Auth Review", "createdAt": "2026-12-10T07:00:00Z"},
    })
    store.tables["source"].extend([
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "src-web", "id": "src-web",
            "url": "https://example.test/auth-web", "source_kind": "web",
            "document_kind": None, "ingested_at": "2026-12-10T06:00:00Z", "props": {},
        },
        {
            "org_id": ORG_ID, "graph_id": GRAPH_ID, "node_key": "src-doc", "id": "src-doc",
            "url": "https://example.test/auth-spec", "source_kind": "document",
            "document_kind": "spec", "ingested_at": "2026-12-10T06:30:00Z", "props": {},
        },
    ])

    # TAGGED relations across all 5 layers
    store.relations.extend([
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-grand", "tgt_label": "Concept", "tgt_key": cid_grand},
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-exact", "tgt_label": "Concept", "tgt_key": cid_exact},
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-parent", "tgt_label": "Concept", "tgt_key": cid_parent},
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-related", "tgt_label": "Concept", "tgt_key": cid_related},
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-draft-tag", "tgt_label": "Concept", "tgt_key": cid_draft},
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-retracted", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-closed", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Point", "src_key": "op-auth", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Object", "src_key": "obj-live", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Object", "src_key": "obj-archived", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Subject", "src_key": "subj-alice", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Event", "src_key": "evt-audit", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Source", "src_key": "src-web", "tgt_label": "Concept", "tgt_key": cid_child},
        {"rel_type": "TAGGED", "src_label": "Source", "src_key": "src-doc", "tgt_label": "Concept", "tgt_key": cid_child},
    ])

    ids = {
        "parent": cid_parent,
        "child": cid_child,
        "grand": cid_grand,
        "exact": cid_exact,
        "related": cid_related,
        "draft": cid_draft,
        "sup": cid_sup,
        "statement": cid_statement,
        "custom_subkind": cid_custom_subkind,
    }
    return store, ids


def _arm_env(monkeypatch, mode: str, *, with_dsn: bool = True) -> None:
    monkeypatch.setenv(record_serve.RECORD_SERVE_ENV, mode)
    if with_dsn:
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://user:pass@localhost:5432/tortoise")
    else:
        monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
        monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_ORG_ID", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_GRAPH_ID", raising=False)
    record_serve.reset_fallback_counts()


def _wire_hosted_list_points(
    monkeypatch,
    *,
    sdk: TortoiseSDK | None,
    tenant: tuple[str, str] | None,
) -> list[int]:
    """Patch hosted_api offloads/tenant for hermetic in-process ``list_points`` tests."""
    sdk_opens: list[int] = []

    async def _patched_sdk(_org, **_kw):
        sdk_opens.append(1)
        if sdk is None:
            raise AssertionError("hosted_api must not open FalkorDB SDK on this path")
        return sdk

    async def _inline(fn, **_kw):
        return fn()

    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _patched_sdk)
    monkeypatch.setattr(hosted_api, "_read_offload", _inline)
    monkeypatch.setattr(hosted_api, "_resolve_record_tenant", lambda _org: tenant)
    return sdk_opens


# ── 1. MODE_OFF: zero Postgres queries, byte-identical FalkorDB path ─────────


def test_mode_off_uses_falkordb_with_zero_postgres_queries(
    tmp_path: Path, monkeypatch,
) -> None:
    """With TORTOISE_RECORD_SERVE=off, zero Postgres queries fire and FalkorDB serves everything."""
    store, _ids = _build_populated_pg_store()
    # Seed FalkorDB with no Postgres DSN first so write-time pgvector semantic
    # dedup (#15782) does not probe Postgres during fixture setup; then arm the
    # DSN with MODE_OFF before exercising all read surfaces.
    _arm_env(monkeypatch, record_serve.MODE_OFF, with_dsn=False)

    sdk = _make_sdk(tmp_path, "mode_off")
    sdk._record_tenant = TENANT
    try:
        pt = sdk._create_point("statement", "Falkor-only claim", tags=["LocalTag"])
        _arm_env(monkeypatch, record_serve.MODE_OFF, with_dsn=True)
        monkeypatch.setattr(record_serve, "open_record", store.open_connection)
        _wire_hosted_list_points(monkeypatch, sdk=sdk, tenant=TENANT)

        tags = sdk._list_tags()
        assert any(t["name"] == "LocalTag" and t["count"] == 1 for t in tags)

        tag_hits = sdk.search_knowledge(mode="tag", tag="LocalTag")
        assert [r["id"] for r in tag_hits["results"]] == [pt["id"]]

        proj = sdk._get_proj()
        assert sdk._resolve_filter_concept_ids(proj, "LocalTag")
        assert sdk._resolve_filter_kind_concept_ids(proj, "statement", entity_type="point")

        resolver = sdk._get_concept_resolver(proj)
        assert resolver.cache.resolve_by_label("LocalTag")

        body = asyncio.run(
            hosted_api.list_points(
                kind="statement",
                tag="LocalTag",
                limit=10,
                org={"legacy_full_access": True},
            )
        )
        assert [p["id"] for p in body["points"]] == [pt["id"]]
        assert body["truncated"] is False

        assert store.open_count == 0
        assert store.query_count == 0
        assert record_serve.fallback_counts() == {}
    finally:
        sdk.close()


# ── 2. MODE_PREFER (healthy): serves Postgres-only evicted SKOS rows ─────────


def test_mode_prefer_serves_evicted_skos_tags_across_all_surfaces(
    tmp_path: Path, monkeypatch,
) -> None:
    """Healthy prefer mode serves evicted Postgres SKOS concepts, tags, filters, and REST list."""
    store, ids = _build_populated_pg_store()
    _arm_env(monkeypatch, record_serve.MODE_PREFER, with_dsn=True)
    monkeypatch.setattr(record_serve, "open_record", store.open_connection)

    # Prove RLS enforcement: an unscoped connection returns ZERO rows.
    raw_conn = store.open_connection()
    raw_cur = raw_conn.cursor()
    unscoped_cache = ConceptCache.load_from_record(raw_cur, org_id=ORG_ID, graph_id=GRAPH_ID)
    assert unscoped_cache._concepts == {}
    assert unscoped_cache._schemes == {}

    sdk = _make_sdk(tmp_path, "mode_prefer_healthy")
    sdk._record_tenant = TENANT
    # Poison FalkorDB to prove healthy prefer reads never touch the graph engine.
    poison = _PoisonedGraph("FalkorDB (prefer healthy)")
    monkeypatch.setattr(sdk, "_get_proj", lambda: type("_P", (), {"g": poison})())
    try:
        # 2a. _list_tags: live topic schemes (default + custom), excludes kind/draft/superseded.
        tags = sdk._list_tags()
        by_slug = {t["slug"]: t for t in tags}
        assert set(by_slug) == {"security", "authentication", "oauth2", "auth-peer", "compliance"}
        assert by_slug["authentication"] == {
            "name": "Authentication",
            "count": 9,  # 3 points/op + 2 objects + 1 subject + 1 event + 2 sources
            "id": ids["child"],
            "slug": "authentication",
        }
        assert by_slug["auth-peer"]["count"] == 1
        assert "draft-auth" not in by_slug
        assert "old-auth" not in by_slug
        assert "core:statement" not in by_slug

        # 2b. search_knowledge(mode="tag") — downward BROADER* + EXACT_MATCH, never upward/RELATED/draft,
        # superseded alias redirect, terminal exclusion + include_retracted=True.
        pt_live = sdk.search_knowledge(mode="tag", tag="AuthN", entity_type="point")
        pt_live_ids = {r["id"] for r in pt_live["results"]}
        # Matches grandchild (OAuth2), exact_peer (Auth Peer), and live operator;
        # excludes parent-only, RELATED, draft-tag, retracted, and isClosed!
        assert pt_live_ids == {"pt-grand", "pt-exact", "op-auth"}
        assert all("embedding" not in r for r in pt_live["results"])

        # Superseded tag label redirects cleanly to live survivor (Authentication).
        sup_hits = sdk.search_knowledge(mode="tag", tag="OldAuth", entity_type="point")
        assert {r["id"] for r in sup_hits["results"]} == {"pt-grand", "pt-exact", "op-auth"}

        # Querying parent includes parent + child + grandchild + exact_peer (downward closure).
        parent_hits = sdk.search_knowledge(mode="tag", tag="Security", entity_type="point")
        assert {r["id"] for r in parent_hits["results"]} == {
            "pt-parent", "pt-grand", "pt-exact", "op-auth",
        }

        # include_retracted=True brings back retracted and isClosed Points.
        pt_all = sdk.search_knowledge(
            mode="tag", tag="Authentication", entity_type="point", include_retracted=True,
        )
        assert {r["id"] for r in pt_all["results"]} == {
            "pt-grand", "pt-exact", "op-auth", "pt-retracted", "pt-closed",
        }

        # Cross-layer entity_type coverage
        op_hits = sdk.search_knowledge(mode="tag", tag="Authentication", entity_type="operator")
        assert [r["id"] for r in op_hits["results"]] == ["op-auth"]

        # Object lifecycle fold excludes archived obj-archived by default, includes with include_retracted=True.
        obj_live = sdk.search_knowledge(mode="tag", tag="Authentication", entity_type="object")
        assert [r["id"] for r in obj_live["results"]] == ["obj-live"]
        obj_all = sdk.search_knowledge(
            mode="tag", tag="Authentication", entity_type="object", include_retracted=True,
        )
        assert {r["id"] for r in obj_all["results"]} == {"obj-live", "obj-archived"}

        subj_hits = sdk.search_knowledge(mode="tag", tag="Authentication", entity_type="subject")
        assert [r["id"] for r in subj_hits["results"]] == ["subj-alice"]

        evt_hits = sdk.search_knowledge(mode="tag", tag="Authentication", entity_type="event")
        assert [r["id"] for r in evt_hits["results"]] == ["evt-audit"]
        # CACHE_FORBIDDEN_COLUMNS (story_arc) is stripped via read_nodes_batch -> node_from_row.
        assert "story_arc" not in evt_hits["results"][0]

        src_hits = sdk.search_knowledge(mode="tag", tag="Authentication", entity_type="source")
        assert {r["id"] for r in src_hits["results"]} == {"src-web", "src-doc"}

        doc_hits = sdk.search_knowledge(mode="tag", tag="Authentication", entity_type="document")
        assert [r["id"] for r in doc_hits["results"]] == ["src-doc"]

        all_hits = sdk.search_knowledge(mode="tag", tag="Authentication", entity_type="all")
        all_labels = {(r["id"], r.get("_entity_label")) for r in all_hits["results"]}
        assert all_labels == {
            ("pt-grand", "Point"),
            ("pt-exact", "Point"),
            ("op-auth", "Point"),
            ("obj-live", "Object"),
            ("subj-alice", "Subject"),
            ("evt-audit", "Event"),
            ("src-web", "Source"),
            ("src-doc", "Source"),
        }

        # Invalid entity_type fails BEFORE touching Postgres.
        q_before = store.query_count
        with pytest.raises(ValueError, match="unsupported entity_type"):
            sdk._query_points_by_tag("Authentication", entity_type="bogus")
        assert store.query_count == q_before

        # 2c. _resolve_filter_kind_concept_ids includes runtime Postgres narrower sub-kind.
        kcids = sdk._resolve_filter_kind_concept_ids(None, "statement", entity_type="point")
        assert ids["statement"] in kcids
        assert ids["custom_subkind"] in kcids

        # 2d. _get_concept_resolver hydrates from Postgres (including scope_note from props).
        resolver = sdk._get_concept_resolver()
        child_rec = resolver.cache.get_concept(ids["child"])
        assert child_rec is not None
        assert child_rec.scope_note == "Covers login and tokens"
        assert "AuthN" in child_rec.alt_labels

        # 2e. hosted_api.list_points(kind=..., tag=..., limit=...) with limit+1 truncation,
        # vector drop, pointKind -> kind rename, and custom narrower kind_concept_id expansion.
        sdk_opens = _wire_hosted_list_points(monkeypatch, sdk=None, tenant=TENANT)
        page1 = asyncio.run(
            hosted_api.list_points(
                kind="statement",
                tag="Authentication",
                limit=1,
                org={"legacy_full_access": True},
            )
        )
        assert page1["count"] == 1
        assert page1["truncated"] is True
        # pt-exact (2026-12-11) sorts ahead of pt-grand (2026-12-10), matched via custom narrower kind_concept_id!
        assert page1["points"][0]["id"] == "pt-exact"
        assert page1["points"][0]["kind"] == "custom:alert"
        assert "pointKind" not in page1["points"][0]
        assert not any(k.startswith("embedding") for k in page1["points"][0])

        page_full = asyncio.run(
            hosted_api.list_points(
                kind="statement",
                tag="Authentication",
                limit=10,
                org={"legacy_full_access": True},
            )
        )
        assert [p["id"] for p in page_full["points"]] == ["pt-exact", "pt-grand"]
        assert page_full["truncated"] is False

        # Empty legitimate Postgres results must NOT fall back to FalkorDB.
        empty_search = sdk.search_knowledge(mode="tag", tag="NeverExisted")
        assert empty_search["results"] == []
        empty_list = asyncio.run(
            hosted_api.list_points(
                tag="NeverExisted",
                limit=10,
                org={"legacy_full_access": True},
            )
        )
        assert empty_list["points"] == []
        assert empty_list["truncated"] is False

        assert sdk_opens == []
        assert poison.calls == 0
        assert record_serve.fallback_counts() == {}
        # Direct record_serve call with cur=None installs RLS scope + RECORD_STATEMENT_TIMEOUT_MS.
        direct_conn = store.open_connection()
        direct_tags = record_serve.read_topic_tags(
            direct_conn, org_id=ORG_ID, graph_id=GRAPH_ID,
        )
        assert any(t["id"] == ids["child"] for t in direct_tags)
        assert str(record_serve.RECORD_STATEMENT_TIMEOUT_MS) in store.statement_timeouts
    finally:
        sdk.close()


# ── 3. MODE_PREFER (outage / unarmed scope): clean FalkorDB fallback ─────────


def test_mode_prefer_falls_back_cleanly_on_postgres_outage(
    tmp_path: Path, monkeypatch,
) -> None:
    """Under prefer mode, Postgres outage/timeout/unarmed scope falls back cleanly to FalkorDB."""
    _arm_env(monkeypatch, record_serve.MODE_OFF, with_dsn=False)

    sdk = _make_sdk(tmp_path, "mode_prefer_fallback")
    sdk._record_tenant = TENANT
    try:
        # Seed FalkorDB with mode=off first, then arm mode=prefer with simulated outages.
        pt = sdk._create_point("statement", "Fallback Falkor claim", tags=["FallbackTag"])
        _arm_env(monkeypatch, record_serve.MODE_PREFER, with_dsn=True)
        _wire_hosted_list_points(monkeypatch, sdk=sdk, tenant=TENANT)

        # 3a. RecordUnavailable -> fallback with exact 1 increment per read (no double count).
        def _pg_down(*_a, **_kw):
            raise record_serve.RecordUnavailable("simulated pg outage")

        monkeypatch.setattr(record_serve, "open_record", _pg_down)

        tags = sdk._list_tags()
        assert any(t["name"] == "FallbackTag" and t["count"] == 1 for t in tags)

        tag_hits = sdk.search_knowledge(mode="tag", tag="FallbackTag")
        assert [r["id"] for r in tag_hits["results"]] == [pt["id"]]

        proj = sdk._get_proj()
        assert sdk._resolve_filter_concept_ids(proj, "FallbackTag")
        assert sdk._resolve_filter_kind_concept_ids(proj, "statement", entity_type="point")
        assert sdk._get_concept_resolver(proj).cache.resolve_by_label("FallbackTag")

        body = asyncio.run(
            hosted_api.list_points(
                kind="statement",
                tag="FallbackTag",
                limit=10,
                org={"legacy_full_access": True},
            )
        )
        assert [p["id"] for p in body["points"]] == [pt["id"]]
        assert body["truncated"] is False

        counts = record_serve.fallback_counts()
        assert counts == {record_serve.FALLBACK_RECORD_UNAVAILABLE: 6}

        # 3b. TimeoutError -> FALLBACK_RECORD_BOUND_MISS.
        record_serve.reset_fallback_counts()

        def _pg_timeout(*_a, **_kw):
            raise TimeoutError("statement timeout")

        monkeypatch.setattr(record_serve, "open_record", _pg_timeout)
        assert [r["id"] for r in sdk.search_knowledge(mode="tag", tag="FallbackTag")["results"]] == [pt["id"]]
        assert record_serve.fallback_counts() == {record_serve.FALLBACK_RECORD_BOUND_MISS: 1}

        # 3c. Unarmed scope (no DSN / tenant=None) -> FALLBACK_RECORD_TENANT_UNRESOLVED.
        record_serve.reset_fallback_counts()
        _arm_env(monkeypatch, record_serve.MODE_PREFER, with_dsn=False)
        _wire_hosted_list_points(monkeypatch, sdk=sdk, tenant=None)

        assert any(t["name"] == "FallbackTag" for t in sdk._list_tags())
        body_no_tenant = asyncio.run(
            hosted_api.list_points(
                kind="statement",
                tag="FallbackTag",
                limit=10,
                org={"legacy_full_access": True},
            )
        )
        assert [p["id"] for p in body_no_tenant["points"]] == [pt["id"]]
        assert record_serve.fallback_counts() == {
            record_serve.FALLBACK_RECORD_TENANT_UNRESOLVED: 2,
        }
    finally:
        sdk.close()


# ── 4. MODE_RECORD: serves Postgres only and fails closed without FalkorDB ───


def test_mode_record_fails_closed_without_reading_falkordb(
    tmp_path: Path, monkeypatch,
) -> None:
    """Under record mode, healthy Postgres succeeds and outage/unarmed scope fails closed."""
    store, ids = _build_populated_pg_store()
    _arm_env(monkeypatch, record_serve.MODE_RECORD, with_dsn=True)
    monkeypatch.setattr(record_serve, "open_record", store.open_connection)

    sdk = _make_sdk(tmp_path, "mode_record")
    sdk._record_tenant = TENANT
    poison = _PoisonedGraph("FalkorDB (record mode)")
    monkeypatch.setattr(sdk, "_get_proj", lambda: type("_P", (), {"g": poison})())
    try:
        # 4a. Healthy Postgres answers all surfaces with zero FalkorDB calls.
        sdk_opens = _wire_hosted_list_points(monkeypatch, sdk=None, tenant=TENANT)
        assert any(t["id"] == ids["child"] for t in sdk._list_tags())
        assert {r["id"] for r in sdk.search_knowledge(mode="tag", tag="AuthN")["results"]} == {
            "pt-grand", "pt-exact", "op-auth",
        }
        assert ids["custom_subkind"] in sdk._resolve_filter_kind_concept_ids(
            None, "statement", entity_type="point",
        )
        assert sdk._get_concept_resolver().cache.get_concept(ids["child"]) is not None
        body = asyncio.run(
            hosted_api.list_points(
                kind="statement", tag="AuthN", limit=10, org={"legacy_full_access": True},
            )
        )
        assert [p["id"] for p in body["points"]] == ["pt-exact", "pt-grand"]
        assert sdk_opens == []
        assert poison.calls == 0

        # 4b. Postgres outage -> fails closed without reading FalkorDB.
        def _pg_down(*_a, **_kw):
            raise record_serve.RecordUnavailable("pg unreachable")

        monkeypatch.setattr(record_serve, "open_record", _pg_down)

        with pytest.raises(record_serve.RecordUnavailable):
            sdk._list_tags()
        with pytest.raises(record_serve.RecordUnavailable):
            sdk.search_knowledge(mode="tag", tag="AuthN")
        with pytest.raises(record_serve.RecordUnavailable):
            sdk._resolve_filter_concept_ids(None, "AuthN")
        with pytest.raises(record_serve.RecordUnavailable):
            sdk._resolve_filter_kind_concept_ids(None, "statement", entity_type="point")
        with pytest.raises(record_serve.RecordUnavailable):
            sdk._get_concept_resolver()
        with pytest.raises(HTTPException) as exc_503:
            asyncio.run(
                hosted_api.list_points(
                    kind="statement", tag="AuthN", limit=10, org={"legacy_full_access": True},
                )
            )
        assert exc_503.value.status_code == 503
        assert poison.calls == 0

        # 4c. Unarmed scope (no DSN / unresolved tenant) -> fails closed without reading FalkorDB.
        _arm_env(monkeypatch, record_serve.MODE_RECORD, with_dsn=False)
        _wire_hosted_list_points(monkeypatch, sdk=None, tenant=None)

        with pytest.raises(record_serve.RecordServeError):
            sdk._list_tags()
        with pytest.raises(record_serve.RecordServeError):
            sdk.search_knowledge(mode="tag", tag="AuthN")
        with pytest.raises(record_serve.RecordServeError):
            sdk._resolve_filter_kind_concept_ids(None, "statement", entity_type="point")
        with pytest.raises(record_serve.RecordServeError):
            sdk._get_concept_resolver()
        with pytest.raises(HTTPException) as exc_500:
            asyncio.run(
                hosted_api.list_points(
                    kind="statement", tag="AuthN", limit=10, org={"legacy_full_access": True},
                )
            )
        assert exc_500.value.status_code == 500
        assert poison.calls == 0
    finally:
        sdk.close()
