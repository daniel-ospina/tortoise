"""#17758 — silent 0/N empty prior-search guard for `core:goal` Spine objects.

Covers the orthogonal write-time guard split out of #17758:
1. `search_graph` keeps `degraded=False` (preserving `#5095` / `#10997`
   contracts) and marks `empty_on_nonempty_graph=True` only when >=10 queries
   complete with zero hits AND existing `core:goal` Objects exist.
2. Small graphs with unrelated Objects (zero `core:goal`), runs below 10
   queries, and mocks without `_get_proj` never false-trigger.
3. Both direct `execute_embed` callers and `extract_session_v2` route held
   `core:goal` mentions through the unified `#11653` / `#17488` hold pipeline
   (`_kind_holds` -> `_clean_hom_items` / `_prune_held_operators`,
   `resolution_held`, `error_census["entity_identity_held"]`, and
   `persist_entity_holds`), so `validate_payload_dict` passes with zero 422s
   and same-name non-goal homonyms survive.
"""
from __future__ import annotations

from types import SimpleNamespace

import tortoise.commit_schema as cs
import tortoise.entity_hold as entity_hold
import tortoise.entity_reads as entity_reads
import tortoise.extractor_v2 as v2
import tortoise.failure_policy as fp


class _EmptySearchSDK:
    """Minimal searchable SDK whose FTS always returns [] (silent outage)."""

    def __init__(self, *, has_proj: bool = True, goal_rows=None, other_rows=None):
        self._has_proj = has_proj
        self._goal_rows = list(goal_rows or [])
        self._other_rows = list(other_rows or [])
        self._proj = SimpleNamespace(g=SimpleNamespace(ro_query=lambda *a, **k: None))

    def _tortoise_fts_query(self, *_args, **_kwargs):
        return []

    def _get_proj(self):
        if not self._has_proj:
            raise AttributeError("no projection")
        return self._proj


def _twelve_query_embed_list() -> dict:
    return {
        "entities": [
            {"name": f"Topic {i}", "kind": "core:goal"}
            for i in range(1, 5)
        ],
        "events": [{"content": f"Event {i}"} for i in range(1, 4)],
        "points": [{"content": f"Durable fact number {i} happened"} for i in range(1, 6)],
        "operators": [],
    }


def _fake_list_layer(goal_rows: list[dict], other_rows: list[dict]):
    def _impl(_proj, label: str, *, limit: int = 1, kind: str | None = None, **_kw):
        assert label == "Object"
        if kind == "core:goal":
            return goal_rows[:limit], len(goal_rows)
        return other_rows[:limit], len(other_rows)

    return _impl


def test_search_graph_marks_empty_on_nonempty_without_setting_degraded(monkeypatch):
    """Positive trigger: >=10 queries with 0 hits + existing `core:goal` sets
    `empty_on_nonempty_graph=True` while keeping `degraded=False` and
    `lookup_state=='resolved'` (#5095/#10997 contracts preserved)."""
    sdk = _EmptySearchSDK()
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda _m, _s: True)
    monkeypatch.setattr(
        entity_reads, "list_layer",
        _fake_list_layer([{"id": "obj_goal_1", "name": "Existing Goal", "kind": "core:goal"}], []),
    )

    search = v2.search_graph(sdk, _twelve_query_embed_list(), "Strategy review", max_queries=40)
    assert search["queries_run"] >= 10
    assert search["degraded"] is False
    assert search.get("empty_on_nonempty_graph") is True
    assert fp.lookup_state(search) == fp.LOOKUP_RESOLVED
    assert "0 hits while existing core:goal objects exist" in (search.get("reason") or "")
    assert search["query_results"]["ran"], "ran keys must remain populated"


def test_search_graph_skips_guard_on_small_graph_without_spine_goals(monkeypatch):
    """No false positive when a graph has unrelated Objects but zero `core:goal`."""
    sdk = _EmptySearchSDK()
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda _m, _s: True)
    monkeypatch.setattr(
        entity_reads, "list_layer",
        _fake_list_layer([], [{"id": "obj_misc_1", "name": "Coffee", "kind": "core:other"}]),
    )

    search = v2.search_graph(sdk, _twelve_query_embed_list(), "Strategy review", max_queries=40)
    assert search["queries_run"] >= 10
    assert search["degraded"] is False
    assert not search.get("empty_on_nonempty_graph")
    assert fp.lookup_state(search) == fp.LOOKUP_RESOLVED


def test_search_graph_skips_guard_below_query_threshold(monkeypatch):
    """No false positive when fewer than 10 prior-search queries ran."""
    sdk = _EmptySearchSDK()
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda _m, _s: True)
    monkeypatch.setattr(
        entity_reads, "list_layer",
        _fake_list_layer([{"id": "obj_goal_1", "name": "Existing Goal", "kind": "core:goal"}], []),
    )
    small = {
        "entities": [{"name": "New Goal", "kind": "core:goal"}],
        "events": [],
        "points": [{"content": "Single claim"}],
        "operators": [],
    }
    search = v2.search_graph(sdk, small, "", max_queries=40)
    assert search["queries_run"] < 10
    assert search["degraded"] is False
    assert not search.get("empty_on_nonempty_graph")


def test_graph_has_existing_spine_goals_returns_none_without_get_proj(monkeypatch):
    """Mocks without `_get_proj` return None (never false-trigger), filtered
    total and rows fallbacks both return True, and probe exceptions fail open
    to None."""
    assert v2._graph_has_existing_spine_goals(object()) is None
    assert v2._graph_has_existing_spine_goals(SimpleNamespace(_tortoise_fts_query=lambda *a, **k: [])) is None

    sdk = _EmptySearchSDK()
    monkeypatch.setattr(entity_reads, "list_layer", lambda *_a, **_k: ([], 1))
    assert v2._graph_has_existing_spine_goals(sdk) is True
    monkeypatch.setattr(entity_reads, "list_layer", lambda *_a, **_k: ([{"id": "o1"}], None))
    assert v2._graph_has_existing_spine_goals(sdk) is True

    def _boom(*_a, **_k):
        raise RuntimeError("proj down")

    monkeypatch.setattr(entity_reads, "list_layer", _boom)
    assert v2._graph_has_existing_spine_goals(sdk) is None


def test_search_graph_exact_ten_query_boundary(monkeypatch):
    """Inclusive threshold: exactly 10 completed empty queries triggers the
    guard; 9 does not."""
    sdk = _EmptySearchSDK()
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda _m, _s: True)
    monkeypatch.setattr(
        entity_reads, "list_layer",
        _fake_list_layer([{"id": "obj_goal_1", "name": "Existing Goal", "kind": "core:goal"}], []),
    )

    s9 = v2.search_graph(sdk, _twelve_query_embed_list(), "", max_queries=9)
    assert sum(s9["query_coverage"]["ran"].values()) == 9
    assert not s9.get("empty_on_nonempty_graph"), s9

    s10 = v2.search_graph(sdk, _twelve_query_embed_list(), "", max_queries=10)
    assert sum(s10["query_coverage"]["ran"].values()) == 10
    assert s10.get("empty_on_nonempty_graph") is True, s10


def test_execute_embed_holds_core_goal_strips_refs_and_keeps_homonym():
    """Direct `execute_embed` caller: held `core:goal` and bare `goal` are
    omitted from payload, recorded in `held` with `HOLD_DISAMBIGUATION_FAILED`,
    stripped from `about_entities`, valid `slots`, and `operators` (with a
    surviving control operator and dropped-count assertion so disabling
    `_prune_held_operators` REDs), Layer-1 `validate_payload_dict` passes
    (zero 422), non-core `other:goal` is not matched by `_spine_goal_hold_kind`,
    and a same-name non-goal homonym and its slot survive."""
    canon = v2._object_kind_canonical(v2.build_master_list())
    assert v2._spine_goal_hold_kind("core:goal", canon) == "core:goal"
    assert v2._spine_goal_hold_kind("goal", canon) == "goal"
    assert v2._spine_goal_hold_kind("other:goal", canon) is None
    assert v2._spine_goal_hold_kind("", canon) is None
    assert v2._spine_goal_hold_kind("   ", canon) is None

    search = {
        "mode": "hosted",
        "degraded": False,
        "reason": "S3 empty-on-nonempty",
        "empty_on_nonempty_graph": True,
        "entities": [],
        "points": [],
        "events": [],
        "queries_run": 12,
        "query_coverage": {
            "derived": {"object": 3, "subject": 0, "event": 0, "point": 1},
            "ran": {"object": 3, "subject": 0, "event": 0, "point": 1},
            "failed": {"object": 0, "subject": 0, "event": 0, "point": 0},
        },
        "query_results": {"ran": ["object:grow revenue", "object:bare goal", "object:launch", "point:claim"], "failed": []},
    }
    embed = {
        "entities": [
            {"name": "Grow Revenue", "kind": "core:goal"},
            {"name": "Bare Goal", "kind": "goal"},
            {"name": "Launch", "kind": "core:goal"},
            {"name": "Launch", "kind": "core:project"},
            {"name": "Acme", "kind": "core:organisation"},
        ],
        "events": [],
        "points": [
            {
                "id": "p1",
                "content": "Grow Revenue matters for Acme.",
                "kind": "statement",
                "about_entities": ["Grow Revenue", "Bare Goal", "Acme"],
                "slots": {"object": [{"name": "Grow Revenue", "kind": "core:goal"}]},
            },
            {
                "id": "p2",
                "content": "Launch project starts Monday.",
                "kind": "statement",
                "about_entities": ["Launch", "Acme"],
                "slots": {
                    "object": [
                        {"name": "Launch", "kind": "core:goal"},
                        {"name": "Launch", "kind": "core:project"},
                    ]
                },
            },
        ],
        "operators": [
            {"op_type": "IMPL", "src": "Grow Revenue", "dst": "p1"},
            {"op_type": "IMPL", "src": "Launch project starts Monday.", "dst": "Grow Revenue matters for Acme."},
        ],
        "chain_notes": [],
        "link_before_create": [],
    }
    res = v2.execute_embed(embed, search, session_id="s-17758")
    payload = res["payload"]
    emitted = [(e["name"], e["kind"]) for e in payload["entities"]]
    assert ("Grow Revenue", "core:goal") not in emitted
    assert ("Bare Goal", "goal") not in emitted
    assert ("Bare Goal", "core:goal") not in emitted
    assert ("Launch", "core:goal") not in emitted
    assert ("Launch", "core:Project") in emitted
    assert ("Acme", "core:other") in emitted

    held_keys = {(h["content"], h["mention_kind"], h["reason"]) for h in res["held"]}
    assert ("Grow Revenue", "core:goal", v2.HOLD_DISAMBIGUATION_FAILED) in held_keys
    assert ("Bare Goal", "goal", v2.HOLD_DISAMBIGUATION_FAILED) in held_keys
    assert ("Launch", "core:goal", v2.HOLD_DISAMBIGUATION_FAILED) in held_keys
    assert all(
        (r.get("searched_for") or "") not in ("entity 'Grow Revenue'", "entity 'Bare Goal'")
        for r in res["link_before_create"]
    )
    assert any(
        "S3 empty-on-nonempty (#17758): held 3 new core:goal" in w
        for w in res["warnings"]
    ), res["warnings"]
    assert res["stats"]["held_entity_operators_dropped"] == 1
    assert len(payload["operators"]) == 1
    assert payload["operators"][0]["op_type"] == "IMPL"

    p1 = next(p for p in payload["points"] if p["content"].startswith("Grow Revenue"))
    assert "Grow Revenue" not in (p1.get("about_entities") or [])
    assert "Bare Goal" not in (p1.get("about_entities") or [])
    p1_obj_slots = (p1.get("slots") or {}).get("object") or []
    assert all(s.get("name") != "Grow Revenue" for s in p1_obj_slots)
    p2 = next(p for p in payload["points"] if p["content"].startswith("Launch project"))
    assert "Launch" in (p2.get("about_entities") or [])
    p2_obj_slots = (p2.get("slots") or {}).get("object") or []
    assert any(
        s.get("name") == "Launch" and v2._full_kind(s.get("kind")) == "core:project"
        for s in p2_obj_slots
    ), p2_obj_slots
    assert all(
        not (s.get("name") == "Launch" and v2._full_kind(s.get("kind")) == "core:goal")
        for s in p2_obj_slots
    ), p2_obj_slots
    l1, _ = cs.validate_payload_dict(payload)
    assert l1.ok, l1.errors

    # Healthy-search control: without `empty_on_nonempty_graph`, `core:goal` emits normally.
    healthy_search = {k: v for k, v in search.items() if k != "empty_on_nonempty_graph"}
    res_ctrl = v2.execute_embed(embed, healthy_search, session_id="s-17758-healthy")
    ctrl_emitted = [(e["name"], e["kind"]) for e in res_ctrl["payload"]["entities"]]
    assert ("Grow Revenue", "core:goal") in ctrl_emitted
    assert all(h.get("content") != "Grow Revenue" for h in res_ctrl["held"])


def test_search_graph_ignores_failed_queries_and_failed_entity_fold(monkeypatch):
    """Codex R1 P2: failed queries (1 empty + 12 exceptions) and failed entity
    folds (raw rows present, folded `entities == []`) must never trip
    `empty_on_nonempty_graph`."""
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda _m, _s: True)
    monkeypatch.setattr(
        entity_reads, "list_layer",
        _fake_list_layer([{"id": "obj_goal_1", "name": "Existing Goal", "kind": "core:goal"}], []),
    )

    # Arm A: 1 empty success + 12 raising queries
    calls = {"n": 0}

    def _flaky_fts(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return []
        raise RuntimeError("transient query failure")

    sdk_flaky = _EmptySearchSDK()
    sdk_flaky._tortoise_fts_query = _flaky_fts
    res_flaky = v2.search_graph(sdk_flaky, _twelve_query_embed_list(), "Strategy review", max_queries=40)
    assert res_flaky["queries_run"] >= 10
    assert not res_flaky.get("empty_on_nonempty_graph"), res_flaky

    # Arm A2: >=10 empty successes with ONE late query failure (call 11).
    # Removing `and _failed_queries == 0` / `and not failed_keys` must RED here.
    calls_partial = {"n": 0}

    def _one_late_failure(*_args, **_kwargs):
        calls_partial["n"] += 1
        if calls_partial["n"] == 11:
            raise RuntimeError("single late query failure")
        return []

    sdk_partial = _EmptySearchSDK()
    sdk_partial._tortoise_fts_query = _one_late_failure
    res_partial = v2.search_graph(sdk_partial, _twelve_query_embed_list(), "Strategy review", max_queries=40)
    assert sum(res_partial["query_coverage"]["ran"].values()) >= v2._EMPTY_PRIOR_GUARD_MIN_QUERIES, res_partial
    assert sum(res_partial["query_coverage"]["failed"].values()) == 1, res_partial
    assert len(res_partial["query_results"]["failed"]) == 1, res_partial
    assert not res_partial.get("empty_on_nonempty_graph"), res_partial

    # Arm B: 12 completed queries where raw `results["entities"]` was non-empty
    # and `_current_entity_priors` raised leaving folded `entities == []`.
    sdk_fold = _EmptySearchSDK()
    sdk_fold._tortoise_fts_query = (
        lambda _q, entity_type="point", **_k: (
            [{"id": "obj_1", "content": "Topic 1", "point_kind": "core:goal"}]
            if entity_type == "object" else []
        )
    )

    def _boom_fold(*_a, **_k):
        raise RuntimeError("fold read failed")

    monkeypatch.setattr(v2, "_current_entity_priors", _boom_fold)
    res_fold = v2.search_graph(sdk_fold, _twelve_query_embed_list(), "Strategy review", max_queries=40)
    assert res_fold["entities"] == []
    assert not res_fold.get("empty_on_nonempty_graph"), res_fold

    # Arms C/D/E: zero failures, >=10 completed queries, single raw hit in
    # `entities`, `points`, or `events` independently suppresses the guard.
    monkeypatch.setattr(v2, "_current_entity_priors", lambda *_a, **_k: {})
    for target_type, row in (
        ("object", {"id": "obj_hit_1", "name": "Topic 1", "content": "Topic 1", "kind": "core:goal"}),
        ("point", {"id": "pt_hit_1", "content": "Durable fact number 1 happened"}),
        ("event", {"id": "ev_hit_1", "content": "Event 1"}),
    ):
        seen = {"hit": False}

        def _single_hit(_q, entity_type="point", _t=target_type, _row=row, _seen=seen, **_k):
            if entity_type == _t and not _seen["hit"]:
                _seen["hit"] = True
                return [_row]
            return []

        sdk_hit = _EmptySearchSDK()
        sdk_hit._tortoise_fts_query = _single_hit
        res_hit = v2.search_graph(sdk_hit, _twelve_query_embed_list(), "Strategy review", max_queries=40)
        assert sum(res_hit["query_coverage"]["ran"].values()) >= v2._EMPTY_PRIOR_GUARD_MIN_QUERIES, res_hit
        assert sum(res_hit["query_coverage"]["failed"].values()) == 0, res_hit
        assert not res_hit.get("empty_on_nonempty_graph"), (target_type, res_hit)


def test_extract_session_v2_persists_empty_prior_goal_hold(monkeypatch):
    """End-to-end `extract_session_v2`: populates `resolution_held`, bumps
    `error_census['entity_identity_held']`, persists a candidate-less Clarify
    `entity_hold`, and passes Layer-1 validation."""
    persisted_calls: list[list[dict]] = []

    def _fake_persist(_sdk, holds, **_kw):
        persisted_calls.append(list(holds))
        items = []
        for h in holds:
            hid, _cids = entity_hold.hold_identity(h)
            items.append({"id": hid})
        return {"count": len(items), "items": items}

    search_out = {
        "mode": "hosted",
        "degraded": False,
        "reason": "S3 empty-on-nonempty: 12/12 prior-search queries returned 0 hits",
        "empty_on_nonempty_graph": True,
        "entities": [],
        "points": [],
        "events": [],
        "queries_run": 12,
        "query_coverage": {
            "derived": {"object": 2, "subject": 0, "event": 0, "point": 1},
            "ran": {"object": 2, "subject": 0, "event": 0, "point": 1},
            "failed": {"object": 0, "subject": 0, "event": 0, "point": 0},
        },
        "query_results": {"ran": ["object:double arr", "object:acme", "point:claim"], "failed": []},
        "structural_prior": {"entities": 0, "seeds_capped": False, "rows": 0, "rows_capped": False, "error": None, "ran": False},
    }
    complete = {
        "entities": [
            {"name": "Double ARR", "kind": "core:goal"},
            {"name": "Double ARR", "kind": "core:goal"},
            {"name": "Bare Goal", "kind": "goal"},
            {"name": "Launch", "kind": "core:goal"},
            {"name": "Launch", "kind": "core:project"},
            {"name": "Acme", "kind": "core:organisation"},
        ],
        "events": [],
        "points": [
            {
                "id": "p1",
                "content": "Double ARR is driven by Acme.",
                "kind": "statement",
                "about_entities": ["Double ARR", "Bare Goal", "Launch", "Acme"],
            }
        ],
        "operators": [],
        "chain_notes": [],
        "link_before_create": [],
    }
    monkeypatch.setattr(v2, "run_s1", lambda *_a, **_k: "Acme wants to double ARR.")
    monkeypatch.setattr(v2, "run_s2", lambda *_a, **_k: complete)
    monkeypatch.setattr(v2, "search_graph", lambda *_a, **_k: search_out)
    monkeypatch.setattr(entity_hold, "persist_entity_holds", _fake_persist)

    class _DummyModel:
        max_tokens = 1024

        def complete(self, *_a, **_k):
            return "{}"

    sdk = _EmptySearchSDK()
    out = v2.extract_session_v2(
        _DummyModel(),
        [
            {"role": "user", "content": "We want to Double ARR at Acme."},
            {"role": "assistant", "content": "Noted."},
        ],
        sdk=sdk,
        session_id="s-17758-e2e",
    )
    assert out["error_census"].get("entity_identity_held", 0) == 1
    assert any(
        h.get("name") == "Double ARR"
        and h.get("kind") == "core:goal"
        and h.get("reason") == v2.HOLD_DISAMBIGUATION_FAILED
        for h in out["resolution_held"]
    ), out["resolution_held"]
    assert any(
        h.get("name") == "Bare Goal"
        and h.get("kind") == "goal"
        and h.get("reason") == v2.HOLD_DISAMBIGUATION_FAILED
        for h in out["resolution_held"]
    ), out["resolution_held"]
    assert any(
        h.get("name") == "Launch"
        and h.get("kind") == "core:goal"
        and h.get("reason") == v2.HOLD_DISAMBIGUATION_FAILED
        for h in out["resolution_held"]
    ), out["resolution_held"]
    assert persisted_calls
    persisted = persisted_calls[0]
    assert len(persisted) == 3, persisted
    assert {v2._norm(h.get("name") or "") for h in persisted} == {
        "double arr", "bare goal", "launch",
    }, persisted
    for h in persisted:
        assert h.get("candidate_id") is None, h
        assert h.get("vetoes") == [], h
        assert entity_hold.hold_identity(h)[1] == [], h
    assert out["stats"]["held_persisted"] == 3
    assert (
        sum(1 for w in out["warnings"] if "S3 empty-on-nonempty (#17758)" in w) == 1
    ), out["warnings"]
    emitted = [(e["name"], e["kind"]) for e in out["payload"]["entities"]]
    assert ("Double ARR", "core:goal") not in emitted
    assert ("Bare Goal", "goal") not in emitted
    assert ("Bare Goal", "core:goal") not in emitted
    assert ("Launch", "core:goal") not in emitted
    assert ("Launch", "core:Project") in emitted
    assert ("Acme", "core:other") in emitted
    l1, _ = cs.validate_payload_dict(out["payload"])
    assert l1.ok, l1.errors

    # Healthy-search control: omitting `empty_on_nonempty_graph` emits `core:goal` normally.
    healthy_out = {k: v for k, v in search_out.items() if k != "empty_on_nonempty_graph"}
    monkeypatch.setattr(v2, "search_graph", lambda *_a, **_k: healthy_out)
    persisted_calls.clear()
    out_ctrl = v2.extract_session_v2(
        _DummyModel(),
        [
            {"role": "user", "content": "We want to Double ARR at Acme."},
            {"role": "assistant", "content": "Noted."},
        ],
        sdk=sdk,
        session_id="s-17758-healthy-e2e",
    )
    ctrl_emitted = [(e["name"], e["kind"]) for e in out_ctrl["payload"]["entities"]]
    assert ("Double ARR", "core:goal") in ctrl_emitted
    assert not out_ctrl.get("resolution_held")
    assert not persisted_calls


def test_execute_embed_preserves_existing_hold_reason_and_dedups_warning_count():
    """#17758 Mutation R3 P2: `execute_embed` must preserve an existing keyed
    hold's reason (never overwriting it to `HOLD_DISAMBIGUATION_FAILED`) and
    count duplicate `core:goal` mentions once in its outage warning."""
    search = {
        "mode": "hosted",
        "degraded": False,
        "reason": "S3 empty-on-nonempty",
        "empty_on_nonempty_graph": True,
        "entities": [],
        "points": [],
        "events": [],
        "queries_run": 12,
        "query_coverage": {
            "derived": {"object": 1, "subject": 0, "event": 0, "point": 0},
            "ran": {"object": 1, "subject": 0, "event": 0, "point": 0},
            "failed": {"object": 0, "subject": 0, "event": 0, "point": 0},
        },
        "query_results": {"ran": ["object:launch"], "failed": []},
    }
    embed_preheld = {
        "entities": [
            {"name": "Launch", "kind": "core:goal"},
            {"name": "Launch", "kind": "core:goal"},
        ],
        "events": [],
        "points": [],
        "operators": [],
        "chain_notes": [],
        "link_before_create": [],
    }
    res_preheld = v2.execute_embed(
        embed_preheld,
        search,
        session_id="s-17758-preheld",
        held_entity_keys={("launch", "core:goal"): v2.HOLD_DISAMBIGUATION_UNDECIDED},
    )
    launch_holds = [
        h for h in res_preheld["held"]
        if h.get("content") == "Launch" and h.get("mention_kind") == "core:goal"
    ]
    assert launch_holds and all(
        h.get("reason") == v2.HOLD_DISAMBIGUATION_UNDECIDED for h in launch_holds
    ), launch_holds
    assert not any(
        "S3 empty-on-nonempty (#17758)" in w for w in res_preheld["warnings"]
    ), res_preheld["warnings"]

    embed_dup = {
        "entities": [
            {"name": "Grow Revenue", "kind": "core:goal"},
            {"name": "Grow Revenue", "kind": "core:goal"},
        ],
        "events": [],
        "points": [],
        "operators": [],
        "chain_notes": [],
        "link_before_create": [],
    }
    res_dup = v2.execute_embed(embed_dup, search, session_id="s-17758-dup")
    assert any(
        "S3 empty-on-nonempty (#17758): held 1 new core:goal" in w
        for w in res_dup["warnings"]
    ), res_dup["warnings"]
