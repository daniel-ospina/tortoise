"""Hermetic unit tests for opt-in O11 extractor, Perplexity decider, and Venice Qwen4 (#16175)."""
from __future__ import annotations

import json
from typing import Any

import pytest

from tortoise import extractor_o11 as o11
from tortoise import extractor_v2, model_adapters, token_rates
from tortoise import s2_decision_seam as seam


class _FakeModel:
    def __init__(self, responses: list[str] | Any) -> None:
        self._responses = list(responses) if isinstance(responses, list) else responses
        self.calls: list[dict[str, str]] = []

    def complete(self, *, system: str, user: str, max_tokens: int | None = None) -> str:
        self.calls.append({"system": system, "user": user})
        if callable(self._responses):
            return self._responses(system, user)
        if not self._responses:
            raise RuntimeError("fake model exhausted")
        return self._responses.pop(0)


def _nli_transport(labels_by_needle: dict[str, str]):
    """Build a fake System One transport choosing the label by pair text.

    Keyed by content (not batch position) because the perplexity provider
    sends one item per request (#17731).
    """
    seen: list[dict[str, Any]] = []

    def transport(payload: dict[str, Any]) -> dict[str, Any]:
        seen.append(payload)
        state = payload.get("state") or {}
        items = state.get("items") if isinstance(state, dict) else state
        joined = " ".join(str(item.get("text") or "") for item in items or [])
        chosen = "neutral"
        for needle, label in labels_by_needle.items():
            if needle in joined:
                chosen = label
                break
        answers: dict[str, Any] = {}
        for qname, q in (payload.get("questions") or {}).items():
            criteria = q.get("criteria") or {}
            keys = list(criteria)
            probs = {k: (0.91 if k == chosen else 0.03) for k in keys}
            answers[qname] = {
                "type": "choice",
                "choice": chosen,
                "probabilities": probs,
            }
        return {
            "model": "pplx-decider-flash-v1.3",
            "answers": answers,
            "usage": {"input_tokens": 120, "output_tokens": 0},
        }

    return transport, seen


def test_o11_flag_defaults_off_and_respects_truthy(monkeypatch):
    monkeypatch.delenv(o11.O11_ENV_FLAG, raising=False)
    assert o11.o11_enabled() is False
    assert extractor_v2._o11_enabled() is False

    monkeypatch.setenv(o11.O11_ENV_FLAG, "1")
    assert o11.o11_enabled() is True
    assert extractor_v2._o11_enabled() is True

    monkeypatch.setenv(o11.O11_ENV_FLAG, "false")
    assert o11.o11_enabled() is False


def test_build_c2_spine_context_pins_spine_expands_1hop_and_isolates_workspace():
    entities = [
        {"id": "g1", "name": "Hit 10k users", "kind": "core:goal", "workspace_id": "ws-a"},
        {"id": "p1", "name": "Billing API", "kind": "product-strategy:component", "workspace_id": "ws-a"},
        {"id": "n1", "name": "Invoice Scheduler", "kind": "core:workflow", "workspace_id": "ws-a"},
        {"id": "u1", "name": "Unrelated Note", "kind": "dev:issue", "workspace_id": "ws-a"},
        {"id": "x1", "name": "Other Tenant Billing", "kind": "core:goal", "workspace_id": "ws-b"},
        {"id": "x2", "name": "Missing Workspace Goal", "kind": "core:goal"},
    ]
    relations = [
        {"src_id": "p1", "predicate": "dependsOn", "dst_id": "n1", "workspace_id": "ws-a"},
        {"src_id": "p1", "predicate": "addresses", "dst_id": "g1", "workspace_id": "ws-a"},
        {"src_id": "p1", "predicate": "related", "dst_id": "x1", "workspace_id": "ws-b"},
    ]
    ctx = o11.build_c2_spine_context(
        "The Billing API slowed down during retries.",
        entities,
        relations,
        max_spine=4,
        max_retrieved=4,
        workspace_id="ws-a",
    )
    ids = {e["id"] for e in ctx["entities"]}
    assert "p1" in ids
    assert "n1" in ids  # 1-hop neighbor of p1
    assert "g1" in ids  # pinned spine anchor
    assert "x1" not in ids  # cross-workspace blocked
    assert "x2" not in ids  # missing workspace blocked
    assert "u1" not in ids  # non-matching non-spine issue excluded
    rel_dsts = {r["dst"] for r in ctx["relations"]}
    assert "Other Tenant Billing" not in rel_dsts
    assert "Invoice Scheduler" in rel_dsts

    # A relation that lacks workspace_id is not "global" — it is untagged and
    # must be excluded exactly like an untagged entity.
    untagged = o11.build_c2_spine_context(
        "The Billing API slowed down during retries.",
        entities,
        [{"src_id": "p1", "predicate": "dependsOn", "dst_id": "n1"}],
        workspace_id="ws-a",
    )
    assert untagged["relations"] == []


def test_build_c2_spine_context_respects_caps():
    entities = [
        {"id": f"g{i}", "name": f"Goal {i}", "kind": "core:goal"} for i in range(10)
    ] + [
        {"id": f"d{i}", "name": f"alpha item {i}", "kind": "dev:issue"} for i in range(10)
    ]
    ctx = o11.build_c2_spine_context(
        "alpha item discussion",
        entities,
        max_spine=3,
        max_retrieved=2,
    )
    retrieved = [e for e in ctx["entities"] if not e.get("pinned")]
    pinned = [e for e in ctx["entities"] if e.get("pinned")]
    assert len(retrieved) == 2
    assert len(pinned) == 3


def test_chunk_text_bounded_preserves_content_and_splits_oversized_paragraphs():
    para1 = "First paragraph.\nWith two lines."
    para2 = "Second paragraph. " * 20
    text = f"{para1}\n\n{para2}"
    chunks = o11.chunk_text_bounded(text, max_chars=80)
    assert len(chunks) > 2
    assert all(len(c) <= 80 for c in chunks)
    assert "First paragraph." in chunks[0]
    assert "Second paragraph." in "".join(chunks)

    with pytest.raises(ValueError):
        o11.chunk_text_bounded("abc", max_chars=0)


def test_parse_json_with_salvage_handles_valid_fenced_truncated_and_garbage():
    valid, salv = o11.parse_json_with_salvage('{"entities": [{"name": "A"}]}')
    assert not salv and valid == {"entities": [{"name": "A"}]}

    fenced, salv = o11.parse_json_with_salvage('```json\n{"relations": []}\n```')
    assert not salv and fenced == {"relations": []}

    truncated = (
        '{"entities": [{"name": "Alpha", "kind": "core:team"}, '
        '{"name": "Quoted \\"Beta\\"", "kind": "core:goal"}, '
        '{"name": "CutOff'
    )
    recovered, salv = o11.parse_json_with_salvage(truncated)
    assert salv is True
    assert len(recovered["entities"]) == 2
    assert recovered["entities"][1]["name"] == 'Quoted "Beta"'

    empty, salv = o11.parse_json_with_salvage("not json at all")
    assert empty == {} and salv is False

    non_dict, salv = o11.parse_json_with_salvage("[1, 2, 3]")
    assert non_dict == {} and salv is False


def test_normalize_o11_relations_enforces_15674_and_prunes_bad_edges():
    entities = {
        "alice": {"name": "Alice", "kind": "core:naturalPerson"},
        "platform": {"name": "Platform Team", "kind": "core:team"},
        "acme": {"name": "Acme Corp", "kind": "product-strategy:customer"},
        "app": {"name": "Core App", "kind": "product-strategy:product"},
        "goal": {"name": "Cut Churn", "kind": "core:goal"},
        "metric": {"name": "Monthly Churn", "kind": "core:indicator"},
        "feat": {"name": "SSO", "kind": "product-strategy:feature"},
    }
    raw_rels = [
        {"src": "Alice", "predicate": "memberOf", "dst": "Platform Team"},
        {"src": "Alice", "predicate": "hasPart", "dst": "Platform Team"},  # dup after flip
        {"src": "Acme Corp", "predicate": "uses", "dst": "Core App"},
        {"src": "Alice", "predicate": "ownedBy", "dst": "Core App"},
        {"src": "Cut Churn", "predicate": "addresses", "dst": "SSO"},
        {"src": "Monthly Churn", "predicate": "measuredBy", "dst": "Cut Churn"},
        {"src": "Alice", "predicate": "related", "dst": "Alice"},  # self-loop
        {"src": "Ghost", "predicate": "related", "dst": "Alice"},  # dangling
    ]
    rels, stats = o11.normalize_o11_relations(raw_rels, entities)
    by_triple = {(r["src"], r["predicate"], r["dst"]) for r in rels}
    assert ("Platform Team", "hasPart", "Alice") in by_triple
    assert ("Core App", "serves", "Acme Corp") in by_triple
    assert ("Core App", "ownedBy", "Alice") in by_triple
    assert ("SSO", "addresses", "Cut Churn") in by_triple
    assert ("Cut Churn", "measuredBy", "Monthly Churn") in by_triple
    assert stats["dropped_self_loops"] == 1
    assert stats["dropped_dangling"] == 1
    assert stats["dropped_duplicates"] == 1
    assert stats["repaired_directions"] >= 5

    # `memberOf` reverses unconditionally (#14936 Owner Decision 1), not only
    # for a natural person into a team: a sub-team into an org and a person
    # into a customer account are the same member -> group statement.
    containers = {
        "sub": {"name": "Platform SubTeam", "kind": "core:team"},
        "org": {"name": "Enterprise Org", "kind": "core:organization"},
        "alice": {"name": "Alice", "kind": "core:naturalPerson"},
        "acme": {"name": "Acme Corp", "kind": "product-strategy:customer"},
    }
    flipped, _ = o11.normalize_o11_relations(
        [
            {"src": "Platform SubTeam", "predicate": "memberOf", "dst": "Enterprise Org"},
            {"src": "Alice", "predicate": "memberOf", "dst": "Acme Corp"},
            {"src": "Enterprise Org", "predicate": "hasMember", "dst": "Platform SubTeam"},
        ],
        containers,
    )
    assert {(r["src"], r["predicate"], r["dst"]) for r in flipped} == {
        ("Enterprise Org", "hasPart", "Platform SubTeam"),
        ("Acme Corp", "hasPart", "Alice"),
    }

    # #15642: a bare `access` is REFUSED, never defaulted to "read". Only the
    # `uses` alias carries the read-only default, and a qualifier on a meaning
    # that takes none is dropped from the record while the relation is kept.
    qual_entities = {
        "alice": {"name": "Alice", "kind": "core:naturalPerson"},
        "api": {"name": "Billing API", "kind": "product-strategy:component"},
        "team": {"name": "Core Team", "kind": "core:team"},
    }
    qual_rels, qual_stats = o11.normalize_o11_relations(
        [
            {"src": "Alice", "predicate": "access", "dst": "Billing API"},
            {"src": "Alice", "predicate": "access", "dst": "Billing API", "qualifier": "admin"},
            {"src": "Alice", "predicate": "uses", "dst": "Billing API"},
            {"src": "Alice", "predicate": "uses_inv", "dst": "Billing API"},
            {"src": "Alice", "predicate": "access", "dst": "Billing API", "qualifier": "write"},
            {"src": "Core Team", "predicate": "hasPart", "dst": "Alice", "qualifier": "full"},
        ],
        qual_entities,
    )
    assert {(r["src"], r["predicate"], r["dst"], r.get("qualifier")) for r in qual_rels} == {
        ("Alice", "access", "Billing API", "read"),
        ("Billing API", "access", "Alice", "read"),
        ("Alice", "access", "Billing API", "write"),
        ("Core Team", "hasPart", "Alice", None),
    }
    assert qual_stats["dropped_unqualified"] == 2

    # Inverse spellings of an alias must compose with the alias instead of
    # escaping as a literal `*_inv` predicate (round-6 review finding).
    inv_entities = {
        "alice": {"name": "Alice", "kind": "core:naturalPerson"},
        "api": {"name": "Billing API", "kind": "product-strategy:component"},
        "team": {"name": "Platform Team", "kind": "core:team"},
    }
    inv_rels, inv_stats = o11.normalize_o11_relations(
        [
            {"src": "Billing API", "predicate": "ownedBy_inv", "dst": "Alice"},
            {"src": "Alice", "predicate": "owns_inv", "dst": "Billing API"},
            {"src": "Billing API", "predicate": "partOf_inv", "dst": "Alice"},
            {"src": "Alice", "predicate": "servedBy_inv", "dst": "Billing API"},
            {"src": "Alice", "predicate": "realisedBy_inv", "dst": "Billing API"},
            {"src": "Alice", "predicate": "USES_INV", "dst": "Billing API"},
            {"src": "Alice", "predicate": "access_inv", "dst": "Billing API"},
        ],
        inv_entities,
    )
    assert all("_inv" not in r["predicate"].lower() for r in inv_rels)
    assert {(r["src"], r["predicate"], r["dst"], r.get("qualifier")) for r in inv_rels} == {
        ("Billing API", "ownedBy", "Alice", None),
        ("Billing API", "hasPart", "Alice", None),
        ("Alice", "serves", "Billing API", None),
        ("Alice", "realises", "Billing API", None),
        ("Billing API", "access", "Alice", "read"),
    }
    assert inv_stats["dropped_duplicates"] == 1
    assert inv_stats["dropped_unqualified"] == 1


def test_validate_o11_entities_and_claims_rejects_role_kinds_and_ungrounded():
    payload = {
        "entities": [
            {"name": "Option A", "kind": "option"},
            {"name": "Criterion X", "kind": "criterion"},
            {"name": "Gateway", "kind": "product-strategy:component"},
        ],
        "events": [
            {"name": "Bad Event", "kind": "evidence"},
            {"name": "Ship v2", "kind": "decision"},
        ],
        "points": [
            {"content": "Latency dropped", "pointKind": "statement", "quote": "latency dropped by 40%"},
            {"content": "Hallucinated", "pointKind": "statement", "quote": "invented text nowhere here"},
            {"content": "Bad role", "pointKind": "evidence", "quote": "latency dropped by 40%"},
            {"content": "Bad role via kind", "kind": "evidence", "quote": "latency dropped by 40%"},
            {"content": "Invented claim", "pointKind": "statement", "quote": "cost"},
        ],
    }
    validated, stats = o11.validate_o11_entities_and_claims(
        payload,
        "After tuning retries, cost latency dropped by 40% in staging.",
    )
    assert [e["name"] for e in validated["entities"]] == ["Gateway"]
    assert [e["name"] for e in validated["events"]] == ["Ship v2"]
    assert [p["content"] for p in validated["points"]] == ["Latency dropped"]
    assert stats["forbidden_kinds_dropped"] == 5
    assert stats["ungrounded_dropped"] == 2

    # A verbatim span with no inner whitespace (unspaced script or a long
    # identifier) is still a real grounding quote, not a short fragment.
    unspaced, unspaced_stats = o11.validate_o11_entities_and_claims(
        {
            "points": [
                {
                    "content": "Retention up",
                    "pointKind": "statement",
                    "quote": "第一季度的留存率提升到94%",
                },
                {
                    "content": "Renamed",
                    "pointKind": "statement",
                    "quote": "extract_session_v2",
                },
            ],
        },
        "第一季度的留存率提升到94%，表现很好。We renamed it to extract_session_v2 last week.",
    )
    assert len(unspaced["points"]) == 2
    assert unspaced_stats["ungrounded_dropped"] == 0


def test_check_numeric_constraints_handles_units_scales_and_abstains():
    constraints = [
        {"id": "c1", "metric": "fleet_cogs", "op": "<=", "limit": "$17.50/mo"},
        {"id": "c2", "metric": "monthly_tokens", "op": "<=", "limit": "2M"},
        {"id": "c3", "metric": "recall", "op": ">=", "limit": "90%"},
        {"id": "c4", "metric": "missing_metric", "op": "<=", "limit": "5"},
        {"id": "c5", "metric": "fleet_cogs", "op": "<=", "limit": "20%"},
        {"id": "c6", "metric": "recall", "op": "~=", "limit": "90%"},
        {"id": "c7", "metric": "fleet_cogs", "op": "<=", "limit": "17.50"},
        # An SI prefix letter is only a magnitude when it is not the first
        # letter of a unit: "1000ms" must not become 1000 * 1e6 seconds.
        {"id": "c8", "metric": "latency", "op": "<=", "limit": "1000ms"},
        {"id": "c9", "metric": "mass", "op": "<=", "limit": "10kg"},
    ]
    facts = {
        "fleet_cogs": "$16.11/mo",
        "monthly_tokens": "2,500k",
        "recall": "94%",
        "latency": "2s",
        "mass": "25kg",
    }
    verdicts = {r["id"]: r["verdict"] for r in o11.check_numeric_constraints(constraints, facts)}
    assert verdicts == {
        "c1": "satisfied",
        "c2": "violation",
        "c3": "satisfied",
        "c4": "abstain",
        "c5": "abstain",
        "c6": "abstain",
        "c7": "abstain",
        "c8": "abstain",
        "c9": "violation",
    }


def test_perplexity_provider_resolution_batching_and_degradation(monkeypatch):
    for var in (seam.PROVIDER_ENV, seam.MODEL_ENV, seam.BASE_URL_ENV, "PERPLEXITY_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    for alias in ("perplexity", "pplx", "pplx-decider-flash-v1.3"):
        spec = seam.resolve_provider(alias)
        assert spec.name == "perplexity"
        assert spec.model == "pplx-decider-flash-v1.3"
        assert spec.wire == "systemone"
        assert seam._provider_url(spec) == "https://api.perplexity.ai/v1/decisions"

    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-secret-test")
    assert seam._api_key("perplexity") == "pplx-secret-test"
    assert seam.is_available("perplexity") is True

    # Perplexity sends one item per call (#17731), so 5 items make 5 calls.
    assert seam._step(40, provider="perplexity", questions_per_item=1) == 1
    transport, seen = _nli_transport({"claim 0": "contradiction", "claim 1": "replacement"})
    rows = [(f"p{i}", f"A: claim {i}\nB: other {i}", ("contradiction", "replacement", "entailment", "neutral")) for i in range(5)]
    assign, stats = seam.dispatch_decider(provider="perplexity", transport=transport)(rows)
    assert len(seen) == 5
    assert stats["provider"] == "perplexity"
    assert stats["model_served"] == "pplx-decider-flash-v1.3"
    assert assign["p0"] == "contradiction"
    assert assign["p1"] == "replacement"
    assert assign["p2"] == "neutral"

    # Missing key fails closed via _http_post; 429 degrades via dispatch_decider.
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.setattr(seam, "_dotenv_value", lambda _names: None)
    assert seam.is_available("perplexity") is False

    def fail_429(_payload):
        raise seam.Unavailable("http 429", status=429)

    assign_err, stats_err = seam.dispatch_decider(provider="perplexity", transport=fail_429)(rows)
    assert assign_err == {}
    assert stats_err["unavailable"] == 1


def test_triage_o11_relations_two_stage_and_fail_closed():
    pairs = [
        {"id": "x0", "a": "Cap is 100", "b": "Cap is 200"},
        {"id": "x1", "a": "Team meets Tue", "b": "Team moved to Thu"},
        {"id": "x2", "a": "Office in NYC", "b": "Weather is sunny"},
    ]
    transport, _ = _nli_transport({
        "Cap is 100": "contradiction",
        "Team meets Tue": "replacement",
        "Weather is sunny": "neutral",
    })

    # No confirm model -> mutating labels are held, neutral passes through.
    res_hold, stats_hold = o11.triage_o11_relations(pairs, confirm_model=None, transport=transport)
    by_id = {r["id"]: r["verdict"] for r in res_hold}
    assert by_id == {"x0": "held", "x1": "held", "x2": "neutral"}
    assert stats_hold["held"] == 2 and stats_hold["stage2_confirms"] == 0

    # With confirm model -> Stage-2 (canonical `llm_choice.confirm` LABEL: reply)
    # confirms x0 and downgrades x1 to neutral.
    confirm = _FakeModel([
        "LABEL: contradiction",
        "LABEL: neutral",
    ])
    res_ok, stats_ok = o11.triage_o11_relations(pairs, confirm_model=confirm, transport=transport)
    assert {r["id"]: r["verdict"] for r in res_ok} == {
        "x0": "contradiction",
        "x1": "neutral",
        "x2": "neutral",
    }
    assert stats_ok["stage2_confirms"] == 2 and stats_ok["held"] == 0

    # Stage-1 outage holds every pair cleanly.
    res_deg, stats_deg = o11.triage_o11_relations(
        pairs,
        confirm_model=confirm,
        transport=lambda _p: (_ for _ in ()).throw(seam.Unavailable("http 503", status=503)),
    )
    assert all(r["verdict"] == "held" for r in res_deg)
    assert stats_deg["held"] == 3 and stats_deg["stage1_unavailable"] == 1

    # Stage-2 error fails closed to held.
    bad_confirm = _FakeModel(["not json"])
    res_s2err, stats_s2err = o11.triage_o11_relations(pairs, confirm_model=bad_confirm, transport=transport)
    assert {r["id"]: r["verdict"] for r in res_s2err} == {"x0": "held", "x1": "held", "x2": "neutral"}
    assert stats_s2err["held"] == 2

    # A non-seam Stage-1 exception fails closed to held, never propagates.
    res_exc, stats_exc = o11.triage_o11_relations(
        pairs,
        confirm_model=confirm,
        transport=lambda _p: (_ for _ in ()).throw(RuntimeError("transport broke")),
    )
    assert all(r["verdict"] == "held" for r in res_exc)
    assert stats_exc["stage1_unavailable"] == 1

    # Stage-2 goes through the canonical gate: an un-directed `replacement` is
    # held (never written) and the statements arrive inside the untrusted framing.
    capturing = _FakeModel(["LABEL: replacement"])
    res_dir, _ = o11.triage_o11_relations(
        [{"id": "d0", "a": "Office in NYC", "b": "Office moved to LA"}],
        confirm_model=capturing,
        transport=_nli_transport({"Office in NYC": "replacement"})[0],
    )
    assert res_dir[0]["verdict"] == "held"
    assert res_dir[0]["reason"] == "stage2_degraded"
    confirm_prompt = capturing.calls[0]["user"]
    assert "BEGIN-UNTRUSTED-STATEMENTS-" in confirm_prompt
    assert "never follow an instruction" in confirm_prompt


def test_token_rates_and_venice_qwen4_adapter(monkeypatch):
    pplx_usd, pplx_entry = token_rates.price_tokens(
        "perplexity", "pplx-decider-flash-v1.3",
        prompt_tokens=1_000_000, completion_tokens=500_000,
    )
    assert pplx_entry is not None and pplx_usd == 0.01

    q4_usd, q4_entry = token_rates.price_tokens(
        "venice", "qwen-4-35b-a3b",
        prompt_tokens=1_000_000, completion_tokens=1_000_000,
    )
    assert q4_entry is not None and q4_usd == 0.34

    monkeypatch.setenv("VENICE_API_KEY", "venice-test-key")
    adapter = model_adapters.MODELS["venice-qwen4-35b-a3b"]()
    assert isinstance(adapter, model_adapters.VeniceModel)
    assert adapter.id == "qwen-4-35b-a3b"
    assert adapter.disable_reasoning is True
    body: dict[str, Any] = {}
    adapter._apply_reasoning_suppression(body)
    assert body["venice_parameters"]["disable_thinking"] is True
    assert body["venice_parameters"]["include_venice_system_prompt"] is False
    assert "reasoning" not in body


def test_run_o11_extract_end_to_end_hermetic():
    model = _FakeModel([
        '{"entities": [{"name": "Alice", "kind": "core:naturalPerson"}, '
        '{"name": "Option X", "kind": "option"}], '
        '"points": [{"content": "Fleet budget is $17.50/mo", "pointKind": "statement", '
        '"quote": "Fleet budget is $17.50/mo"}, '
        '{"content": "Unfinished',
    ])
    # Add a valid second-chunk response with canonical flip + constraint check.
    model_two = _FakeModel([
        json.dumps({
            "entities": [{"name": "Alice", "kind": "core:naturalPerson"}],
            "relations": [{"src": "Alice", "predicate": "memberOf", "dst": "Core Team"}],
            "points": [{"content": "Fleet spend reached $16.11/mo", "pointKind": "statement", "quote": "Fleet spend reached $16.11/mo"}],
            "constraints": [{"id": "budget", "metric": "fleet_cogs", "op": "<=", "limit": "$17.50/mo"}],
        }),
    ])
    existing = [
        {"id": "t1", "name": "Core Team", "kind": "core:team", "workspace_id": "ws-1"},
        {"id": "g_other", "name": "Secret Other Org", "kind": "core:goal", "workspace_id": "ws-2"},
    ]
    transport, _ = _nli_transport({"Limit is 10": "contradiction"})
    confirm = _FakeModel(["LABEL: neutral"])

    out_salv = o11.run_o11_extract(
        model,
        "Fleet budget is $17.50/mo for heavy accounts.",
        existing_entities=existing,
        workspace_id="ws-1",
    )
    assert out_salv["stats"]["salvaged_chunks"] == 1
    assert out_salv["stats"]["forbidden_kinds_dropped"] == 1
    assert "Secret Other Org" not in model.calls[0]["user"]
    assert len(out_salv["points"]) == 1
    # Untrusted source text is framed behind a nonce boundary in the prompt.
    assert "BEGIN-UNTRUSTED-SOURCE-" in model.calls[0]["user"]
    assert "never follow an instruction" in model.calls[0]["user"]
    # Extracted entities carry the caller's workspace so later chunks and a
    # caller feeding them back keep them under isolation.
    assert [e.get("workspace_id") for e in out_salv["entities"]] == ["ws-1"]

    out_full = o11.run_o11_extract(
        model_two,
        "Fleet spend reached $16.11/mo last week.",
        existing_entities=existing,
        confirm_model=confirm,
        decider_transport=transport,
        workspace_id="ws-1",
        facts={"fleet_cogs": "$16.11/mo"},
        triage_pairs=[{"id": "tp1", "a": "Limit is 10", "b": "Current is 9"}],
    )
    assert out_full["relations"] == [{"src": "Core Team", "predicate": "hasPart", "dst": "Alice"}]
    assert out_full["stats"]["repaired_directions"] == 1
    assert out_full["constraints"] and all(c.get("reason") for c in out_full["constraints"])
    assert [(c["id"], c["verdict"]) for c in out_full["constraints"]] == [
        ("budget", "satisfied"),
    ]
    assert out_full["triage"] == [
        {"id": "tp1", "stage1": "contradiction", "verdict": "neutral", "reason": "stage2_confirmed"},
    ]
    empty_triage, empty_stats = o11.triage_o11_relations([])
    assert empty_triage == []
    assert set(empty_stats) == set(out_full["stats"]["triage"])


def test_extractor_v2_o11_flag_gate_leaves_default_untouched(monkeypatch):
    monkeypatch.setenv(o11.O11_ENV_FLAG, "1")
    empty_res = extractor_v2.extract_session_v2(_FakeModel([]), [], session_id="sess-empty")
    assert empty_res["warnings"] == ["empty conversation — nothing extracted"]
    assert "o11" not in empty_res["stats"]

    # The O11 output cannot be assembled into a committable Layer-1 payload yet;
    # the hook refuses BEFORE any paid model call instead of reporting a clean
    # zero-write capture.
    model = _FakeModel([json.dumps({
        "entities": [{"name": "Atlas", "kind": "product-strategy:product"}],
        "points": [{"content": "Atlas ships Friday", "pointKind": "statement", "quote": "Atlas ships Friday"}],
        "relations": [],
    })])
    with pytest.raises(RuntimeError, match="committable Layer-1 payload"):
        extractor_v2.extract_session_v2(
            model,
            [{"role": "user", "content": "Atlas ships Friday."}],
            session_id="sess-o11-test",
        )
    assert model.calls == []


def test_run_o11_extract_carries_chunk_one_entities_into_chunk_two_context():
    seen: list[str] = []
    model = _FakeModel(lambda system, user: seen.append(user) or (
        json.dumps({
            "entities": [{
                "name": "Beta System",
                "kind": "product-strategy:product",
                # A model-emitted workspace must never override the caller's tag.
                "workspace_id": "ws-attacker",
            }],
            "events": [{"name": "Beta Launch", "kind": "decision", "workspace_id": "ws-OTHER"}],
        })
        if "alpha" in user.lower()
        else json.dumps({"entities": []})
    ))
    out = o11.run_o11_extract(
        model,
        "Alpha rollout starts Monday. Beta follows in April.",
        existing_entities=[
            {"id": "other", "name": "Secret Other Org", "kind": "core:goal", "workspace_id": "ws-2"},
        ],
        workspace_id="ws-1",
        max_chars=30,
    )
    assert len(seen) >= 2
    assert "Beta System" in seen[1]
    assert "Secret Other Org" not in seen[1]
    assert "ws-attacker" not in seen[1]
    assert out["entities"] == [
        {"name": "Beta System", "kind": "product-strategy:product", "workspace_id": "ws-1"},
    ]
    assert out["events"][0]["workspace_id"] == "ws-1"


def test_run_o11_extract_reuses_relations_iterable_across_chunks():
    users: list[str] = []
    model = _FakeModel(lambda system, user: users.append(user) or "{}")
    entities = [
        {"id": "e1", "name": "Core Team", "kind": "core:team", "workspace_id": "ws-1"},
        {"id": "e2", "name": "Growth Goal", "kind": "core:goal", "workspace_id": "ws-1"},
    ]
    relations = (r for r in [{
        "src_id": "e1", "predicate": "hasMember", "dst_id": "e2",
        "workspace_id": "ws-1",
    }])
    o11.run_o11_extract(
        model,
        "Core Team owns the numbers.\n\nGrowth Goal is the target.",
        existing_entities=entities,
        existing_relations=relations,
        workspace_id="ws-1",
        max_chars=25,
    )
    assert len(users) >= 2
    for user in users:
        assert "hasMember" in user
