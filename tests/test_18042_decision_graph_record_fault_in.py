"""#18042 — a decision view whose hot subgraph was evicted is faulted in from the record.

``GET /v1/sense-making/decisions/{id}`` projected the decision argument graph
from the hot FalkorDB cache only. Under the eviction sweep
(``TORTOISE_PROJECTION_EVICTION_ARMED=1`` + ``TORTOISE_RESIDENCY=1``, a
PARTIAL residency declaration) the evicted options / criteria / operators were
simply absent, so the route answered a HOLLOW decision — ``nodes=[]``,
``edges=[]``, half the options — while the authoritative record still held
every row, and ``projection_status`` honestly said
``eviction_partial_cache``.

The residency marker's own rule (§17.2/§17.3): under a partial declaration a
zero-hit answer is a RESIDENCY MISS, never a finding of absence. So the record
is asked (read-only) and the missing rows are faulted in, with the answer
labelled ``residency: faulted-in`` while ``projection_status`` keeps reporting
the CACHE's real state.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest

from tortoise.projection import _live_write_scope
from tortoise.sdk import TortoiseSDK

_EPISTEMIC_LABELS = ("Point", "Subject", "Object", "Event", "Source")


def _evict_from_falkor(sdk: TortoiseSDK, ids: list[str]) -> None:
    """Delete *ids* ONLY from the derived FalkorDB cache (simulating eviction)."""
    proj = sdk._get_proj()
    with _live_write_scope("test_18042_evict"):
        for label in _EPISTEMIC_LABELS:
            if label == "Source":
                proj.g.query(
                    "MATCH (n:Source) WHERE n.id IN $ids OR n.url IN $ids DETACH DELETE n",
                    params={"ids": list(ids)},
                )
            elif label == "Event":
                proj.g.query(
                    "MATCH (n:Event) WHERE n.id IN $ids OR n.eventId IN $ids DETACH DELETE n",
                    params={"ids": list(ids)},
                )
            else:
                proj.g.query(
                    f"MATCH (n:{label}) WHERE n.id IN $ids DETACH DELETE n",
                    params={"ids": list(ids)},
                )


@pytest.fixture()
def journal_sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "test_18042.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield sdk
    finally:
        sdk.close()


def _seed_decision(sdk: TortoiseSDK) -> dict[str, str]:
    goal = sdk.create_entity(
        "object", "Keep hosted reads sub-second", objectKind="core:goal",
    )["node"]["id"]
    dec = sdk.create_entity("event", "Pick cache strategy", eventKind="decision")["node"]["id"]
    opt_a = sdk.create_entity("object", "Partial hot cache", objectKind="core:Project")["node"]["id"]
    opt_b = sdk.create_entity("object", "Full resident cache", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt_a, dec)
    sdk.link_entities("consideredIn", opt_b, dec)
    sdk.link_entities("addresses", opt_a, goal, direction="->")
    # Seed a stored structural edge. The SDK routes new dependsOn links
    # through a coherence operator.
    sdk._emit_event(
        "DirectEdgeCreated", id=f"{opt_a}->{opt_b}:dependsOn",
        src=opt_a, tgt=opt_b, edge_type="dependsOn",
        source_label="Object", target_label="Object",
        label="requiresApproval", direction="->",
    )
    with _live_write_scope("test_18042_structural_edge"):
        sdk._get_proj().g.query(
            "MATCH (a:Object {id:$src}), (b:Object {id:$tgt}) "
            "CREATE (a)-[:dependsOn {label:'requiresApproval', direction:'->'}]->(b)",
            params={"src": opt_a, "tgt": opt_b},
        )
    claim = sdk.create_entity("point", "Evicted criteria stay authoritative", status="live")["node"]["id"]
    sdk._set_point_baseline(claim, 9.0, 1.0, source="set-by-author")
    op_sup = sdk.link_entities("supports", claim, opt_a, operator=True, direction="->")
    op_ref = sdk.link_entities("refutes", claim, opt_b, operator=True, direction="->")
    sdk._mitigate_operator(
        op_sup["id"],
        "Failover drill only tested read replicas",
        charge="decrease", magnitude="strong", credibility="medium",
    )
    sdk._compute_confidence(require_calibration=False)
    return {
        "goal": goal,
        "decision": dec,
        "opt_a": opt_a,
        "opt_b": opt_b,
        "claim": claim,
        "op_sup": op_sup["id"],
        "op_ref": op_ref["id"],
    }


def _topology(graph: dict) -> dict:
    """The payload's topology and pricing: what must match between cache and record."""
    return {
        "options": sorted(o["option_id"] for o in graph["options"]),
        "nodes": sorted((n["id"], n["role"], n["kind"]) for n in graph["nodes"]),
        "edges": sorted(
            (
                e["from_id"], e["to_id"], e["predicate"], e["mechanism"],
                e["direction"], e["operator_id"], e["edge_class"],
                e["signal_label"], round(float(e["argument_weight"]), 4),
                tuple(sorted(
                    (m["id"], m["charge"], m["magnitude"],
                     round(float(m["effective_factor"]), 4))
                    for m in (e.get("mitigations") or [])
                )),
            )
            for e in graph["edges"]
        ),
        "affected_goals": sorted(g["id"] for g in graph["affected_goals"]),
        "sources": sorted(s["id"] for s in graph["sources"]),
    }


def _assert_custom_structural_link(graph, ids):
    links = [
        e for e in graph["edges"]
        if e["from_id"] == ids["opt_a"] and e["to_id"] == ids["opt_b"]
        and e["mechanism"] == "dependsOn"
    ]
    assert len(links) == 1
    edge = links[0]
    assert edge["predicate"] == "requiresApproval"
    assert edge["edge_class"] == "structural"
    assert edge["direction"] == "->"
    assert edge["argument_weight"] == 0


def test_evicted_decision_graph_faults_in_from_the_record(journal_sdk, monkeypatch):
    sdk = journal_sdk
    ids = _seed_decision(sdk)
    from tortoise.sense_making import decision_argument_graph

    healthy = decision_argument_graph(sdk, ids["decision"])
    assert set(_topology(healthy)["options"]) == {ids["opt_a"], ids["opt_b"]}
    assert healthy.get("residency") is None
    _assert_custom_structural_link(healthy, ids)

    # The eviction that produced the hollow decision: options, criterion,
    # operators and goal all gone from the hot cache; the decision Event stays.
    _evict_from_falkor(sdk, [
        ids["opt_a"], ids["opt_b"], ids["claim"], ids["goal"],
        ids["op_sup"], ids["op_ref"],
    ])
    sdk._mark_cache_skipped_write()
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")

    from tortoise import record_serve as rs

    rs.reset_fallback_counts()
    # Before the fix this answered options=[] / nodes=[] / edges=[].
    faulted = decision_argument_graph(sdk, ids["decision"])
    assert _topology(faulted) == _topology(healthy)
    assert faulted["residency"] == "faulted-in"
    # #13103 wire pair + counted fallback for the faulted-in answer.
    assert faulted["servedFrom"] == "record"
    assert faulted["fallbackReason"] == rs.FALLBACK_NOT_RESIDENT
    assert rs.fallback_counts().get(rs.FALLBACK_NOT_RESIDENT) == 1
    # The record is authoritative for the ontology row, not the derived cache
    # state: the criterion reads its authored baseline ("Starting estimate"),
    # never a fabricated `measured` belief.
    criterion = next(n for n in faulted["nodes"] if n["id"] == ids["claim"])
    assert criterion["role"] == "claim"
    assert criterion["ep_state"] == "baseline"
    assert criterion["belief"] == pytest.approx(0.9)
    # The argument edges are restored with their mechanisms, directions and
    # mitigation payloads.
    by_op = {e["operator_id"]: e for e in faulted["edges"] if e["operator_id"]}
    assert set(by_op) == {ids["op_sup"], ids["op_ref"]}
    assert by_op[ids["op_sup"]]["mechanism"] == "IMPL"
    assert by_op[ids["op_ref"]]["mechanism"] == "NAND"
    assert by_op[ids["op_sup"]]["mitigations"][0]["magnitude"] == "strong"

    # projection_status stays an HONEST reading of the cache (#16988): the
    # cache really is partial, so the response says so, and labels the payload
    # itself as faulted in rather than flipping the banner to healthy.
    from tortoise.sense_making_health import declaration_is_partial, projection_status

    assert declaration_is_partial(sdk) is True
    assert projection_status(sdk=sdk, org={"org_id": "test_18042"}) == {
        "healthy": False,
        "cache_degraded": False,
        "partial_cache": True,
        "reason": "eviction_partial_cache",
    }


def test_hot_complete_decision_view_is_unchanged_without_a_record_source(journal_sdk):
    """No record armed (no cache-skip mark) → the hot read answers as before."""
    sdk = journal_sdk
    ids = _seed_decision(sdk)
    from tortoise.sense_making import decision_argument_graph

    healthy = decision_argument_graph(sdk, ids["decision"])
    assert sdk._truth_store_source() is None
    assert healthy.get("residency") is None
    assert len(healthy["options"]) == 2
    assert any(e["operator_id"] == ids["op_sup"] for e in healthy["edges"])


def test_missing_option_is_not_fabricated_when_the_record_lacks_it(journal_sdk, monkeypatch):
    """A genuinely absent option stays absent — the record fills gaps, not invents."""
    sdk = journal_sdk
    ids = _seed_decision(sdk)
    from tortoise.sense_making import decision_argument_graph

    # The option is still a ranked candidate (the ranking seam is fed the
    # pre-deletion row set): this exercises a metadata miss, not a candidate
    # that was already dropped from the ranking.
    ranking = sdk._rank_options(ids["decision"])
    assert ids["opt_b"] in {r["option_id"] for r in ranking["options"]}

    _evict_from_falkor(sdk, [ids["opt_a"], ids["opt_b"], ids["claim"]])
    sdk._mark_cache_skipped_write()
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")

    # Delete one option from BOTH stores: the record cannot supply it either.
    proj = sdk._get_proj()
    with _live_write_scope("test_18042_delete_option"):
        proj.g.query(
            "MATCH (n:Object {id:$id}) DETACH DELETE n", params={"id": ids["opt_b"]},
        )
    # Rewrite the journal without opt_b's registration so the record lacks it too.
    journal = Path(sdk._event_log_path)
    kept = [
        line for line in journal.read_text(encoding="utf-8").splitlines()
        if line.strip() and ids["opt_b"] not in line
    ]
    journal.write_text("\n".join(kept) + "\n", encoding="utf-8")
    monkeypatch.setattr(sdk, "_rank_options", lambda _did, **_kw: ranking)

    graph = decision_argument_graph(sdk, ids["decision"])
    option_ids = {o["option_id"] for o in graph["options"]}
    assert ids["opt_a"] in option_ids
    assert ids["opt_b"] not in option_ids
    # The criterion still faults in, so the view is not hollow.
    assert any(n["id"] == ids["claim"] for n in graph["nodes"])
    assert graph["residency"] == "faulted-in"


def test_complete_declaration_cache_cannot_hide_a_partial_eviction(journal_sdk, monkeypatch):
    """A cached COMPLETE declaration must not keep serving a hollow graph after eviction."""
    sdk = journal_sdk
    ids = _seed_decision(sdk)
    from tortoise.sense_making import decision_argument_graph

    # Mark the journal record-backed BEFORE residency is armed so the initial
    # healthy read sees a COMPLETE declaration and populates the short-TTL cache.
    sdk._mark_cache_skipped_write()
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    healthy = decision_argument_graph(sdk, ids["decision"])
    assert healthy.get("residency") is None

    # Evict ONLY the argument rows: decision Event and both options stay
    # resident, so the fault-in decision depends entirely on the declaration.
    _evict_from_falkor(sdk, [ids["claim"], ids["op_sup"], ids["op_ref"]])
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)

    faulted = decision_argument_graph(sdk, ids["decision"])
    assert _topology(faulted) == _topology(healthy)
    assert faulted["residency"] == "faulted-in"


def test_record_relation_failure_after_option_hydration_is_not_a_hollow_success(
    journal_sdk, monkeypatch,
):
    """A record relation read failure propagates instead of returning an incomplete 200."""
    import types

    from tortoise import record_serve
    from tortoise import sense_making as sm

    sdk = journal_sdk
    ids = _seed_decision(sdk)
    store = _FakePgStore()
    store.from_graph(sdk)

    class _RelationFailingCursor(_FakePgCursor):
        def execute(self, sql, params=()):
            if "AND (src_key = ANY(%s) OR tgt_key = ANY(%s))" in " ".join(sql.split()):
                raise RuntimeError("relation read failed")
            return super().execute(sql, params)

    class _Conn:
        def cursor(self):
            return _RelationFailingCursor(store)

        def close(self):
            return None

    @contextlib.contextmanager
    def _scoped(_org_id):
        yield _Conn(), _RelationFailingCursor(store)

    pg_sdk = types.SimpleNamespace(
        _scoped_pg_record=_scoped,
        _lookup_nodes_by_label_in_record=lambda *a, **k: {},
        _journal_truth_snapshot=sdk._journal_truth_snapshot,
    )
    monkeypatch.setattr(
        sm, "_decision_record_source",
        lambda _sdk: sm._DecisionRecordSource(pg_sdk, "pg", ("org-1", "graph-1")),
    )
    # Option metadata hydrates successfully from the record; the relation arm
    # is the leg that fails.
    monkeypatch.setattr(
        record_serve, "read_nodes_batch",
        lambda conn, *, org_id, graph_id, label, keys, cur=None, **kw: {
            key: dict(store.nodes[(label, key)])
            for key in keys if (label, key) in store.nodes
        },
    )
    _evict_from_falkor(sdk, [ids["opt_a"], ids["opt_b"], ids["claim"]])
    sdk._mark_cache_skipped_write()
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)

    with pytest.raises(RuntimeError, match="relation read failed"):
        sm.decision_argument_graph(sdk, ids["decision"])


def test_route_decision_view_is_complete_under_eviction_partial_cache(tmp_path, monkeypatch):
    """The HTTP route keeps projection_status honest AND returns the full graph."""
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as ha
    from tortoise.hosted_api import app, get_current_org_session_ungated

    db_file = str(tmp_path / "sm_18042.db")
    events = tmp_path / "events"
    events.mkdir()
    event_log = str(events / "events.jsonl")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = ha.TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs.setdefault("db_path", db_file)
        # `_make_sdk` passes event_log_path=None when no base dir is set.
        if not kwargs.get("event_log_path"):
            kwargs["event_log_path"] = event_log
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)
    org = {
        "org_id": "test_18042",
        "key_id": "test-18042-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "test_18042",
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000018042",
        "membership_role": "owner",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }

    async def _override_org():
        return dict(org)

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)
    seed = TortoiseSDK(db_path=db_file, event_log_path=event_log, namespace="test_18042")
    try:
        ids = _seed_decision(seed)
        _evict_from_falkor(seed, [
            ids["opt_a"], ids["opt_b"], ids["claim"], ids["goal"],
            ids["op_sup"], ids["op_ref"],
        ])
        seed._mark_cache_skipped_write()
        from tortoise.projection_eviction import _declare_partial_residency

        _declare_partial_residency(seed._get_proj().g)
        seed.close()
        seed = None
        monkeypatch.setenv("TORTOISE_RESIDENCY", "1")

        resp = client.get(f"/v1/sense-making/decisions/{ids['decision']}")
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["projection_status"] == {
            "healthy": False,
            "cache_degraded": False,
            "partial_cache": True,
            "reason": "eviction_partial_cache",
        }
        assert payload["residency"] == "faulted-in"
        assert {o["option_id"] for o in payload["options"]} == {ids["opt_a"], ids["opt_b"]}
        assert any(n["id"] == ids["claim"] for n in payload["nodes"])
        mechanisms = {
            (e["operator_id"], e["mechanism"])
            for e in payload["edges"] if e.get("operator_id")
        }
        assert (ids["op_sup"], "IMPL") in mechanisms
        assert (ids["op_ref"], "NAND") in mechanisms
    finally:
        if seed is not None:
            seed.close()
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def test_evicted_decision_event_itself_faults_in_from_the_record(journal_sdk, monkeypatch):
    """A decision Event the cache lost is read from the record, not a 404."""
    sdk = journal_sdk
    ids = _seed_decision(sdk)
    from tortoise.sense_making import decision_argument_graph

    healthy = decision_argument_graph(sdk, ids["decision"])
    _evict_from_falkor(sdk, [
        ids["decision"], ids["opt_a"], ids["opt_b"], ids["claim"],
        ids["op_sup"], ids["op_ref"],
    ])
    sdk._mark_cache_skipped_write()
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")

    faulted = decision_argument_graph(sdk, ids["decision"])
    assert faulted["decision"]["id"] == ids["decision"]
    assert _topology(faulted) == _topology(healthy)
    assert faulted["residency"] == "faulted-in"


def test_record_read_failure_is_not_reported_as_missing_decision(journal_sdk, monkeypatch):
    """A record that cannot answer is a 5xx, never a false "Decision not found" 404."""
    import types

    from tortoise import sense_making as sm

    sdk = journal_sdk
    ids = _seed_decision(sdk)
    _evict_from_falkor(sdk, [ids["decision"]])
    sdk._mark_cache_skipped_write()

    @contextlib.contextmanager
    def _broken_scoped(_org_id):
        raise RuntimeError("record down")
        yield  # pragma: no cover

    pg_sdk = types.SimpleNamespace(_scoped_pg_record=_broken_scoped)
    monkeypatch.setattr(
        sm, "_decision_record_source",
        lambda _sdk: sm._DecisionRecordSource(pg_sdk, "pg", ("org-1", "graph-1")),
    )
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")

    with pytest.raises(RuntimeError, match="record down"):
        sm.decision_argument_graph(sdk, ids["decision"])


class _FakePgStore:
    """A tiny Postgres-shaped record for the PG arm of #18042."""

    def __init__(self):
        self.nodes: dict[tuple[str, str], dict] = {}
        self.relations: list[dict] = []
        self.events: dict[str, tuple[str, str, str]] = {}

    def from_graph(self, sdk: TortoiseSDK) -> None:
        g = sdk._get_proj().g
        coords: dict[tuple[str, str], tuple[str, str]] = {}
        for row in g.ro_query(
            "MATCH (n) WHERE NOT n:Meta AND NOT n:Tag AND NOT n:GraphEvent "
            "AND NOT n:Concept AND NOT n:ConceptScheme "
            "RETURN labels(n), properties(n)"
        ).result_set:
            labels, props = row[0] or [], dict(row[1] or {})
            label = next((lbl for lbl in labels if lbl in _EPISTEMIC_LABELS), None)
            if label is None:
                continue
            key = props.get("id") or props.get("eventId") or props.get("url")
            if not isinstance(key, str) or not key:
                continue
            self.nodes[(label, key)] = props
            coords[(label, str(props.get("id") or key))] = (label, key)
            if label == "Event":
                for alias in (props.get("id"), props.get("eventId")):
                    if isinstance(alias, str) and alias:
                        self.events[alias] = (
                            key, str(props.get("id") or key),
                            str(props.get("eventId") or key),
                        )
        for row in g.ro_query(
            "MATCH (a)-[r]->(b) "
            "RETURN labels(a), properties(a), properties(r), type(r), "
            "       labels(b), properties(b)"
        ).result_set:
            a_labels, a_props, r_props, r_type, b_labels, b_props = row
            a_props, r_props, b_props = (
                dict(a_props or {}), dict(r_props or {}), dict(b_props or {}))
            a_label = next((lbl for lbl in (a_labels or ()) if lbl in _EPISTEMIC_LABELS), None)
            b_label = next((lbl for lbl in (b_labels or ()) if lbl in _EPISTEMIC_LABELS), None)
            a_key = a_props.get("id") or a_props.get("eventId") or a_props.get("url")
            b_key = b_props.get("id") or b_props.get("eventId") or b_props.get("url")
            if not all(isinstance(v, str) and v for v in (a_label, b_label, a_key, b_key)):
                continue
            self.relations.append({
                "rel_type": r_type,
                "src_label": a_label, "src_key": a_key,
                "tgt_label": b_label, "tgt_key": b_key,
                "idx": int(r_props.get("idx") or 0),
                "direction": r_props.get("direction"),
                "label": r_props.get("label"),
                "weight": r_props.get("weight"),
                "confidence": r_props.get("confidence"),
            })


class _FakePgCursor:
    def __init__(self, store: _FakePgStore):
        self.store = store
        self._rows: list = []

    def execute(self, sql: str, params=()):
        flat = " ".join(sql.split())
        self._rows = []
        if "FROM public.event" in flat:
            hit = self.store.events.get(params[2])
            self._rows = [hit] if hit else []
            return
        relation_rows = self.store.relations
        if "rel_type IN ('consideredIn', 'selectedIn')" in flat:
            targets = {params[2], params[3]}
            self._rows = [
                (r["src_key"], r["rel_type"]) for r in relation_rows
                if r["rel_type"] in ("consideredIn", "selectedIn")
                and r["tgt_label"] == "Event" and r["tgt_key"] in targets
            ]
            return
        if "rel_type = 'mitigated_by'" in flat:
            ops = set(params[2])
            self._rows = [
                r for r in relation_rows
                if r["rel_type"] == "mitigated_by" and r["src_key"] in ops
            ]
            return
        if "rel_type IN ('references', 'extractedFrom')" in flat:
            claims = set(params[2])
            self._rows = [
                r for r in relation_rows
                if r["rel_type"] in ("references", "extractedFrom") and (
                    (r["src_label"] == "Source" and r["tgt_key"] in claims)
                    or (r["tgt_label"] == "Source" and r["src_key"] in claims)
                )
            ]
            return
        if "src_label = 'Point' AND src_key = ANY" in flat:
            points, types, labels = set(params[2]), set(params[3]), set(params[4])
            self._rows = [
                r for r in relation_rows
                if r["rel_type"] in types and r["src_label"] == "Point"
                and r["src_key"] in points and r["tgt_label"] in labels
            ]
            return
        if len(params) < 6:
            raise AssertionError(f"unexpected relation query: {flat} {params!r}")
        seeds = set(params[2]) | set(params[3])
        labels = set(params[4]) | set(params[5])
        rows = [
            r for r in relation_rows
            if r["src_label"] in labels and r["tgt_label"] in labels
            and (r["src_key"] in seeds or r["tgt_key"] in seeds)
        ]
        if len(params) > 6:
            types = set(params[6])
            rows = [r for r in rows if r["rel_type"] in types]
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        return None


def test_pg_arm_faults_in_from_a_postgres_shaped_record(journal_sdk, monkeypatch):
    """The Postgres record arm reads the same topology through its SQL door."""
    import contextlib
    import types

    from tortoise import record_serve
    from tortoise import sense_making as sm

    sdk = journal_sdk
    ids = _seed_decision(sdk)
    src_url = "https://engineering.example.com/18042-pg-postmortem"
    sdk.create_entity("document", src_url, documentKind="postmortem", title="Postmortem")
    cited = sdk.create_entity(
        "point", "Cited finding", status="live", extractedFrom=src_url,
    )["node"]["id"]
    sdk._set_point_baseline(cited, 8.0, 2.0, source="set-by-author")
    cited_op = sdk.link_entities("supports", cited, ids["opt_b"], operator=True, direction="->")
    sdk._compute_confidence(require_calibration=False)
    store = _FakePgStore()
    store.from_graph(sdk)
    healthy = sm.decision_argument_graph(sdk, ids["decision"])
    assert any(s["url"] == src_url for s in healthy["sources"])
    assert any(n["id"] == cited for n in healthy["nodes"])
    _evict_from_falkor(sdk, [
        ids["opt_a"], ids["opt_b"], ids["claim"], ids["goal"],
        ids["op_sup"], ids["op_ref"], cited, cited_op["id"], src_url,
    ])
    sdk._mark_cache_skipped_write()

    class _Conn:
        def cursor(self):
            return _FakePgCursor(store)

        def close(self):
            return None

    @contextlib.contextmanager
    def _fake_scoped(_org_id):
        yield _Conn(), _FakePgCursor(store)

    pg_sdk = types.SimpleNamespace(
        _scoped_pg_record=_fake_scoped,
        _lookup_nodes_by_label_in_record=lambda *a, **k: {},
        _journal_truth_snapshot=sdk._journal_truth_snapshot,
    )
    monkeypatch.setattr(
        sm, "_decision_record_source",
        lambda _sdk: sm._DecisionRecordSource(pg_sdk, "pg", ("org-1", "graph-1")),
    )
    monkeypatch.setattr(
        record_serve, "read_nodes_batch",
        lambda conn, *, org_id, graph_id, label, keys, cur=None, **kw: {
            key: dict(store.nodes[(label, key)])
            for key in keys if (label, key) in store.nodes
        },
    )
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")

    faulted = sm.decision_argument_graph(sdk, ids["decision"])
    assert _topology(faulted) == _topology(healthy)
    assert any(s["url"] == src_url for s in faulted["sources"])
    assert faulted["residency"] == "faulted-in"


class _DenySetPolicy:
    """Test ReadVisibilityPolicy denying an explicit id set."""

    allowed_ids = None

    def __init__(self, denied: set[str]):
        self._denied = set(denied)

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def _declare_partial(sdk: TortoiseSDK, monkeypatch) -> None:
    from tortoise.projection_eviction import _declare_partial_residency

    _declare_partial_residency(sdk._get_proj().g)
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")


def test_goal_linked_through_reversed_operator_input_faults_in(journal_sdk, monkeypatch):
    """Body-6 shape: goal at the operator's idx-0 input, option at idx>=1 (#18042 review)."""
    sdk = journal_sdk
    goal = sdk.create_entity(
        "object", "Operator-linked goal", objectKind="core:goal",
    )["node"]["id"]
    dec = sdk.create_entity("event", "Pick", eventKind="decision")["node"]["id"]
    opt = sdk.create_entity("object", "Option", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt, dec)
    op = sdk.link_entities("supports", goal, opt, operator=True, direction="->")
    sdk._compute_confidence(require_calibration=False)
    from tortoise.sense_making import decision_argument_graph

    healthy = decision_argument_graph(sdk, dec)
    assert [g["id"] for g in healthy["affected_goals"]] == [goal]

    _evict_from_falkor(sdk, [goal, opt, op["id"]])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)
    faulted = decision_argument_graph(sdk, dec)
    assert [g["id"] for g in faulted["affected_goals"]] == [goal]


def test_evicting_only_operator_preserves_resident_endpoint_measured_support(
    journal_sdk, monkeypatch,
):
    """When only the operator is evicted, resident endpoints keep measured EP state (#18042 P2)."""
    sdk = journal_sdk
    goal = sdk.create_entity(
        "object", "Resident measured goal", objectKind="core:goal",
    )["node"]["id"]
    dec = sdk.create_entity("event", "Pick", eventKind="decision")["node"]["id"]
    opt = sdk.create_entity("object", "Option", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt, dec)
    op = sdk.link_entities("supports", goal, opt, operator=True, direction="->")
    sdk._compute_confidence(require_calibration=False)
    from tortoise.sense_making import decision_argument_graph

    healthy = decision_argument_graph(sdk, dec)
    healthy_goal = next(n for n in healthy["nodes"] if n["id"] == goal)
    healthy_edge = next(e for e in healthy["edges"] if e["operator_id"] == op["id"])
    assert healthy_goal["ep_state"] == "measured"
    assert healthy_goal["belief"] == pytest.approx(0.5)
    assert healthy_edge["signal_label"] == "Supports"
    assert healthy_edge["argument_weight"] == pytest.approx(0.5)

    # Evict ONLY the operator node; both goal and option stay hot in FalkorDB.
    _evict_from_falkor(sdk, [op["id"]])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)

    faulted = decision_argument_graph(sdk, dec)
    faulted_goal = next(n for n in faulted["nodes"] if n["id"] == goal)
    faulted_edge = next(e for e in faulted["edges"] if e["operator_id"] == op["id"])
    assert faulted_goal["ep_state"] == "measured"
    assert faulted_goal["belief"] == pytest.approx(0.5)
    assert faulted_edge["signal_label"] == "Supports"
    assert faulted_edge["argument_weight"] == pytest.approx(0.5)
    assert faulted["residency"] == "faulted-in"


def test_primed_complete_cache_refreshes_partial_status_when_option_missing_and_record_incomplete(
    journal_sdk, monkeypatch,
):
    """Missing-option path must not short-circuit the fresh partial declaration read (#18042 P1)."""
    from tortoise.sense_making import decision_argument_graph
    from tortoise.sense_making_health import projection_status

    sdk = journal_sdk
    ids = _seed_decision(sdk)
    ranking = sdk._rank_options(ids["decision"])
    assert ids["opt_b"] in {r["option_id"] for r in ranking["options"]}

    # Prime the short-TTL declaration cache as COMPLETE before eviction.
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    primed = projection_status(sdk=sdk, org={"org_id": "test_18042"})
    assert primed["healthy"] is True
    assert primed["partial_cache"] is False

    # Evict both options and claim, declare partial residency, and also strip
    # opt_b from the durable journal so the record cannot restore the full menu.
    _evict_from_falkor(sdk, [ids["opt_a"], ids["opt_b"], ids["claim"]])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)
    journal = Path(sdk._event_log_path)
    kept = [
        line for line in journal.read_text(encoding="utf-8").splitlines()
        if line.strip() and ids["opt_b"] not in line
    ]
    journal.write_text("\n".join(kept) + "\n", encoding="utf-8")
    monkeypatch.setattr(sdk, "_rank_options", lambda _did, **_kw: ranking)

    graph = decision_argument_graph(sdk, ids["decision"])
    assert {o["option_id"] for o in graph["options"]} == {ids["opt_a"]}
    # Call projection_status immediately (no intervening fresh read that would
    # mask a short-circuited declaration refresh inside decision_argument_graph).
    status = projection_status(sdk=sdk, org={"org_id": "test_18042"})
    assert status == {
        "healthy": False,
        "cache_degraded": False,
        "partial_cache": True,
        "reason": "eviction_partial_cache",
    }


def test_multitarget_operator_recovery_respects_two_hop_frontier_bound(
    journal_sdk, monkeypatch,
):
    """Depth-2 recovery of A->[B, C] from frontier {B} must not emit sibling edge A->C (#18042 P2)."""
    from tortoise.sense_making import decision_argument_graph

    sdk = journal_sdk
    dec = sdk.create_entity("event", "Pick", eventKind="decision")["node"]["id"]
    opt = sdk.create_entity("object", "Option O", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt, dec)
    claim_b = sdk.create_entity("point", "Claim B supporting O", status="live")["node"]["id"]
    claim_a = sdk.create_entity("point", "Claim A supporting B and C", status="live")["node"]["id"]
    claim_c = sdk.create_entity("point", "Sibling claim C outside 2-hop bound", status="live")["node"]["id"]
    sdk.link_entities("supports", claim_b, opt, operator=True, direction="->")
    multi_op = sdk._create_operator(
        "IMPL", claim_a, [claim_b, claim_c], direction="->",
    )
    sdk._compute_confidence(require_calibration=False)

    healthy = decision_argument_graph(sdk, dec)
    healthy_pairs = {(e["from_id"], e["to_id"]) for e in healthy["edges"]}
    assert (claim_b, opt) in healthy_pairs
    assert (claim_a, claim_b) in healthy_pairs
    assert (claim_a, claim_c) not in healthy_pairs

    _evict_from_falkor(sdk, [multi_op["id"]])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)

    faulted = decision_argument_graph(sdk, dec)
    assert _topology(faulted) == _topology(healthy)
    faulted_pairs = {(e["from_id"], e["to_id"]) for e in faulted["edges"]}
    assert (claim_a, claim_b) in faulted_pairs
    assert (claim_a, claim_c) not in faulted_pairs


def test_evicted_goal_option_remains_in_both_options_and_affected_goals(
    journal_sdk, monkeypatch,
):
    """A core:goal entity considered as an option stays in options AND affected_goals (#18042 P2)."""
    from tortoise.sense_making import decision_argument_graph

    sdk = journal_sdk
    dec = sdk.create_entity("event", "Choose goal", eventKind="decision")["node"]["id"]
    goal_opt = sdk.create_entity(
        "object", "Target goal option", objectKind="core:goal",
    )["node"]["id"]
    sdk.link_entities("consideredIn", goal_opt, dec)
    sdk._compute_confidence(require_calibration=False)

    healthy = decision_argument_graph(sdk, dec)
    assert [o["option_id"] for o in healthy["options"]] == [goal_opt]
    assert [g["id"] for g in healthy["affected_goals"]] == [goal_opt]

    _evict_from_falkor(sdk, [goal_opt])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)

    faulted = decision_argument_graph(sdk, dec)
    assert [o["option_id"] for o in faulted["options"]] == [goal_opt]
    assert [g["id"] for g in faulted["affected_goals"]] == [goal_opt]
    assert faulted["residency"] == "faulted-in"


def test_neutralized_option_goal_edge_stays_excluded_on_the_record_arm(
    journal_sdk, monkeypatch,
):
    """direction="-" is not a goal link on either the hot or record arm."""
    sdk = journal_sdk
    goal = sdk.create_entity(
        "object", "Neutralized goal", objectKind="core:goal",
    )["node"]["id"]
    dec = sdk.create_entity("event", "Pick", eventKind="decision")["node"]["id"]
    opt = sdk.create_entity("object", "Option", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt, dec)
    sdk.link_entities("addresses", opt, goal, direction="-")
    sdk._compute_confidence(require_calibration=False)
    from tortoise.sense_making import decision_argument_graph

    healthy = decision_argument_graph(sdk, dec)
    assert healthy["affected_goals"] == []

    _evict_from_falkor(sdk, [goal, opt])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)
    faulted = decision_argument_graph(sdk, dec)
    assert faulted["affected_goals"] == []


def test_visibility_denied_operator_cannot_link_a_goal_from_the_record(
    journal_sdk, monkeypatch,
):
    """A denied operator is dropped on the record arm too (#18042 review)."""
    sdk = journal_sdk
    goal = sdk.create_entity(
        "object", "Hidden-operator goal", objectKind="core:goal",
    )["node"]["id"]
    dec = sdk.create_entity("event", "Pick", eventKind="decision")["node"]["id"]
    opt = sdk.create_entity("object", "Option", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt, dec)
    op = sdk.link_entities("supports", opt, goal, operator=True, direction="->")
    sdk._compute_confidence(require_calibration=False)
    from tortoise.sense_making import decision_argument_graph

    policy = _DenySetPolicy({op["id"]})
    healthy = decision_argument_graph(sdk, dec, visibility=policy)
    assert healthy["affected_goals"] == []

    _evict_from_falkor(sdk, [goal, opt, op["id"]])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)
    faulted = decision_argument_graph(sdk, dec, visibility=policy)
    assert faulted["affected_goals"] == []


def test_evicted_mitigation_on_a_partly_resident_operator_is_restored(
    journal_sdk, monkeypatch,
):
    """A second, evicted mitigation on an operator that kept one resident (#18042 review)."""
    sdk = journal_sdk
    dec = sdk.create_entity("event", "Pick", eventKind="decision")["node"]["id"]
    opt = sdk.create_entity("object", "Option", objectKind="core:Project")["node"]["id"]
    sdk.link_entities("consideredIn", opt, dec)
    claim = sdk.create_entity("point", "Criterion", status="live")["node"]["id"]
    sdk._set_point_baseline(claim, 9.0, 1.0, source="set-by-author")
    op = sdk.link_entities("supports", claim, opt, operator=True, direction="->")
    sdk._mitigate_operator(
        op["id"], "Resident mitigation reason",
        charge="decrease", magnitude="strong", credibility="medium",
    )
    evicted_mit = sdk._mitigate_operator(
        op["id"], "Evicted mitigation reason",
        charge="increase", magnitude="slight", credibility="medium",
    )["id"]
    sdk._compute_confidence(require_calibration=False)
    from tortoise.sense_making import decision_argument_graph

    healthy = decision_argument_graph(sdk, dec)
    healthy_mits = next(
        e["mitigations"] for e in healthy["edges"] if e["operator_id"] == op["id"]
    )
    assert len(healthy_mits) == 2

    # Evict ONE of the operator's two mitigations (the operator and its other
    # mitigation stay resident), then read under the partial declaration.
    mitigation_ids = [m["id"] for m in healthy_mits]
    assert evicted_mit in mitigation_ids
    _evict_from_falkor(sdk, [evicted_mit])
    sdk._mark_cache_skipped_write()
    _declare_partial(sdk, monkeypatch)

    faulted = decision_argument_graph(sdk, dec)
    faulted_mits = next(
        e["mitigations"] for e in faulted["edges"] if e["operator_id"] == op["id"]
    )
    assert {m["id"] for m in faulted_mits} == set(mitigation_ids)
    assert sorted(
        (m["id"], m["charge"], m["magnitude"]) for m in faulted_mits
    ) == sorted(
        (m["id"], m["charge"], m["magnitude"]) for m in healthy_mits
    )


def test_merge_source_rows_reports_link_only_additions():
    """A record link appended to an already-present Source still marks faulted-in."""
    from tortoise.sense_making import _merge_source_rows

    src_by_id = {
        "src-1": {
            "id": "src-1", "title": "t", "url": "https://x.example/d",
            "credibility_tier": None, "for_entity_ids": ["claim-a"],
        },
    }
    changed = _merge_source_rows(
        [("src-1", {"title": "t", "url": "https://x.example/d"}, "claim-b")],
        src_by_id, visibility=None,
    )
    assert changed is True
    assert src_by_id["src-1"]["for_entity_ids"] == ["claim-a", "claim-b"]
    assert _merge_source_rows(
        [("src-1", {"title": "t"}, "claim-b")], src_by_id, visibility=None,
    ) is False


@pytest.mark.record_postgres
def test_postgres_record_decision_graph_fault_in(tmp_path, monkeypatch):
    """Real Postgres record leg (#18042): evicted decision graph faults in."""
    dsn = os.environ.get("TEST_RECORD_DB_URI")
    if not dsn:
        pytest.skip("TEST_RECORD_DB_URI not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver")
    from contextlib import closing

    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )
    from tortoise import record_writer
    from tortoise.record_writer import use_record_tenant

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "mirror")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "test_18042_pg.db"),
        event_log_path=str(events / "events.jsonl"),
        graph_name="test_18042_" + tenant[1].replace("-", "_"),
    )
    try:
        with use_record_tenant(*tenant):
            ids = _seed_decision(sdk)
            from tortoise.sense_making import decision_argument_graph

            healthy = decision_argument_graph(sdk, ids["decision"])
            assert {o["option_id"] for o in healthy["options"]} == {
                ids["opt_a"], ids["opt_b"],
            }
            _assert_custom_structural_link(healthy, ids)
            _evict_from_falkor(sdk, [
                ids["opt_a"], ids["opt_b"], ids["claim"], ids["goal"],
                ids["op_sup"], ids["op_ref"],
            ])
            sdk._mark_cache_skipped_write()
            _declare_partial(sdk, monkeypatch)

            faulted = decision_argument_graph(sdk, ids["decision"])
            assert {o["option_id"] for o in faulted["options"]} == {
                ids["opt_a"], ids["opt_b"],
            }
            _assert_custom_structural_link(faulted, ids)
            assert _topology(faulted) == _topology(healthy)
            assert any(n["id"] == ids["claim"] for n in faulted["nodes"])
            mechanisms = {
                (e["operator_id"], e["mechanism"])
                for e in faulted["edges"] if e.get("operator_id")
            }
            assert (ids["op_sup"], "IMPL") in mechanisms
            assert (ids["op_ref"], "NAND") in mechanisms
            assert faulted["residency"] == "faulted-in"
            assert [g["id"] for g in faulted["affected_goals"]] == [ids["goal"]]
    finally:
        sdk.close()
