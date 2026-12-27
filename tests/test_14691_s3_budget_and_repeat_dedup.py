"""#14691 / #14910 — S3 lookup query starvation + repeat-capture Goal/Object dedup.

1. Query starvation: ``search_graph`` raises the default budget to 40 with a
   WIDE per-leg reservation table active when ``budget >= 38`` (and rolling unused
   reservation forward), while budgets below 38 keep the ``#15700`` Rung-2
   reservation behaviour and ``_render_search_results`` caps entities at 120.
2. Repeat-capture Goal dedup: ``_find_by_goal_value`` binds restated quantified
   goals/targets deterministically on exact-folded then bare goal kind, matching
   values, unit families, shared content anchor, and ``hard_never_across_difference``
   while refusing explicit ``supersedes`` self-collapse and canonicalizing
   direct ``execute_embed`` payloads + entity references.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import commit_schema
from tortoise import extractor_v2 as v2
from tortoise import failure_policy as fp


def _assert_l1_ok(payload: dict) -> None:
    l1, _ = commit_schema.validate_payload_dict(payload)
    assert l1.ok, l1.errors


def _install_fts(monkeypatch, *, hits=None):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda mode, sdk=None: True)
    monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")
    monkeypatch.setattr(v2, "_enrich_point_priors", lambda sdk, rows: None)

    def _fts(_sdk, entity_type, query, limit=3, *, session_id=None):
        calls.append((entity_type, query))
        return list(hits or [])

    monkeypatch.setattr(v2, "_fts_rows", _fts)
    return calls


def _skipped(out: dict) -> int:
    derived = out["query_coverage"]["derived"]
    ran = out["query_coverage"]["ran"]
    return sum(max(0, derived[k] - ran.get(k, 0)) for k in derived)


def test_wide_s3_budget_rollover_intermediate_starvation_gate_and_render_cap(monkeypatch):
    """Default budget runs wide batches + surplus rollover, intermediate budgets avoid
    wide object over-reservation, over-budget reports PARTIAL, and entity renders cap at 120.
    """
    _install_fts(monkeypatch)
    sdk = object()

    full_embed = {
        "entities": [{"name": f"org-{i}"} for i in range(8)],
        "events": [{"content": f"ev-{i}"} for i in range(4)],
        "points": [{"content": f"pt-{i}"} for i in range(12)],
    }
    full_out = v2.search_graph(sdk, full_embed, "")
    assert full_out["degraded"] is False
    assert full_out["query_coverage"]["ran"] == full_out["query_coverage"]["derived"]
    assert _skipped(full_out) == 0
    assert full_out["queries_run"] == 24

    # Surplus rollover runs beyond _LEG_RESERVED_WIDE["point"] (16)
    rollover_embed = {
        "entities": [{"name": "a"}, {"name": "b"}],
        "points": [{"content": f"p{i}"} for i in range(20)],
    }
    rollover_out = v2.search_graph(sdk, rollover_embed, "")
    assert rollover_out["query_coverage"]["ran"]["point"] == 20
    assert rollover_out["query_coverage"]["ran"]["object"] == 2
    assert _skipped(rollover_out) == 0

    # Intermediate budget (22 < 38) keeps narrow reservations so wide (16+6=22) does not starve object
    mid_embed = {
        "entities": [{"name": f"org-{i}"} for i in range(16)],
        "events": [{"content": f"ev-{i}"} for i in range(6)],
        "points": [{"content": f"p{i}"} for i in range(16)],
    }
    mid_out = v2.search_graph(sdk, mid_embed, "", max_queries=22)
    assert mid_out["query_coverage"]["ran"]["point"] == v2._LEG_RESERVED["point"]
    assert mid_out["query_coverage"]["ran"]["event"] == v2._LEG_RESERVED["event"]
    assert mid_out["query_coverage"]["ran"]["object"] == v2._ENTITY_LEG_RESERVED
    assert mid_out["queries_run"] == 19

    # Exact 37 vs 38 budget threshold: 37 stays on narrow reservations (19 queries), 38 unlocks wide + rollover
    b37 = v2.search_graph(sdk, mid_embed, "", max_queries=37)
    assert b37["query_coverage"]["ran"] == {
        "point": 10, "event": 3, "object": 6, "subject": 0}
    assert b37["queries_run"] == 19
    b38 = v2.search_graph(sdk, mid_embed, "", max_queries=38)
    assert b38["query_coverage"]["ran"] == {
        "point": 16, "event": 6, "object": 16, "subject": 0}
    assert b38["queries_run"] == 38

    # Mid-Pass-2 failure under wide rollover records LOOKUP_PARTIAL without degrading Pass-1 hits
    pass2_embed = {
        "entities": [{"name": f"org-{i}"} for i in range(18)],
        "events": [{"content": f"ev-{i}"} for i in range(2)],
        "points": [{"content": f"p{i}"} for i in range(2)],
    }
    orig_fts = v2._fts_rows

    def _fail_in_pass2(_sdk, entity_type, query, limit=3, *, session_id=None):
        if query == "org-17":
            raise RuntimeError("transient single query failure")
        if entity_type == "object":
            return [{"id": f"e-{query}", "name": query, "kind": "core:organization"}]
        return orig_fts(_sdk, entity_type, query, limit=limit, session_id=session_id)

    monkeypatch.setattr(v2, "_fts_rows", _fail_in_pass2)
    partial_out = v2.search_graph(sdk, pass2_embed, "", max_queries=40)
    monkeypatch.setattr(v2, "_fts_rows", orig_fts)
    assert partial_out["degraded"] is False
    assert fp.lookup_state(partial_out) == fp.LOOKUP_PARTIAL
    assert partial_out["query_coverage"]["failed"]["object"] == 1
    assert partial_out["query_coverage"]["ran"]["object"] == 17
    assert any(e["name"] == "org-0" for e in partial_out["entities"])
    assert any(e["name"] == "org-16" for e in partial_out["entities"])

    # Over-budget (50 queries under 40 cap) preserves PARTIAL lookup accounting
    over_embed = {
        "entities": [{"name": f"org-{i}"} for i in range(25)],
        "points": [{"content": f"p{i}"} for i in range(25)],
    }
    over_out = v2.search_graph(sdk, over_embed, "")
    assert fp.lookup_state(over_out) == fp.LOOKUP_PARTIAL
    assert over_out["queries_run"] == 40
    assert _skipped(over_out) == 10

    # _render_search_results keeps rows 41..120 while capping past 120
    rendered_130 = v2._render_search_results({
        "degraded": False,
        "reason": None,
        "entities": [{"id": f"o{i}", "name": f"Goal {i}", "kind": "core:goal"} for i in range(130)],
        "points": [],
        "events": [],
        "query_coverage": {"derived": {}, "ran": {}, "failed": {}},
    })
    assert "- o44 | Goal 44 | core:goal" in rendered_130
    assert "- o119 | Goal 119 | core:goal" in rendered_130
    assert "- o120 | Goal 120 | core:goal" not in rendered_130


def test_subject_leg_split_prior_windows_and_subject_attachment_names(monkeypatch):
    """Subject-kind entities are queried on their own leg (budget 16/6/9/9,
    entity prior window 10), a whitespace-padded kind routes the same way, and
    point enrichment carries Subject attachment names into the fold guard."""
    calls: list[tuple[str, str, int]] = []
    orig_enrich = v2._enrich_point_priors
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda mode, sdk=None: True)
    monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")
    monkeypatch.setattr(v2, "_enrich_point_priors", lambda sdk, rows: None)

    def _fts(_sdk, entity_type, query, limit=3, *, session_id=None):
        calls.append((entity_type, query, limit))
        return []

    monkeypatch.setattr(v2, "_fts_rows", _fts)
    embed = {
        "entities": (
            [{"name": "Padded Lead", "kind": " core:role "}]
            + [{"name": f"subj-{i}", "kind": "core:role"} for i in range(20)]
            + [{"name": f"obj-{i}", "kind": "core:workflow"} for i in range(20)]
        ),
        "events": [{"content": f"ev-{i}"} for i in range(10)],
        "points": [{"content": f"pt-{i}"} for i in range(20)],
    }
    out = v2.search_graph(object(), embed, "", max_queries=40)
    assert out["query_coverage"]["ran"] == {
        "point": 16, "event": 6, "object": 9, "subject": 9}
    queried = {(entity_type, query) for entity_type, query, _ in calls}
    assert ("subject", "Padded Lead") in queried
    assert ("subject", "subj-0") in queried
    assert ("object", "obj-0") in queried
    first_limit = {}
    for entity_type, _query, limit in calls:
        first_limit.setdefault(entity_type, limit)
    assert first_limit["point"] == v2._POINT_PRIOR_WINDOW
    assert first_limit["object"] == first_limit["subject"] == 10
    assert first_limit["event"] == 3

    class _Result:
        def __init__(self):
            self.result_set = [["p1", ["Acme"], "2026-01-01", "2026-01-01",
                                ["o1"], ["s1"], ["Sales Lead"]]]

    class _Graph:
        def ro_query(self, cypher, params=None):
            return _Result()

    class _Proj:
        g = _Graph()

    class _SDK:
        def _get_proj(self):
            return _Proj()

    rows = [{"id": "p1"}]
    assert orig_enrich(_SDK(), rows) is None
    assert rows[0]["about_entities"] == ["Acme"]
    assert rows[0]["about_subject_entities"] == ["Sales Lead"]
    assert v2._attachments_preserved(
        rows[0], {"about_entities": ["Acme", "Sales Lead"]}) is True
    assert v2._attachments_preserved(
        rows[0], {"about_entities": ["Acme", "Missing Subject"]}) is False
    # An unreadable attachment channel is UNKNOWN (fail-open), not empty.
    assert v2._attachments_preserved(
        rows[0], {"about_entities": ["Acme"],
                  "about_subject_entities": "corrupt"}) is True


def test_resolution_prompt_cap_identity_fold_and_value_multiset_allowance():
    """The resolution table caps at 120 with a truncation note that forbids
    asserting truncated names new; neutral frame possessives no longer break
    scope; equal value multisets fold unless a shared anchor conflicts."""
    existing = [{"id": f"o{i}", "name": f"Entity {i}", "kind": "core:organization"}
                for i in range(130)]
    prompt = v2._resolution_prompt(existing, ["New One"])
    shown = [line for line in prompt.splitlines() if line.startswith("- o")]
    assert len(shown) == 120
    assert "o119" in prompt and "o120" not in prompt
    assert "TRUNCATED" in prompt and "130" in prompt
    assert "never in `new`" in prompt
    small = v2._resolution_prompt(existing[:2], ["New One"])
    assert "TRUNCATED" not in small

    neutral_a = "NordicFreight's 6pm order cutoff cannot make the morning restaurant slots"
    neutral_b = "NordicFreight's 6pm order cutoff cannot make our morning restaurant slots"
    assert v2.hard_never_across_difference(neutral_a, neutral_b) is None
    assert v2.fold_allowed(neutral_a, neutral_b) is False

    reordered_a = (
        "Eighteen restaurant accounts are held today, leaving twenty-two "
        "outstanding against the target of forty.")
    reordered_b = (
        "The target is forty restaurant accounts; eighteen are held today "
        "and twenty-two are outstanding.")
    assert v2.hard_never_across_difference(reordered_a, reordered_b) is None
    # A shared anchor bound to different values is still refused.
    assert v2.hard_never_across_difference(
        "we have 2 cats and 3 dogs", "we have 3 cats and 2 dogs") == "number"
    # A following-noun value swap is refused even when the preceding verb is reused.
    assert v2.hard_never_across_difference(
        "Alice owns 2 cats; Bob owns 3 dogs",
        "Alice owns 3 cats; Bob owns 2 dogs") == "number"
    # Pure clause reordering with differing preceding anchors is a paraphrase.
    assert v2.hard_never_across_difference(
        "Alice has 2 cats; Bob owns 3 dogs",
        "Bob owns 3 dogs; Alice has 2 cats") is None
    # A shared anchor bound to the same values in the OPPOSITE order is a
    # different claim, not a reordering paraphrase.
    assert v2.hard_never_across_difference(
        "cost fell from 40 to 30", "cost fell from 30 to 40") == "number"


def test_goal_value_rung_matches_restatements_and_refuses_differences():
    """Value-anchored goal rung resolves reworded goals/targets across exact/bare kinds,
    disambiguates matching dates, and refuses date/unit/currency/negation/noun swaps.
    """
    dec = {"id": "g_dec", "name": "reach 40 restaurant accounts by December", "kind": "core:goal"}
    mar = {"id": "g_mar", "name": "reach 40 restaurant accounts by March", "kind": "core:goal"}

    ex, mode = v2._find_existing_entity([dec], "forty accounts by the end of December", "core:goal")
    assert ex is not None and ex["id"] == "g_dec" and mode == "goal_value"

    # Word-to-numeral goal restatement matches (note 50% vs 50 percent intentionally stays split)
    pct = {"id": "g_pct", "name": "reach 50 percent revenue margin", "kind": "core:goal"}
    ex_pct, mode_pct = v2._find_existing_entity([pct], "reach fifty percent revenue margin", "core:goal")
    assert ex_pct is not None and ex_pct["id"] == "g_pct" and mode_pct == "goal_value"
    assert v2._goal_unit_families("reach 50 per cent revenue margin") == frozenset({"percent"})
    assert v2._find_existing_entity([pct], "reach fifty per cent revenue margin", "core:goal") == (
        pct, "goal_value",
    )
    sek = {"id": "g_sek", "name": "reach 50 sek annual revenue", "kind": "core:goal"}
    assert v2._goal_unit_families("reach 50 kr annual revenue") == frozenset({"kr"})
    assert v2._goal_unit_families("reach 50 sek annual revenue") == frozenset({"sek"})
    ex_sek, mode_sek = v2._find_existing_entity([sek], "reach fifty sek annual revenue", "core:goal")
    assert ex_sek is not None and ex_sek["id"] == "g_sek" and mode_sek == "goal_value"
    assert v2._find_existing_entity([sek], "reach fifty kr annual revenue", "core:goal") == (
        None, "none",
    )

    # portfolio:allocationTarget is covered while non-goal kinds stay excluded
    at = {"id": "at1", "name": "hold 60% equities by Q4", "kind": "portfolio:allocationTarget"}
    ex_at, mode_at = v2._find_existing_entity([at], "hold 60% target equities by Q4", "allocationTarget")
    assert ex_at is not None and ex_at["id"] == "at1" and mode_at == "goal_value"

    # Exact folded kind outranks bare kind instead of collapsing to ambiguous
    # (the second goal kind is `core:target`, a DECLARED goal-value kind — the
    # fixture used an undeclared `ops:goal` while the entity gate admitted any
    # bare-name hit; #5202 repairs an undeclared namespace to `core:other`)
    ops_goal = {"id": "g_ops", "name": "reach 40 restaurant accounts by December", "kind": "core:target"}
    ex_prio, mode_prio = v2._find_existing_entity(
        [ops_goal, dec], "forty accounts by the end of December", "core:goal",
    )
    assert ex_prio is not None and ex_prio["id"] == "g_dec" and mode_prio == "goal_value"

    # Date disambiguation vs refusal when only wrong month exists
    ex_disambig, mode_disambig = v2._find_existing_entity(
        [dec, mar], "forty accounts by the end of December", "core:goal",
    )
    assert ex_disambig is not None and ex_disambig["id"] == "g_dec" and mode_disambig == "goal_value"
    assert v2._find_existing_entity(
        [mar], "forty accounts by the end of December", "core:goal",
    ) == (None, "none")

    # Negative controls: mismatched unit/currency (including slash-attached, yen, unitless vs unitful, value swap),
    # negation, proper noun, missing content token, non-goal kinds
    for cand_s, query_s in (
        ("reach $50 revenue", "reach 50% revenue"),
        ("reach £50 revenue", "reach €50 revenue"),
    ):
        assert v2._find_by_goal_value(
            [{"id": "n1", "name": cand_s, "kind": "core:goal"}], query_s, "core:goal",
        ) is None
    negative_pairs = [
        ("reach $50 annual revenue", "reach fifty percent annual revenue", "core:goal"),
        ("reach 50 percent annual revenue", "attain fifty annual revenue", "core:goal"),
        ("reach 50 per cent annual revenue", "attain fifty annual revenue", "core:goal"),
        ("reach 50 sek annual revenue", "reach fifty dollars annual revenue", "core:goal"),
        ("reach 50 kr annual revenue", "attain fifty annual revenue", "core:goal"),
        ("reach 50 percent annual revenue", "attain fifty dollars annual revenue", "core:goal"),
        ("reach 50 dollars/month revenue", "attain 50 revenue per month", "core:goal"),
        ("reach 50 yen annual revenue", "attain fifty annual revenue", "core:goal"),
        ("reach £50 revenue", "reach fifty euros revenue", "core:goal"),
        ("grow from 10 to 40 accounts", "grow from 40 to 10 accounts", "core:goal"),
        ("do not spend 40 hours", "spend forty hours", "core:goal"),
        ("reach 40 accounts for Alice", "reach forty accounts for Bob", "core:goal"),
        ("reach 40 stores by December", "forty accounts by the end of December", "core:goal"),
        ("Acme 40", "forty Acme", "core:organization"),
        ("reach 40 accounts objective", "reach forty accounts objective", "objective"),
        ("reach 40 accounts okr", "reach forty accounts okr", "okr"),
    ]
    for cand_name, query_name, kind in negative_pairs:
        got = v2._find_existing_entity(
            [{"id": "n1", "name": cand_name, "kind": kind}], query_name, kind,
        )
        assert got == (None, "none"), (cand_name, query_name, kind, got)

    # True two-candidate match within same date/value stays ambiguous
    dup = [
        dec,
        {"id": "g_dec_2", "name": "onboard 40 enterprise accounts by December", "kind": "core:goal"},
    ]
    assert v2._find_existing_entity(dup, "forty accounts by the end of December", "core:goal") == (
        None, "ambiguous",
    )


def test_write_path_goal_dedup_renames_refs_preserves_supersedes_and_mints_new(monkeypatch):
    """Write path binds restated goals (including whitespace/multi-variant/homonym/held cases),
    rewrites Points/Events/Slots/Relations in `execute_embed`, preserves explicit `supersedes`
    end-to-end in `extract_session_v2`, and mints genuinely new goals.
    """
    existing = {"id": "g1", "name": "reach 40 restaurant accounts by December", "kind": "core:goal"}
    acme = {"id": "org1", "name": "Acme", "kind": "core:organization"}
    search = {
        "mode": "real",
        "degraded": False,
        "reason": None,
        "entities": [existing, acme],
        "points": [],
        "events": [],
        "query_coverage": {
            "derived": {"object": 1, "event": 0, "point": 0},
            "ran": {"object": 1, "event": 0, "point": 0},
            "failed": {"object": 0, "event": 0, "point": 0},
        },
        "query_results": {"ran": [], "failed": []},
    }

    res = v2.resolve_entities(
        [{"name": "forty accounts by the end of December", "kind": "core:goal"}],
        search,
        model=None,
    )
    assert res["map"]["forty accounts by the end of December"]["id"] == "g1"
    assert res["new"] == [] and res["held"] == []
    renamed = v2._apply_entity_resolution(
        {"entities": [{"name": "forty accounts by the end of December", "kind": "core:goal"}]},
        res["map"],
    )
    assert renamed["entities"][0]["name"] == existing["name"]

    # Direct execute_embed collapses multiple restated goals (including whitespace), rewrites Point/Event/Slots/Relations
    direct_out = v2.execute_embed(
        {
            "entities": [
                {"name": " forty accounts by the end of December ", "kind": "core:goal"},
                {"name": "40 restaurant accounts by December end", "kind": "core:goal"},
                {"name": existing["name"], "kind": "core:goal"},
                {"name": "Acme", "kind": "core:organization"},
            ],
            "points": [{
                "content": "We are targeting 40 restaurant accounts before year end.",
                "kind": "core:claim",
                "about_entities": [" forty accounts by the end of December ", "Acme"],
                "slots": {
                    "subject": [{"name": "Acme", "kind": "core:organization"}],
                    "object": [{"name": "40 restaurant accounts by December end", "kind": "core:goal"}],
                },
                "quote": "forty accounts by the end of December",
                "speaker": "user",
            }],
            "events": [{
                "content": "Q4 Goal Review covering the 40 accounts goal.",
                "eventKind": "core:occurrence",
                "about_entities": [" forty accounts by the end of December "],
                "slots": {
                    "object": [{"name": "40 restaurant accounts by December end", "kind": "core:goal"}],
                },
                "quote": "Q4 Goal Review",
                "speaker": "user",
            }],
            "operators": [],
            "relations": [{
                "src": "Acme",
                "dst": "40 restaurant accounts by December end",
                "predicate": "dependsOn",
            }],
        },
        search,
        session_id="s1",
    )
    assert any(r.get("found") is True and "g1" in r.get("note", "") for r in direct_out["link_before_create"])
    assert [e["name"] for e in direct_out["payload"]["entities"]] == [existing["name"], "Acme"]
    _assert_l1_ok(direct_out["payload"])
    assert direct_out["payload"]["points"][0]["about_entities"] == [existing["name"], "Acme"]
    assert direct_out["payload"]["points"][0]["slots"]["object"][0]["name"] == existing["name"]
    assert direct_out["payload"]["events"][0]["about_entities"] == [existing["name"]]
    assert direct_out["payload"]["events"][0]["slots"]["object"][0]["name"] == existing["name"]
    assert len(direct_out["relations"]) == 1
    assert direct_out["relations"][0]["dst"] == existing["name"]

    # Duplicate whitespace variants of the same (name, kind) must still rewrite about_entities (ws2)
    ws2_out = v2.execute_embed(
        {
            "entities": [
                {"name": " forty accounts by the end of December", "kind": "core:goal"},
                {"name": "forty accounts by the end of December ", "kind": "core:goal"},
            ],
            "points": [{
                "content": "Both spellings refer to the same goal.",
                "kind": "core:claim",
                "about_entities": ["forty accounts by the end of December "],
                "quote": "forty accounts",
                "speaker": "user",
            }],
        },
        search,
        session_id="s-ws2",
    )
    assert ws2_out["payload"]["points"][0]["about_entities"] == [existing["name"]]
    _assert_l1_ok(ws2_out["payload"])

    # Held canonical entity blocks restated goal + strips carrier refs; order-independent across mixed-kind homonyms
    held_out = v2.execute_embed(
        {
            "entities": [{"name": "forty accounts by the end of December", "kind": "core:goal"}],
            "points": [{
                "content": "Forty accounts by December end.",
                "kind": "core:claim",
                "about_entities": ["forty accounts by the end of December"],
                "quote": "forty accounts",
                "speaker": "user",
            }],
        },
        search,
        session_id="s-held",
        held_entities={existing["name"]: "disambiguation_undecided"},
    )
    assert held_out["payload"]["entities"] == []
    assert any(h["ref"] == "forty accounts by the end of December" for h in held_out["held"])
    assert held_out["payload"]["points"][0]["about_entities"] == []
    _assert_l1_ok(held_out["payload"])

    for _hom_order in (
        [{"name": "forty accounts by December", "kind": "core:goal"},
         {"name": "forty accounts by December", "kind": "core:organization"}],
        [{"name": "forty accounts by December", "kind": "core:organization"},
         {"name": "forty accounts by December", "kind": "core:goal"}],
    ):
        _hh = v2.execute_embed(
            {
                "entities": _hom_order,
                "points": [{
                    "content": "Org owns the goal.",
                    "kind": "core:claim",
                    "about_entities": [" forty accounts by December "],
                    "slots": {
                        "subject": [{"name": "forty accounts by December", "kind": "core:organization"}],
                        "object": [{"name": "forty accounts by December", "kind": "core:goal"}],
                    },
                    "quote": "Org",
                    "speaker": "user",
                }],
            },
            search,
            session_id="s-held-hom-order",
            held_entities={existing["name"]: "disambiguation_undecided"},
        )
        _assert_l1_ok(_hh["payload"])
        assert [(e["name"], e["kind"]) for e in _hh["payload"]["entities"]] == [
            ("forty accounts by December", "core:organization")
        ]
        assert _hh["payload"]["points"][0]["about_entities"] == ["forty accounts by December"]
        assert "object" not in (_hh["payload"]["points"][0].get("slots") or {})
        assert _hh["payload"]["points"][0]["slots"]["subject"][0]["name"] == "forty accounts by December"

    # Mixed-kind homonym renames ONLY the goal entity/slot (including whitespace + dual goal-value homonyms),
    # leaving sibling org + its slot/relation intact in BOTH execute_embed AND end-to-end extract_session_v2
    homonym_out = v2.execute_embed(
        {
            "entities": [
                {"name": "forty accounts by December", "kind": "core:goal"},
                {"name": "forty accounts by December", "kind": "core:organization"},
                {"name": "Acme", "kind": "core:organization"},
            ],
            "points": [{
                "content": "The team owns the 40 accounts goal.",
                "kind": "core:claim",
                "about_entities": [" forty accounts by December "],
                "slots": {
                    "subject": [{"name": "forty accounts by December", "kind": "core:organization"}],
                    "object": [{"name": "forty accounts by December", "kind": "core:goal"}],
                },
                "quote": "40 accounts",
                "speaker": "user",
            }],
            "relations": [{"src": "Acme", "dst": "forty accounts by December", "predicate": "serves"}],
        },
        search,
        session_id="s-homonym",
    )
    _assert_l1_ok(homonym_out["payload"])
    assert {(e["name"], e["kind"]) for e in homonym_out["payload"]["entities"]} == {
        (existing["name"], "core:goal"),
        ("forty accounts by December", "core:organization"),
        ("Acme", "core:organization"),
    }
    hom_slots = homonym_out["payload"]["points"][0]["slots"]
    assert hom_slots["subject"][0]["name"] == "forty accounts by December"
    assert hom_slots["object"][0]["name"] == existing["name"]
    assert homonym_out["relations"][0]["dst"] == "forty accounts by December"

    # Goal-value homonym across TWO declared goal-value kinds (core:goal +
    # core:target): the goal entity renames onto the existing one, the target
    # does not (the value rung never folds across kinds), and about_entities
    # still resolves to a surviving entity — zero dangling refs. (The fixture
    # named `ops:goal`, an undeclared namespace the loose bare-name gate used
    # to admit; #5202 repairs that to core:other.)
    dual_goal_out = v2.execute_embed(
        {
            "entities": [
                {"name": "forty accounts by December", "kind": "core:goal"},
                {"name": "forty accounts by December", "kind": "core:target"},
            ],
            "points": [{
                "content": "Goal and target restated.",
                "kind": "core:claim",
                "about_entities": ["forty accounts by December"],
                "quote": "forty accounts",
                "speaker": "user",
            }],
        },
        search,
        session_id="s-dual-gt",
    )
    _assert_l1_ok(dual_goal_out["payload"])
    assert {(e["name"], e["kind"]) for e in dual_goal_out["payload"]["entities"]} == {
        (existing["name"], "core:goal"),
        ("forty accounts by December", "core:target"),
    }
    assert dual_goal_out["payload"]["points"][0]["about_entities"] == [
        "forty accounts by December"
    ]

    # Explicit supersedes must NOT collapse via _find_by_goal_value — both direct AND end-to-end in extract_session_v2
    sup_ref = [{"name": "forty accounts by the end of December", "kind": "core:goal",
                "lifecycle": "created", "supersedes": existing["name"]}]
    sup_res = v2.resolve_entities(sup_ref, search, model=None)
    assert sup_res["map"] == {} and "forty accounts by the end of December" in sup_res["new"]

    class _SupersedeModel:
        max_tokens = None

        def complete(self, *, system: str, user: str, max_tokens: int | None = None):
            if "STORY SUMMARIZER" in system:
                return "We replaced the old goal with forty accounts by the end of December."
            if "GRAPH MAPPER" in system:
                return json.dumps({
                    "entities": sup_ref,
                    "events": [],
                    "points": [{
                        "content": "Forty accounts by the end of December replaces the old goal.",
                        "pointKind": "statement",
                        "about_entities": ["forty accounts by the end of December"],
                    }],
                    "operators": [],
                    "chain_notes": [],
                    "link_before_create": [],
                })
            if "GAP REVIEWER" in system:
                return json.dumps({
                    "entities": [], "events": [], "points": [],
                    "operators": [], "chain_notes": [], "link_before_create": [],
                })
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": ["forty accounts by the end of December"]})
            raise AssertionError(f"unexpected system prompt: {system[:60]}")

    monkeypatch.setattr(v2, "search_graph", lambda *a, **kw: search)
    e2e_sup = v2.extract_session_v2(
        _SupersedeModel(),
        [{"role": "user", "content": "Actually forty accounts by the end of December instead."}],
        session_id="s-sup-e2e",
    )
    assert "forty accounts by the end of December" in {
        e["name"] for e in e2e_sup["payload"]["entities"]
    }
    assert any(
        s.get("superseded") == "g1"
        and s.get("supersedes_by") == "forty accounts by the end of December"
        for s in e2e_sup["payload"]["supersessions"]
    ), e2e_sup["payload"]["supersessions"]

    # End-to-end extract_session_v2 mixed-kind homonym isolation
    class _HomonymModel:
        max_tokens = None

        def complete(self, *, system: str, user: str, max_tokens: int | None = None):
            if "STORY SUMMARIZER" in system:
                return "Acme serves the forty accounts by December org toward forty accounts by December goal."
            if "GRAPH MAPPER" in system:
                return json.dumps({
                    "entities": [
                        {"name": "forty accounts by December", "kind": "core:goal"},
                        {"name": "forty accounts by December", "kind": "core:organization"},
                        {"name": "Acme", "kind": "core:organization"},
                    ],
                    "events": [],
                    "points": [{
                        "content": "Forty accounts org owns forty accounts goal.",
                        "pointKind": "statement",
                        "about_entities": ["Acme", "forty accounts by December"],
                        "slots": {
                            "subject": [{"name": "forty accounts by December", "kind": "core:organization"}],
                            "object": [{"name": "forty accounts by December", "kind": "core:goal"}],
                        },
                    }],
                    "relations": [{"src": "Acme", "dst": "forty accounts by December", "predicate": "serves"}],
                    "operators": [],
                    "chain_notes": [],
                    "link_before_create": [],
                })
            if "GAP REVIEWER" in system:
                return json.dumps({
                    "entities": [], "events": [], "points": [],
                    "operators": [], "chain_notes": [], "link_before_create": [],
                })
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": ["forty accounts by December", "Acme"]})
            raise AssertionError(f"unexpected system prompt: {system[:60]}")

    e2e_hom = v2.extract_session_v2(
        _HomonymModel(),
        [{"role": "user", "content": "Acme serves the forty accounts by December team, which set a goal of forty accounts by December."}],
        session_id="s-hom-e2e",
    )
    _assert_l1_ok(e2e_hom["payload"])
    assert {(e["name"], e["kind"]) for e in e2e_hom["payload"]["entities"]} == {
        (existing["name"], "core:goal"),
        ("forty accounts by December", "core:organization"),
        ("Acme", "core:organization"),
    }
    e2e_slots = e2e_hom["payload"]["points"][0]["slots"]
    assert e2e_slots["subject"][0]["name"] == "forty accounts by December"
    assert e2e_slots["object"][0]["name"] == existing["name"]
    assert len(e2e_hom["relations"]) == 1
    assert e2e_hom["relations"][0]["dst"] == "forty accounts by December"

    # Genuinely new goal still mints cleanly
    new_out = v2.execute_embed(
        {"entities": [{"name": "reduce churn below 5 percent", "kind": "core:goal"}]},
        search,
        session_id="s3",
    )
    assert [e["name"] for e in new_out["payload"]["entities"]] == ["reduce churn below 5 percent"]

    # R4 P0/P1/P2 regressions: whitespace name_map fallback, cross-namespace & kind homonyms,
    # indirectly-held goal + surviving target, and Phase-2 multi-match HOLD_AMBIGUOUS
    ws_search = {
        "entities": [{"id": "g_ws", "name": "reach 40 restaurant accounts by December", "kind": "core:goal"}],
        "points": [],
        "events": [],
    }
    ws_out = v2.execute_embed(
        {
            "entities": [{"name": "forty accounts by the end of December", "kind": "core:goal"}],
            "points": [{
                "content": "Team targets forty accounts.",
                "pointKind": "statement",
                "about_entities": [" forty accounts by the end of December "],
            }],
        },
        ws_search,
        session_id="s-ws",
    )
    _assert_l1_ok(ws_out["payload"])
    assert ws_out["payload"]["points"][0]["about_entities"] == ["reach 40 restaurant accounts by December"]

    ws_e2e_search = {
        "entities": [{"id": "org_acme", "name": "Acme Corp", "kind": "core:organization"}],
        "points": [],
        "events": [],
    }

    class _WhitespaceSessionModel:
        max_tokens = None

        def complete(self, *, system: str, user: str, max_tokens: int | None = None):
            if "STORY SUMMARIZER" in system:
                return "Acme advances forty accounts."
            if "GRAPH MAPPER" in system:
                return json.dumps({
                    "entities": [{"name": " Acme ", "kind": "core:organization"}],
                    "events": [],
                    "points": [{
                        "content": "Acme tracks accounts.",
                        "pointKind": "statement",
                        "about_entities": ["Acme"],
                    }],
                    "relations": [],
                    "operators": [],
                    "chain_notes": [],
                    "link_before_create": [],
                })
            if "GAP REVIEWER" in system:
                return json.dumps({
                    "entities": [], "events": [], "points": [],
                    "operators": [], "chain_notes": [], "link_before_create": [],
                })
            if "ENTITY RESOLUTION" in system:
                return json.dumps({
                    "resolutions": [{"name": "Acme", "resolves_to": "org_acme"}],
                    "new": [],
                })
            raise AssertionError(f"unexpected system prompt: {system[:60]}")

    monkeypatch.setattr(v2, "search_graph", lambda *a, **kw: dict(ws_e2e_search))
    ws_e2e = v2.extract_session_v2(
        _WhitespaceSessionModel(),
        [{"role": "user", "content": "Acme tracks accounts."}],
        session_id="s-ws-e2e",
    )
    _assert_l1_ok(ws_e2e["payload"])
    assert {(e["name"], e["kind"]) for e in ws_e2e["payload"]["entities"]} == {("Acme Corp", "core:organization")}
    assert ws_e2e["payload"]["points"][0]["about_entities"] == ["Acme Corp"]

    # Cross-namespace goals (core:goal + core:target) sharing identical name resolve to distinct targets
    ns_search = {
        "entities": [
            {"id": "g_core", "name": "reach 40 restaurant accounts by December", "kind": "core:goal"},
            {"id": "g_ops", "name": "onboard 40 accounts before December ends", "kind": "core:target"},
        ],
        "points": [],
        "events": [],
    }
    ns_out = v2.execute_embed(
        {
            "entities": [
                {"name": "forty accounts by the end of December", "kind": "core:goal"},
                {"name": "forty accounts by the end of December", "kind": "core:target"},
            ],
            "points": [{
                "content": "Both core and ops goals align.",
                "pointKind": "statement",
                "about_entities": ["forty accounts by the end of December"],
            }],
        },
        ns_search,
        session_id="s-ns",
    )
    _assert_l1_ok(ns_out["payload"])
    assert {(e["name"], e["kind"]) for e in ns_out["payload"]["entities"]} == {
        ("reach 40 restaurant accounts by December", "core:goal"),
        ("onboard 40 accounts before December ends", "core:target"),
    }
    assert set(ns_out["payload"]["points"][0]["about_entities"]) == {
        "reach 40 restaurant accounts by December",
        "onboard 40 accounts before December ends",
    }
    assert sum(
        1 for r in ns_out["link_before_create"]
        if r.get("searched_for", "").startswith("entity ") and r.get("found") is True
    ) == 2

    # core:goal + core:target homonyms sharing identical name stay distinct and rewrite cleanly
    gt_search = {
        "entities": [
            {"id": "g1", "name": "reach 40 restaurant accounts by December", "kind": "core:goal"},
            {"id": "t1", "name": "target 40 restaurant accounts by December milestone", "kind": "core:target"},
        ],
        "points": [],
        "events": [],
    }
    gt_out = v2.execute_embed(
        {
            "entities": [
                {"name": "forty accounts by the end of December", "kind": "core:goal"},
                {"name": "forty accounts by the end of December", "kind": "core:target"},
            ],
            "points": [{
                "content": "Goal and target aligned.",
                "pointKind": "statement",
                "about_entities": ["forty accounts by the end of December"],
            }],
        },
        gt_search,
        session_id="s-gt",
    )
    _assert_l1_ok(gt_out["payload"])
    assert {(e["name"], e["kind"]) for e in gt_out["payload"]["entities"]} == {
        ("reach 40 restaurant accounts by December", "core:goal"),
        ("target 40 restaurant accounts by December milestone", "core:target"),
    }
    assert set(gt_out["payload"]["points"][0]["about_entities"]) == {
        "reach 40 restaurant accounts by December",
        "target 40 restaurant accounts by December milestone",
    }
    assert sum(
        1 for r in gt_out["link_before_create"]
        if r.get("searched_for", "").startswith("entity ") and r.get("found") is True
    ) == 2

    # Indirectly-held core:goal + surviving renamed core:target with same exact string (both orders, with slots)
    ret_gt_search = {
        "entities": [
            {"id": "g_ret", "name": "reach 40 restaurant accounts by December", "kind": "core:goal", "status": "retired"},
            {"id": "t1", "name": "target 40 restaurant accounts by December milestone", "kind": "core:target", "status": "live"},
        ],
        "points": [],
        "events": [],
    }
    for gt_pair in (
        [
            {"name": "forty accounts by the end of December", "kind": "core:goal"},
            {"name": "forty accounts by the end of December", "kind": "core:target"},
        ],
        [
            {"name": "forty accounts by the end of December", "kind": "core:target"},
            {"name": "forty accounts by the end of December", "kind": "core:goal"},
        ],
    ):
        ind_gt_out = v2.execute_embed(
            {
                "entities": gt_pair,
                "points": [{
                    "content": "Target remains active.",
                    "pointKind": "statement",
                    "about_entities": ["forty accounts by the end of December"],
                    "slots": {
                        "subject": [{"name": "forty accounts by the end of December", "kind": "core:target"}],
                        "object": [{"name": "forty accounts by the end of December", "kind": "core:goal"}],
                    },
                }],
            },
            ret_gt_search,
            held_entities={"reach 40 restaurant accounts by December": v2.HOLD_VETOED},
            session_id="s-ind-gt",
        )
        _assert_l1_ok(ind_gt_out["payload"])
        assert {(e["name"], e["kind"]) for e in ind_gt_out["payload"]["entities"]} == {
            ("target 40 restaurant accounts by December milestone", "core:target"),
        }
        assert ind_gt_out["payload"]["points"][0]["about_entities"] == [
            "target 40 restaurant accounts by December milestone"
        ]
        assert ind_gt_out["payload"]["points"][0]["slots"]["subject"][0]["name"] == (
            "target 40 restaurant accounts by December milestone"
        )
        assert "object" not in (ind_gt_out["payload"]["points"][0].get("slots") or {})
        assert any(
            h["ref"] == "forty accounts by the end of December" and h["reason"] == v2.HOLD_VETOED
            for h in ind_gt_out["held"]
        )
        assert sum(
            1 for r in ind_gt_out["link_before_create"]
            if r.get("searched_for", "").startswith("entity ") and r.get("found") is True
        ) == 1

    # Direct caller passing held_entity_keys keyed on canonical goal name also holds restated goal
    canon_held_out = v2.execute_embed(
        {
            "entities": [
                {"name": "forty accounts by the end of December", "kind": "core:goal"},
                {"name": "Forty accounts by the end of December", "kind": "core:organization"},
            ],
            "points": [{
                "content": "Org persists independently.",
                "pointKind": "statement",
                "about_entities": ["forty accounts by the end of December"],
            }],
        },
        ret_gt_search,
        held_entity_keys={("reach 40 restaurant accounts by December", "core:goal"): v2.HOLD_VETOED},
        session_id="s-canon-kh",
    )
    _assert_l1_ok(canon_held_out["payload"])
    assert {(e["name"], e["kind"]) for e in canon_held_out["payload"]["entities"]} == {
        ("Forty accounts by the end of December", "core:organization"),
    }
    assert any(h["reason"] == v2.HOLD_VETOED for h in canon_held_out["held"])

    # Case-differing homonym hold order independence: held goal must not drop surviving org in either order
    for ent_pair in (
        [
            {"name": "forty accounts by December", "kind": "core:goal"},
            {"name": "Forty accounts by December", "kind": "core:organization"},
        ],
        [
            {"name": "Forty accounts by December", "kind": "core:organization"},
            {"name": "forty accounts by December", "kind": "core:goal"},
        ],
    ):
        for ab_ref in ("Forty accounts by December", "forty accounts by December"):
            case_out = v2.execute_embed(
                {
                    "entities": ent_pair,
                    "points": [{
                        "content": "Organization owns the milestone.",
                        "pointKind": "statement",
                        "about_entities": [ab_ref],
                    }],
                },
                ret_gt_search,
                held_entities={"reach 40 restaurant accounts by December": v2.HOLD_DISAMBIGUATION_UNDECIDED},
                session_id="s-case-order",
            )
            _assert_l1_ok(case_out["payload"])
            assert {(e["name"], e["kind"]) for e in case_out["payload"]["entities"]} == {
                ("Forty accounts by December", "core:organization")
            }
            assert case_out["payload"]["points"][0]["about_entities"] == ["Forty accounts by December"]
            assert any(h["reason"] == v2.HOLD_DISAMBIGUATION_UNDECIDED for h in case_out["held"])

    # Phase-2 multi-BAND_MERGE homonym -> HOLD_AMBIGUOUS, vetoes=[], no HOLD_VETOED
    amb_pair = [
        {"name": "Q4 Launch", "kind": "core:goal"},
        {"name": "Q4 Launch", "kind": "core:other"},
    ]
    amb_search = {
        "entities": [
            {"id": "e_amb1", "name": "Q4 Launch Initiative", "kind": "core:goal"},
        ],
        "points": [],
        "events": [],
    }

    class _BandMergeModel:
        max_tokens = None

        def complete(self, *, system: str, user: str, max_tokens: int | None = None):
            if "ENTITY RESOLUTION" in system:
                return json.dumps({
                    "resolutions": [{"name": "Q4 Launch", "resolves_to": "e_amb1"}],
                    "new": [],
                })
            raise AssertionError(f"unexpected system prompt: {system[:60]}")

    amb_res = v2.resolve_entities(
        amb_pair,
        amb_search,
        model=_BandMergeModel(),
        narrative="Q4 Launch runs cleanly.",
    )
    assert len(amb_res["held"]) == 2
    assert all(h["reason"] == v2.HOLD_AMBIGUOUS and h["vetoes"] == [] for h in amb_res["held"])

    # End-to-end extract_session_v2 mixed-kind homonym where Apple (org) resolves via kind_map while Apple (goal) is held
    apple_search = {
        "entities": [
            {"id": "org_apple", "name": "Apple Inc", "kind": "core:organization"},
        ],
        "points": [],
        "events": [],
    }
    monkeypatch.setattr(v2, "search_graph", lambda *a, **kw: dict(apple_search))

    class _AppleMixedModel:
        max_tokens = None

        def complete(self, *, system: str, user: str, max_tokens: int | None = None):
            if "STORY SUMMARIZER" in system:
                return "Apple Inc pursues Apple."
            if "GRAPH MAPPER" in system:
                return json.dumps({
                    "entities": [
                        {"name": "Apple", "kind": "core:organization"},
                        {"name": "Apple", "kind": "core:goal"},
                    ],
                    "events": [],
                    "points": [{
                        "content": "Apple Inc updates strategy.",
                        "pointKind": "statement",
                        "about_entities": ["Apple"],
                    }],
                    "relations": [],
                    "operators": [],
                    "chain_notes": [],
                    "link_before_create": [],
                })
            if "GAP REVIEWER" in system:
                return json.dumps({"entities": [], "events": [], "points": [], "operators": [], "chain_notes": [], "link_before_create": []})
            if "ENTITY RESOLUTION" in system:
                return json.dumps({
                    "resolutions": [{"name": "Apple", "resolves_to": "org_apple"}],
                    "new": [],
                })
            raise AssertionError(f"unexpected system prompt: {system[:60]}")

    apple_out = v2.extract_session_v2(
        _AppleMixedModel(),
        [{"role": "user", "content": "Apple Inc pursues Apple goal."}],
        session_id="s-apple-mixed",
    )
    _assert_l1_ok(apple_out["payload"])
    assert {(e["name"], e["kind"]) for e in apple_out["payload"]["entities"]} == {("Apple Inc", "core:organization")}
    assert apple_out["payload"]["points"][0]["about_entities"] == ["Apple Inc"]
    assert any(r.get("found") is True and "org_apple" in r.get("note", "") for r in apple_out["link_before_create"])
    assert any(
        h["ref"] == "Apple" and h.get("kind") == "entity" and h.get("reason") == v2.HOLD_DISAMBIGUATION_UNDECIDED
        for h in apple_out["held"]
    )
    assert len(apple_out["resolution_held"]) == 1
    assert apple_out["error_census"]["entity_identity_held"] == 1

    # Held minted/unclassified homonym kind is still held despite repair to core:other, and strips slots/counters
    class _BogusKindMixedModel:
        max_tokens = None

        def complete(self, *, system: str, user: str, max_tokens: int | None = None):
            if "STORY SUMMARIZER" in system:
                return "Apple Inc pursues Apple."
            if "GRAPH MAPPER" in system:
                return json.dumps({
                    "entities": [
                        {"name": "Apple", "kind": "core:organization"},
                        {"name": "Apple", "kind": "invented:bogus"},
                    ],
                    "events": [],
                    "points": [{
                        "content": "Apple Inc updates strategy.",
                        "pointKind": "statement",
                        "about_entities": ["Apple"],
                        "slots": {"object": [{"name": "Apple", "kind": "invented:bogus"}]},
                    }],
                    "relations": [], "operators": [], "chain_notes": [], "link_before_create": [],
                })
            if "GAP REVIEWER" in system:
                return json.dumps({"entities": [], "events": [], "points": [], "operators": [], "chain_notes": [], "link_before_create": []})
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [{"name": "Apple", "resolves_to": "org_apple"}], "new": []})
            raise AssertionError(f"unexpected system prompt: {system[:60]}")

    bogus_out = v2.extract_session_v2(
        _BogusKindMixedModel(),
        [{"role": "user", "content": "Apple Inc pursues Apple."}],
        session_id="s-apple-bogus-kind",
    )
    _assert_l1_ok(bogus_out["payload"])
    assert {(e["name"], e["kind"]) for e in bogus_out["payload"]["entities"]} == {("Apple Inc", "core:organization")}
    assert bogus_out["payload"]["points"][0]["about_entities"] == ["Apple Inc"]
    assert "object" not in (bogus_out["payload"]["points"][0].get("slots") or {})
    assert any(h["ref"] == "Apple" for h in bogus_out["held"])
    assert bogus_out["stats"]["held_entity_refs_stripped"] == 1

    # R6 P1/P2 regressions:
    # Part A: held invented:bogus must NOT strip surviving core:other sibling slots/about_entities/relations
    # even when a goal-value rename activates _res_input filtering in execute_embed
    _r6_p1a_search = {
        "entities": [
            {"id": "g1", "name": "reach 40 restaurant accounts by December", "kind": "core:goal"},
        ],
        "points": [],
        "events": [],
    }
    p1a_out = v2.execute_embed(
        {
            "entities": [
                {"name": "forty accounts by December", "kind": "invented:bogus"},
                {"name": "forty accounts by December", "kind": "core:other"},
                {"name": "forty accounts by the end of December", "kind": "core:goal"},
            ],
            "points": [{
                "content": "Core other entity survives beside goal rename.",
                "pointKind": "statement",
                "about_entities": ["forty accounts by December"],
                "slots": {
                    "subject": [{"name": "forty accounts by December", "kind": "core:other"}],
                    "object": [{"name": "forty accounts by December", "kind": "invented:bogus"}],
                },
            }],
            "relations": [{
                "src": "forty accounts by December",
                "dst": "forty accounts by the end of December",
                "predicate": "dependsOn",
            }],
        },
        _r6_p1a_search,
        held_entity_keys={("forty accounts by December", "invented:bogus"): v2.HOLD_DISAMBIGUATION_UNDECIDED},
        session_id="s-r6-p1a",
    )
    _assert_l1_ok(p1a_out["payload"])
    assert {(e["name"], e["kind"]) for e in p1a_out["payload"]["entities"]} == {
        ("forty accounts by December", "core:other"),
        ("reach 40 restaurant accounts by December", "core:goal"),
    }
    assert p1a_out["payload"]["points"][0]["about_entities"] == ["forty accounts by December"]
    _p1a_slots = p1a_out["payload"]["points"][0]["slots"]
    assert list(_p1a_slots) == ["subject"]
    assert [(s["name"], s["kind"]) for s in _p1a_slots["subject"]] == [
        ("forty accounts by December", "core:other"),
    ]
    assert len(p1a_out["relations"]) == 1
    assert p1a_out["relations"][0]["src"] == "forty accounts by December"
    assert p1a_out["relations"][0]["dst"] == "reach 40 restaurant accounts by December"
    assert p1a_out["stats"]["held_entity_refs_stripped"] == 1

    # Part B: held core:goal beside surviving core:target preserves bare kind="target" slot
    p1b_out = v2.execute_embed(
        {
            "entities": [
                {"name": "Launch", "kind": "core:goal"},
                {"name": "Launch", "kind": "core:target"},
            ],
            "points": [{
                "content": "Target launch goal survives.",
                "pointKind": "statement",
                "about_entities": ["Launch"],
                "slots": {"object": [{"name": "Launch", "kind": "target"}]},
            }],
        },
        {"entities": [], "points": [], "events": []},
        held_entity_keys={("Launch", "core:goal"): v2.HOLD_DISAMBIGUATION_UNDECIDED},
        session_id="s-r6-p1b",
    )
    _assert_l1_ok(p1b_out["payload"])
    assert {(e["name"], e["kind"]) for e in p1b_out["payload"]["entities"]} == {("Launch", "core:target")}
    _p1b_slots = p1b_out["payload"]["points"][0]["slots"]
    assert list(_p1b_slots) == ["object"]
    assert [(s["name"], s["kind"]) for s in _p1b_slots["object"]] == [("Launch", "target")]
    assert p1b_out["stats"]["held_entity_refs_stripped"] == 0

    # P2: collapsing case/whitespace about_entities variants onto surviving homonym deduplicates cleanly
    ab_dedup_out = v2.execute_embed(
        {
            "entities": [
                {"name": "Apple", "kind": "core:organization"},
                {"name": "Apple", "kind": "core:food"},
            ],
            "points": [{
                "content": "Apple announcements.",
                "pointKind": "statement",
                "about_entities": ["apple", "Apple"],
            }],
        },
        {"entities": [], "points": [], "events": []},
        held_entity_keys={("Apple", "core:food"): v2.HOLD_DISAMBIGUATION_UNDECIDED},
        session_id="s-r6-p2-dedup",
    )
    _assert_l1_ok(ab_dedup_out["payload"])
    assert ab_dedup_out["payload"]["points"][0]["about_entities"] == ["Apple"]
