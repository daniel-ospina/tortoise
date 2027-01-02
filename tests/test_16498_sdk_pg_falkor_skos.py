"""#16498 — Regression tests for the 4 Postgres-vs-FalkorDB SKOS inversions in ``tortoise/sdk.py``.

Covers:
1. P0 — Cache-fold denial across ``create_point``, ``update_point``, ``_create_entity``,
   ``_update_entity``, and ``register_source`` still journals ``ConceptSchemeUpserted`` /
   ``ConceptCreated`` / ``EntityTagged`` / ``EntityUntagged`` (valid for
   ``record_projection`` and ``rebuild_all``) while mutating zero FalkorDB state.
2. P0 — FalkorDB-evicted Points / Entities still resolve and journal SKOS Concepts and
   ``EntityTagged`` / ``EntityUntagged`` (reconciling against Postgres ``public.relation``)
   without failing on FalkorDB misses, while genuinely non-existent IDs stay refused.
3. P1 — ``_resolve_filter_kind_concept_ids`` unions ``proj_cache`` and ``reg_cache`` so
   downward subtype expansion works even when FalkorDB holds only a runtime Topic Concept,
   bridges runtime narrower sub-kinds, and honors live-graph deprecation overrides.
4. P1 — ``manage_source_trust(url, tier=...)`` falls back to the record for FalkorDB-evicted
   Sources even without cache-fold denial (syncing tier ``kindConceptId`` / preserving custom
   ``kindConceptId``), and still raises ``ValueError`` for genuinely missing Sources.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests._record_driver_doubles import Psycopg2ConnectionDouble  # noqa: E402
from tortoise import record_projection as rp  # noqa: E402
from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope  # noqa: E402
from tortoise.concept_cache import (  # noqa: E402
    DEFAULT_TOPIC_SCHEME_ID,
    DEFAULT_TOPIC_SCHEME_SLUG,
)
from tortoise.ids import deterministic_concept_id  # noqa: E402
from tortoise.projection import _live_write_scope  # noqa: E402
from tortoise.sdk import TortoiseSDK  # noqa: E402
from tortoise.skos_kind_resolver import (  # noqa: E402
    CORE_OBJECT_TYPES_SCHEME,
    SCHEME_IDS,
    resolve_kind_concept_id,
)


def _make_sdk(tmp_path: Path, name: str) -> tuple[TortoiseSDK, Path]:
    log_dir = tmp_path / f"{name}_events"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "events.jsonl"
    sdk = TortoiseSDK(
        str(tmp_path / f"{name}.db"),
        namespace=f"test_16498_{name}_{os.urandom(6).hex()}",
        event_log_path=str(log_path),
    )
    return sdk, log_path


def _read_jsonl(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _storage_denial() -> CacheFoldDenial:
    return CacheFoldDenial(
        dimension="graph_storage",
        used=200,
        limit=100,
        allowance=100,
        estimated=False,
        detail="storage cap reached",
    )


# ── 1. P0: Cache-fold denial across all 4 live write doors ───────────────────


def test_cache_fold_denial_journals_skos_and_tags_across_all_write_doors(
    tmp_path: Path,
) -> None:
    """Cache-denied writes emit SKOS + EntityTagged/Untagged and mutate zero FalkorDB state."""
    sdk, log_path = _make_sdk(tmp_path, "cache_denied_doors")
    try:
        denial = _storage_denial()

        with cache_fold_denial_scope(denial):
            pt = sdk._create_point(
                "statement", "Denied point claim", tags=["Alpha Topic", "Beta Topic"],
            )
            obj = sdk.create_entity(
                "object", "Denied Widget", objectKind="tool", tags=["Alpha Topic"],
            )["node"]
            subj = sdk.create_entity(
                "subject", "Denied Alice", subjectKind="naturalPerson", tags=["Alpha Topic"],
            )["node"]
            evt = sdk.create_entity(
                "event", "Denied Review", eventKind="decision",
                status="live", tags=["Alpha Topic"],
            )["node"]
            doc = sdk.create_entity(
                "document", "Denied Spec", documentKind="spec", tags=["Alpha Topic"],
            )["node"]
            src = sdk.register_source(
                "https://example.test/denied-src", "document", tags=["Alpha Topic"],
            )
            # Update tags under cache denial: remove Beta Topic, add Gamma Topic.
            sdk._update_point(pt["id"], tags=["Alpha Topic", "Gamma Topic"])
            # Update Source tags-only under cache denial: replace Alpha Topic with Delta Topic.
            sdk._update_entity(src["id"], tags=["Delta Topic"])

        # ZERO entity or SKOS nodes/edges mutated in FalkorDB across all cache-denied writes.
        g = sdk._get_proj().g
        for lbl in ("Point", "Object", "Subject", "Event", "Source", "Concept", "ConceptScheme"):
            assert g.ro_query(f"MATCH (n:{lbl}) RETURN count(n)").result_set[0][0] == 0
        assert g.ro_query("MATCH ()-[r:TAGGED]->() RETURN count(r)").result_set[0][0] == 0

        events = _read_jsonl(log_path)
        assert events, "expected journal events under cache-fold denial"

        # Every emitted SKOS/entity event plans cleanly through record_projection.
        plan = rp.replay_plan(events, org_id="org-1", graph_id="graph-1", position=False)
        sqls = [stmt.sql for stmt in plan]
        assert any("INSERT INTO public.concept " in s for s in sqls)
        assert any("INSERT INTO public.relation " in s and "'TAGGED'" in s for s in sqls)
        assert any("DELETE FROM public.relation " in s and "rel_type = 'TAGGED'" in s for s in sqls)

        cid_to_slug = {
            ev["id"]: ev["slug"]
            for ev in events
            if ev.get("type") == "ConceptCreated"
        }
        assert {"alpha topic", "beta topic", "gamma topic", "delta topic"} <= set(cid_to_slug.values())

        # Verify EntityTagged / EntityUntagged edge transitions for every write door.
        tagged_slugs: dict[tuple[str, str], set[str]] = {}
        untagged_slugs: dict[tuple[str, str], set[str]] = {}
        for ev in events:
            if ev.get("type") == "EntityTagged":
                key = (ev["entity_label"], ev["entity_id"])
                tagged_slugs.setdefault(key, set()).add(cid_to_slug.get(ev["concept_id"], ev["concept_id"]))
            elif ev.get("type") == "EntityUntagged":
                key = (ev["entity_label"], ev["entity_id"])
                untagged_slugs.setdefault(key, set()).add(cid_to_slug.get(ev["concept_id"], ev["concept_id"]))

        assert {"alpha topic", "beta topic", "gamma topic"} <= tagged_slugs[("Point", pt["id"])]
        assert "beta topic" in untagged_slugs[("Point", pt["id"])]
        assert "alpha topic" in tagged_slugs[("Object", obj["id"])]
        assert "alpha topic" in tagged_slugs[("Subject", subj["id"])]
        assert "alpha topic" in tagged_slugs[("Event", evt["id"])]
        assert "alpha topic" in tagged_slugs[("Source", doc["id"])]
        assert {"alpha topic", "delta topic"} <= tagged_slugs[("Source", src["id"])]
        assert "alpha topic" in untagged_slugs[("Source", src["id"])]

        # Replay restores all 5 entity layers with the exact final TAGGED sets.
        sdk._get_proj().rebuild_all(str(log_path.parent), confirm_destructive=True)
        pt_tags = {
            r[0]
            for r in g.ro_query(
                "MATCH (p:Point {id:$id})-[:TAGGED]->(c:Concept) RETURN c.slug",
                params={"id": pt["id"]},
            ).result_set
        }
        assert pt_tags == {"alpha topic", "gamma topic"}

        src_tags = {
            r[0]
            for r in g.ro_query(
                "MATCH (s:Source {id:$id})-[:TAGGED]->(c:Concept) RETURN c.slug",
                params={"id": src["id"]},
            ).result_set
        }
        assert src_tags == {"delta topic"}

        for label, eid in (
            ("Object", obj["id"]),
            ("Subject", subj["id"]),
            ("Event", evt["id"]),
            ("Source", doc["id"]),
        ):
            ent_tags = {
                r[0]
                for r in g.ro_query(
                    f"MATCH (e:{label} {{id:$id}})-[:TAGGED]->(c:Concept) RETURN c.slug",
                    params={"id": eid},
                ).result_set
            }
            assert ent_tags == {"alpha topic"}, f"replay lost TAGGED on {label} {eid}"
    finally:
        sdk.close()


# ── 2. P0: FalkorDB-evicted entities update tags cleanly in Postgres ─────────


def test_evicted_entities_update_tags_in_postgres_and_refuse_missing_ids(
    tmp_path: Path, monkeypatch,
) -> None:
    """Evicted Point/Object/Subject/Source tag updates reconcile against Postgres; missing IDs stay refused."""
    sdk, log_path = _make_sdk(tmp_path, "evicted_tags")
    try:
        pt = sdk._create_point("statement", "Evicted claim", tags=["Old Point Tag"])
        obj = sdk.create_entity("object", "Evicted Obj", objectKind="tool", tags=["Old Obj Tag"])["node"]
        subj = sdk.create_entity("subject", "Evicted Subj", subjectKind="naturalPerson", tags=["Old Subj Tag"])["node"]
        src = sdk.register_source("https://example.test/evicted-src", "document", tags=["Old Src Tag"])

        # In-memory Postgres truth store mirroring public.<table> + public.relation('TAGGED')
        # + public.concept from the real setup events.
        setup_events = _read_jsonl(log_path)
        pg_concepts: dict[str, str] = {
            ev["id"]: ev["slug"]
            for ev in setup_events
            if ev.get("type") == "ConceptCreated"
        }
        pg_nodes: dict[tuple[str, str], dict] = {
            ("Point", pt["id"]): {"id": pt["id"], "status": "live", "tags": ["Old Point Tag"]},
            ("Object", obj["id"]): {"id": obj["id"], "name": "Evicted Obj", "tags": ["Old Obj Tag"]},
            ("Subject", subj["id"]): {"id": subj["id"], "name": "Evicted Subj", "tags": ["Old Subj Tag"]},
            ("Source", src["id"]): {"id": src["id"], "url": "https://example.test/evicted-src", "sourceKind": "document"},
        }
        pg_tagged: set[tuple[str, str, str]] = {
            (ev["entity_label"], ev["entity_id"], ev["concept_id"])
            for ev in setup_events
            if ev.get("type") == "EntityTagged"
        }

        class _FakeCur:
            def __init__(self, conn_ref) -> None:
                self._conn = conn_ref
                self._rows: list = []

            def execute(self, sql: str, params=()):
                if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
                    self._conn.tenant_org_id = params[0] if params else None
                    self._rows = []
                    return
                if sql == rp.TENANT_SCOPE_SQL:
                    self._rows = [(self._conn.tenant_org_id, False)]
                    return
                if "FROM public.relation" in sql:
                    # Enforce relation_app_tenant RLS: unscoped reads return ZERO rows.
                    if self._conn.tenant_org_id != "org-1":
                        self._rows = []
                        return
                    rel_type = params[2]
                    src_key = params[3]
                    src_label = params[4] if len(params) > 4 else None
                    if rel_type == "TAGGED":
                        self._rows = [
                            (cid,)
                            for (lbl, eid, cid) in sorted(pg_tagged)
                            if eid == src_key and (src_label is None or lbl == src_label)
                        ]
                    else:
                        self._rows = []
                elif "FROM public.source" in sql:
                    # Enforce source_app_tenant RLS: unscoped reads return ZERO rows.
                    if self._conn.tenant_org_id != "org-1":
                        self._rows = []
                        return
                    cands = set(params[2]) if len(params) > 2 else set()
                    hit = next(
                        (
                            eid
                            for (lbl, eid), props in pg_nodes.items()
                            if lbl == "Source" and (eid in cands or props.get("url") in cands)
                        ),
                        None,
                    )
                    self._rows = [(hit,)] if hit else []
                else:
                    self._rows = []

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def close(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _FakeConn(Psycopg2ConnectionDouble):
            def __init__(self) -> None:
                self.tenant_org_id: str | None = None

            def cursor(self):
                return _FakeCur(self)

            def close(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        @contextlib.contextmanager
        def _fake_open_pg():
            yield _FakeConn()

        def _fake_read_node(_conn, *, org_id, graph_id, label, key):
            hit = pg_nodes.get((label, key))
            return dict(hit) if hit is not None else None

        # Wire Postgres scope & mirror EntityTagged/Untagged events into pg_tagged.
        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))
        monkeypatch.setattr(sdk, "_open_pg_record", _fake_open_pg)
        monkeypatch.setattr("tortoise.record_serve.read_node", _fake_read_node)

        orig_emit = sdk._emit_event

        def _tracking_emit(etype: str, *args, **kwargs):
            res = orig_emit(etype, *args, **kwargs)
            if etype == "ConceptCreated" and isinstance(kwargs.get("id"), str):
                pg_concepts[kwargs["id"]] = str(kwargs.get("slug") or "")
            elif etype == "EntityTagged":
                pg_tagged.add((kwargs["entity_label"], kwargs["entity_id"], kwargs["concept_id"]))
            elif etype == "EntityUntagged":
                pg_tagged.discard((kwargs["entity_label"], kwargs["entity_id"], kwargs["concept_id"]))
            return res

        monkeypatch.setattr(sdk, "_emit_event", _tracking_emit)

        def _pg_tag_slugs(label: str, eid: str) -> set[str]:
            return {
                pg_concepts.get(cid, cid)
                for (lbl, ent_id, cid) in pg_tagged
                if lbl == label and ent_id == eid
            }

        # Evict EVERY entity + Concept from FalkorDB (simulating cold cache eviction).
        proj = sdk._get_proj()
        with _live_write_scope("test_evict"):
            proj.g.query("MATCH (n) WHERE NOT n:Meta DETACH DELETE n", confirm_destructive=True)
        assert proj.g.ro_query("MATCH (n) WHERE NOT n:Meta RETURN count(n)").result_set[0][0] == 0

        # 1. Evicted Point tag update via _update_point.
        sdk._update_point(pt["id"], tags=["New Point Tag"])
        assert _pg_tag_slugs("Point", pt["id"]) == {"new point tag"}

        # 2. Evicted Object + Source (tags-only) updates via _update_entity.
        obj_res = sdk._update_entity(obj["id"], tags=["New Obj Tag"])
        assert obj_res.get("id") == obj["id"]
        assert _pg_tag_slugs("Object", obj["id"]) == {"new obj tag"}

        src_res = sdk._update_entity(src["id"], tags=["New Src Tag"])
        assert src_res.get("id") == src["id"]
        assert _pg_tag_slugs("Source", src["id"]) == {"new src tag"}

        # 3. Direct _sync_entity_tags on an evicted Subject.
        sync_res = sdk._sync_entity_tags(
            proj, "Subject", subj["id"], ["New Subj Tag"], emit=True,
        )
        assert sync_res["matched"] is True
        assert _pg_tag_slugs("Subject", subj["id"]) == {"new subj tag"}

        # Zero orphan entity / Concept nodes stranded in FalkorDB.
        for lbl in ("Point", "Object", "Subject", "Event", "Source", "Concept", "ConceptScheme"):
            assert proj.g.ro_query(f"MATCH (n:{lbl}) RETURN count(n)").result_set[0][0] == 0

        # 3b. Evicted _update_entity refuses loudly when the record write fails
        #     instead of reporting success for a write in neither store (P1-3).
        monkeypatch.setattr(sdk, "_journal_entity_mutation", lambda *a, **kw: False)
        with pytest.raises(Exception, match=r"did not land|write_not_landed|update_entity"):
            sdk._update_entity(obj["id"], name="Must Not Silently Succeed", tags=["Should Fail"])
        monkeypatch.undo()
        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))
        monkeypatch.setattr(sdk, "_open_pg_record", _fake_open_pg)
        monkeypatch.setattr("tortoise.record_serve.read_node", _fake_read_node)
        monkeypatch.setattr(sdk, "_emit_event", _tracking_emit)

        # 4. Negative control: genuinely non-existent IDs emit ZERO SKOS or tag events.
        before_count = len(_read_jsonl(log_path))
        assert sdk._update_point("pt_missing_16498", tags=["Ghost Topic"]) == {}
        assert sdk._update_entity("obj_missing_16498", tags=["Ghost Topic"]) == {}
        miss_sync = sdk._sync_entity_tags(
            proj, "Object", "obj_missing_16498", ["Ghost Topic"], emit=True,
        )
        assert miss_sync["matched"] is False
        assert len(_read_jsonl(log_path)) == before_count
    finally:
        sdk.close()


# ── 3. P1: _resolve_filter_kind_concept_ids unions proj_cache + reg_cache ────


def test_resolve_filter_kind_concept_ids_unions_proj_and_reg_caches(
    tmp_path: Path,
) -> None:
    """Kind filter expansion works with only 1 Topic Concept in FalkorDB, bridges runtime sub-kinds, and respects deprecation."""
    sdk, _ = _make_sdk(tmp_path, "kind_union")
    try:
        proj = sdk._get_proj()
        # Seed ONLY 1 runtime Topic Concept (unseeded Type Schemes in FalkorDB).
        c_solo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "solo-topic")
        with _live_write_scope("test_solo_topic"):
            proj.apply({
                "type": "ConceptSchemeUpserted",
                "id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "role": "topic",
                "governance_mode": "open",
            })
            proj.apply({
                "type": "ConceptCreated",
                "id": c_solo,
                "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                "scheme_role": "topic",
                "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "slug": "solo-topic",
                "pref_label": "Solo Topic",
                "status": "live",
                "origin": "runtime",
            })
        assert proj.g.ro_query("MATCH (c:Concept) RETURN count(c)").result_set[0][0] == 1

        c_workitem = resolve_kind_concept_id("WorkItem", table="object")
        c_dev_issue = resolve_kind_concept_id("dev:issue", table="object")
        c_dev_pr = resolve_kind_concept_id("dev:pullRequest", table="object")
        c_pm_card = resolve_kind_concept_id("pm:card", table="object")
        c_dev_risk = resolve_kind_concept_id("dev:risk", table="object")
        assert all((c_workitem, c_dev_issue, c_dev_pr, c_pm_card, c_dev_risk))

        # 1. Unseeded Type Schemes + 1 Topic Concept still expands WorkItem / core:Object subtypes via reg_cache.
        wi_expanded = set(
            sdk._resolve_filter_kind_concept_ids(proj, "WorkItem", entity_type="object")
        )
        assert {c_workitem, c_dev_issue, c_dev_pr, c_pm_card} <= wi_expanded

        obj_expanded = set(
            sdk._resolve_filter_kind_concept_ids(proj, "core:Object", entity_type="object")
        )
        assert {c_workitem, c_dev_issue, c_dev_pr, c_pm_card, c_dev_risk} <= obj_expanded

        # 2. Bridge reg_cache -> proj_cache: add a runtime sub-kind under dev:issue (without seeding WorkItem)
        #    AND mark dev:risk deprecated in proj_cache.
        obj_scheme_id = SCHEME_IDS[CORE_OBJECT_TYPES_SCHEME]
        c_sub_issue = deterministic_concept_id(CORE_OBJECT_TYPES_SCHEME, "acme:subIssue")
        with _live_write_scope("test_kind_union"):
            proj.apply({
                "type": "ConceptSchemeUpserted",
                "id": obj_scheme_id,
                "slug": CORE_OBJECT_TYPES_SCHEME,
                "role": "kind",
                "governance_mode": "governed",
            })
            proj.apply({
                "type": "ConceptCreated",
                "id": c_dev_issue,
                "scheme_id": obj_scheme_id,
                "scheme_role": "kind",
                "scheme_slug": CORE_OBJECT_TYPES_SCHEME,
                "slug": "dev:issue",
                "pref_label": "Issue",
                "status": "live",
                "origin": "pack",
            })
            proj.apply({
                "type": "ConceptCreated",
                "id": c_sub_issue,
                "scheme_id": obj_scheme_id,
                "scheme_role": "kind",
                "scheme_slug": CORE_OBJECT_TYPES_SCHEME,
                "slug": "acme:subIssue",
                "pref_label": "Sub Issue",
                "status": "live",
                "origin": "runtime",
            })
            proj.apply({
                "type": "ConceptLinked",
                "src_id": c_sub_issue,
                "rel_type": "BROADER",
                "tgt_id": c_dev_issue,
            })
            proj.apply({
                "type": "ConceptCreated",
                "id": c_dev_risk,
                "scheme_id": obj_scheme_id,
                "scheme_role": "kind",
                "scheme_slug": CORE_OBJECT_TYPES_SCHEME,
                "slug": "dev:risk",
                "pref_label": "Risk",
                "status": "deprecated",
                "origin": "pack",
            })

        wi_bridged = set(
            sdk._resolve_filter_kind_concept_ids(proj, "WorkItem", entity_type="object")
        )
        assert c_sub_issue in wi_bridged, "runtime narrower sub-kind must be included via WorkItem -> dev:issue -> acme:subIssue"

        obj_with_dep = set(
            sdk._resolve_filter_kind_concept_ids(proj, "core:Object", entity_type="object")
        )
        assert c_sub_issue in obj_with_dep
        assert c_dev_risk not in obj_with_dep, "deprecated Concept in live proj_cache must not be resurrected by reg_cache"
        # Deprecating an intermediate parent in proj_cache must NOT resurrect
        # its children via reg_cache (P2-2).
        c_interface = resolve_kind_concept_id("product-strategy:interface", table="object")
        c_dev_api = resolve_kind_concept_id("dev:api", table="object")
        if c_interface and c_dev_api:
            with _live_write_scope("test_dep_parent"):
                proj.apply({
                    "type": "ConceptCreated",
                    "id": c_interface,
                    "scheme_id": obj_scheme_id,
                    "scheme_role": "kind",
                    "scheme_slug": CORE_OBJECT_TYPES_SCHEME,
                    "slug": "product-strategy:interface",
                    "pref_label": "Interface",
                    "status": "deprecated",
                    "origin": "pack",
                })
            obj_after_dep_parent = set(
                sdk._resolve_filter_kind_concept_ids(proj, "core:Object", entity_type="object")
            )
            assert c_interface not in obj_after_dep_parent
            assert c_dev_api not in obj_after_dep_parent, (
                "children of a parent deprecated in live proj_cache must not leak via reg_cache"
            )
    finally:
        sdk.close()


# ── 4. P1: manage_source_trust works for FalkorDB-evicted Sources ────────────


def test_manage_source_trust_succeeds_for_evicted_source_without_cache_denial(
    tmp_path: Path, monkeypatch,
) -> None:
    """Normal-mode manage_source_trust updates evicted Sources via RLS-scoped Postgres and JSONL fallback."""
    sdk, log_path = _make_sdk(tmp_path, "evicted_source_trust")
    try:
        proj = sdk._get_proj()
        t1 = resolve_kind_concept_id("T1", table="source")
        custom_cid = deterministic_concept_id("core:sourceTypes", "core:conversation")
        assert t1 and custom_cid and t1 != custom_cid

        url_tier = "https://example.test/evicted-tier"
        url_custom = "https://example.test/evicted-custom"
        src_tier = sdk.register_source(url_tier, "T2", title="Evicted tier source")
        sdk.register_source(
            url_custom, "T2", title="Evicted custom source", kindConceptId=custom_cid,
        )

        # Evict both Sources from FalkorDB (no cache-fold denial active).
        with _live_write_scope("test_evict_sources"):
            proj.g.query("MATCH (s:Source) DETACH DELETE s")
        assert proj.g.ro_query("MATCH (s:Source) RETURN count(s)").result_set[0][0] == 0

        # Verify hosted Postgres RLS-scoped lookup succeeds for evicted Source (P1-2).
        class _RlsSourceCur:
            def __init__(self, conn_ref) -> None:
                self._conn = conn_ref
                self._rows: list = []

            def execute(self, sql: str, params=()):
                if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
                    self._conn.tenant_org_id = params[0] if params else None
                    self._rows = []
                elif sql == rp.TENANT_SCOPE_SQL:
                    self._rows = [(self._conn.tenant_org_id, False)]
                elif "FROM public.source" in sql:
                    if self._conn.tenant_org_id != "org-1":
                        self._rows = []
                    elif url_tier in set(params[2]):
                        self._rows = [(src_tier["id"],)]
                    else:
                        self._rows = []
                else:
                    self._rows = []

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def close(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _RlsSourceConn(Psycopg2ConnectionDouble):
            def __init__(self) -> None:
                self.tenant_org_id: str | None = None

            def cursor(self):
                return _RlsSourceCur(self)

            def close(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        @contextlib.contextmanager
        def _fake_pg_source():
            yield _RlsSourceConn()

        def _fake_read_src(_conn, *, org_id, graph_id, label, key):
            if label == "Source" and key == src_tier["id"]:
                return {
                    "id": src_tier["id"],
                    "url": url_tier,
                    "sourceKind": "T2",
                    "kindConceptId": resolve_kind_concept_id("T2", table="source"),
                }
            return None

        with monkeypatch.context() as mp:
            mp.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))
            mp.setattr(sdk, "_open_pg_record", _fake_pg_source)
            mp.setattr("tortoise.record_serve.read_node", _fake_read_src)
            res_tier = sdk.manage_source_trust(url_tier, tier="T1")
        assert res_tier["credibilityTier"] == "T1"
        assert res_tier["url"] == url_tier

        res_custom = sdk.manage_source_trust(url_custom, tier="T1")
        assert res_custom["credibilityTier"] == "T1"
        assert res_custom["url"] == url_custom

        # Truly non-existent Source still raises ValueError.
        with pytest.raises(ValueError, match="does not exist"):
            sdk.manage_source_trust("https://example.test/never-existed-16498", tier="T1")

        # Rebuild proves the tier + kindConceptId mutations landed durably in the record.
        proj.rebuild_all(str(log_path.parent), confirm_destructive=True)
        row_tier = proj.g.ro_query(
            "MATCH (s:Source {url:$url}) RETURN s.sourceKind, s.credibilityTier, s.kindConceptId",
            params={"url": url_tier},
        ).result_set
        assert row_tier == [["T1", "T1", t1]]

        row_custom = proj.g.ro_query(
            "MATCH (s:Source {url:$url}) RETURN s.sourceKind, s.credibilityTier, s.kindConceptId",
            params={"url": url_custom},
        ).result_set
        assert row_custom == [["T1", "T1", custom_cid]]
    finally:
        sdk.close()
