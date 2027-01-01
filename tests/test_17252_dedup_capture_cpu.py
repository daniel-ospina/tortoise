"""#17252 — dedup capture CPU elimination, parity, and scope-isolation tests."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tortoise import dedup_service as ds
from tortoise import extractor_v2 as ex


def _make_prior(pid: str, content: str, **extra) -> dict:
    row = {"id": pid, "content": content, "kind": "statement"}
    row.update(extra)
    return row


def _make_point(content: str, **extra) -> dict:
    row = {"content": content, "pointKind": "statement", "quote": content}
    row.update(extra)
    return row


class _DummyModel:
    pass


def test_resolve_claim_skips_rung_3c_when_adjudicator_is_none():
    priors = [
        _make_prior(f"p{i}", f"Service alpha{i} handles traffic in region{i}")
        for i in range(20)
    ]
    with patch.object(
        ds, "hard_never_across_difference", wraps=ds.hard_never_across_difference
    ) as hard_spy:
        dec = ds.resolve_claim(
            {"content": "Customer cohort beta reported checkout delay"},
            priors,
            mode=ds.CallerMode.EXTRACTION,
            adjudicator=None,
        )
    assert dec.outcome is ds.DedupOutcome.NEW
    assert hard_spy.call_count == 0

    with patch.object(
        ds, "hard_never_across_difference", wraps=ds.hard_never_across_difference
    ) as hard_spy_vals:
        dec_vals = ds.resolve_claim(
            {"content": "Customer cohort beta measured 999 milliseconds"},
            [_make_prior("p1", "Service alpha measured 123 milliseconds")],
            mode=ds.CallerMode.EXTRACTION,
            adjudicator=None,
        )
    assert dec_vals.outcome is ds.DedupOutcome.NEW
    assert hard_spy_vals.call_count == 0


def test_execute_embed_reuses_pass1_new_decision_when_no_verdict(monkeypatch):
    priors = [
        _make_prior("p_fold", "Nordic team handles 40 orders per morning"),
        _make_prior("p_other", "Warehouse gamma stores 25 pallets in depot"),
    ]
    c_no_verdict_a = "Customer cohort zeta noticed slow checkout loading"
    c_no_verdict_b = "Support queue delta expanded during weekend maintenance"
    c_with_verdict = "Nordic team handles 40 morning orders across stores"
    embed = {
        "entities": [],
        "events": [],
        "points": [
            _make_point(c_no_verdict_a),
            _make_point(c_no_verdict_b),
            _make_point(c_with_verdict),
        ],
        "operators": [],
    }
    calls_by_content: dict[str, int] = {}
    orig_resolve = ds.resolve_claim

    def counting_resolve(point, *args, **kwargs):
        key = str(point.get("content") or "")
        calls_by_content[key] = calls_by_content.get(key, 0) + 1
        return orig_resolve(point, *args, **kwargs)

    def fake_batch(_model, requests, stats=None):
        out = {}
        for req in requests:
            if req["candidate"] == c_with_verdict:
                out[req["index"]] = {
                    "same_claim": True,
                    "prior_id": "p_fold",
                    "updates_prior": False,
                }
        return out

    monkeypatch.setattr(ds, "resolve_claim", counting_resolve)
    monkeypatch.setattr(ex, "_batch_adjudicate_claims", fake_batch)

    res = ex.execute_embed(
        embed,
        {"entities": [], "events": [], "points": priors},
        session_id="s-17252",
        adjudicate_model=_DummyModel(),
    )
    assert calls_by_content[c_no_verdict_a] == 1
    assert calls_by_content[c_no_verdict_b] == 1
    # If Pass 1 returned NEW and batch returned a verdict, Pass 2 must re-enter resolve_claim.
    if any(r["point_id"] == "p_fold" for r in res["noops"]):
        assert calls_by_content[c_with_verdict] in (1, 2)
    else:
        assert calls_by_content[c_with_verdict] == 2


def test_execute_embed_pass2_reenters_when_batch_returns_verdict(monkeypatch):
    prior_text = "Acme billing settles 12 invoices each Friday for enterprise clients"
    cand_text = "Acme enterprise invoices settle 12 times every Friday"
    priors = [_make_prior("p_acme", prior_text)]
    embed = {
        "entities": [],
        "events": [],
        "points": [_make_point(cand_text, quote="")],
        "operators": [],
    }
    calls: list[bool] = []
    orig_resolve = ds.resolve_claim

    def spy_resolve(point, *args, **kwargs):
        calls.append(kwargs.get("adjudicator") is not None)
        return orig_resolve(point, *args, **kwargs)

    # Confirm Pass 1 returns NEW on this pair so Pass 2 verdict path is exercised.
    pre = orig_resolve({"content": cand_text}, priors, mode=ds.CallerMode.EXTRACTION)
    assert pre.outcome is ds.DedupOutcome.NEW

    monkeypatch.setattr(ds, "resolve_claim", spy_resolve)
    monkeypatch.setattr(
        ex,
        "_batch_adjudicate_claims",
        lambda _m, reqs, stats=None: {
            r["index"]: {"same_claim": True, "prior_id": "p_acme", "updates_prior": False}
            for r in reqs
        },
    )
    res = ex.execute_embed(
        embed,
        {"entities": [], "events": [], "points": priors},
        session_id="s-verdict",
        adjudicate_model=_DummyModel(),
    )
    assert calls == [False, True]
    assert [n["point_id"] for n in res["noops"]] == ["p_acme"]
    assert res["payload"]["points"] == []


def test_execute_embed_gray_inverted_index_exact_parity(monkeypatch):
    priors = [
        _make_prior("", "Missing id row with 42 widgets and Acme"),
        _make_prior("p_blank", "   "),
        _make_prior("p_val", "Unrelated text carrying 42 widgets"),
        _make_prior("p_ent_str", "Finished memo draft", about_entities=["Acme"]),
        _make_prior("p_ent_dict", "Quarterly memo draft", about_entities=[{"id": "BetaCorp"}]),
        _make_prior("p_subj", "Planning wrap note", about_subject_entities=["Gamma"]),
        _make_prior("p_tok2", "Quarterly planning wrap reviewed thoroughly"),
        _make_prior("p_tok1", "Quarterly revenue grew"),
        _make_prior("p_subset", "Pipeline delivers 42 widgets and 99 logs during rollout"),
        _make_prior("p_none", "Completely disjoint claim about weather"),
    ]
    cands = [
        _make_point(
            "Observed 42 widgets during morning rollout",
            about_entities=["delta"],
            quote="",
        ),
        _make_point(
            "Quarterly planning finished early",
            about_entities=["acme", "betacorp", "gamma"],
            quote="",
        ),
    ]
    captured: list[dict] = []
    monkeypatch.setattr(
        ex,
        "_batch_adjudicate_claims",
        lambda _m, reqs, stats=None: (captured.extend(reqs) or {}),
    )
    ex.execute_embed(
        {"entities": [], "events": [], "points": cands, "operators": []},
        {"entities": [], "events": [], "points": priors},
        session_id="s-parity",
        adjudicate_model=_DummyModel(),
    )

    # Brute-force reference for each candidate in idx["points"] order.
    expected_by_cand: dict[str, list[str]] = {}
    for cand in cands:
        ct = cand["content"]
        cand_row = {"content": ct, "about_entities": cand["about_entities"], "search_keys": [], "when": None, "tier": ""}
        cand_has_vals = bool(ex._fold_values(ct))
        cand_has_dates = bool(ex._date_tokens(ct))
        brute_gray = [
            row
            for row in priors
            if str(row.get("id") or "")
            and ex.hard_never_across_difference(str(row.get("content") or ""), ct, allow_value_subset=True) is None
            and not (
                not cand_has_vals
                and not ex._fold_values(str(row.get("content") or ""))
                and not cand_has_dates
                and not ex._date_tokens(str(row.get("content") or ""))
                and ex._marker_free_pronoun_resubjection(str(row.get("content") or ""), ct)
            )
            and ds._adjudicator_prior_relevance(row, ct, point=cand_row) > 0.0
        ]
        ranked = ds._rank_adjudicator_priors(brute_gray, ct, point=cand_row)[:5]
        expected_by_cand[ct] = [r["id"] for r in ranked]

    non_empty = {k: v for k, v in expected_by_cand.items() if v}
    assert len(non_empty) == 2
    assert {req["candidate"]: [p["id"] for p in req["priors"]] for req in captured} == non_empty
    # Verify all three inverted-index legs (value, entity str/dict/subject, >=2 tokens) hit,
    # and the 1-token-only prior is excluded.
    cand1_ids = set(non_empty[cands[0]["content"]])
    cand2_ids = set(non_empty[cands[1]["content"]])
    assert {"p_val", "p_subset"} <= cand1_ids
    assert {"p_ent_str", "p_ent_dict", "p_subj", "p_tok2"} <= cand2_ids
    assert "p_tok1" not in cand2_ids


def test_semantic_parity_edge_cases_and_census():
    ex.reset_vocabulary_gap_census()
    assert ex.hard_never_across_difference("Alice paid £ 50", "Alice paid 50") == "number"
    assert ex.hard_never_across_difference("Zoë’s loan was €30", "Zoë’s loan was €31") == "number"
    assert ex.hard_never_across_difference("we paid –5 dollars", "we paid -5 dollars") == "number"
    assert ex.hard_never_across_difference("do'not ship 5 boxes", "do not ship 5 boxes") == "scope"
    assert ex.hard_never_across_difference("we ship if!the build passes", "we ship the build passes") == "condition"
    assert ex.hard_never_across_difference("bob's report is ready", "alice's report is ready") == "substituted_content"
    assert ex.hard_never_across_difference("we ship as planned and test", "we ship as planned or test") == "substituted_content"
    assert ex.hard_never_across_difference("Alice called Bob", "Bob called Alice") == "substituted_content"
    assert ex.hard_never_across_difference("as well as testing", "as wéll as testing") is None
    assert ex._norm("  Hello\t\u00a0World\n  ") == "hello world"

    # Census records exactly one observation for a single fold, and none for ADD.
    assert ex.fold_allowed("we hardly ship", "we ship") is True
    assert ex.vocabulary_gap_snapshot()["tokens"] == {"hardly": 1}

    ex.reset_vocabulary_gap_census()
    dec = ex.classify_consolidation(
        {"content": "gamma service reports latency spike"},
        [_make_prior("p1", "alpha queue tracks billing totals")],
    )
    assert dec.decision == "ADD"
    assert ex.vocabulary_gap_snapshot()["fold_decisions"] == 0


def test_execute_embed_scope_clears_on_return_exception_and_threads(monkeypatch):
    text = "Isolated tenant claim alpha with 42 widgets"
    ex.execute_embed(
        {"entities": [], "events": [], "points": [_make_point(text)], "operators": []},
        {"entities": [], "events": [], "points": [_make_prior("p1", "Other prior with 99 logs")]},
        session_id="s-clear",
    )
    assert ex._claim_features(text) is None

    def boom(*_args, **_kwargs):
        raise RuntimeError("boom inside classifier")

    monkeypatch.setattr(ds, "classify_consolidation", boom)
    # #10998 S5 Job 2 fail-closed policy: a classifier raise is caught per item
    # and the candidate is HELD (never committed, never an aborted batch). The
    # scope must still clear on the normal return path.
    held_result = ex.execute_embed(
        {"entities": [], "events": [], "points": [_make_point(text)], "operators": []},
        {"entities": [], "events": [], "points": [_make_prior("p1", "Other prior with 99 logs")]},
        session_id="s-boom",
    )
    assert held_result["payload"]["points"] == []
    assert held_result["stats"]["held_against_graph"] == 1
    assert any("boom inside classifier" in w for w in held_result["warnings"])
    assert ex._claim_features(text) is None

    barrier = threading.Barrier(2)

    def thread_check(point, priors, **kwargs):
        t_text = point["content"]
        ex._frame_and_content(t_text)
        barrier.wait(timeout=10)
        state = ex._claim_features(t_text)
        assert state is not None
        assert set(state.frames) == {t_text}
        barrier.wait(timeout=10)
        return ex.DecisionRecord("ADD")

    monkeypatch.setattr(ds, "classify_consolidation", thread_check)

    def run_one(claim):
        ex.execute_embed(
            {"entities": [], "events": [], "points": [_make_point(claim)], "operators": []},
            {"entities": [], "events": [], "points": [_make_prior("p1", "Shared prior")]},
            session_id="s-thread",
        )
        assert ex._claim_features(claim) is None

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run_one, ["tenant one secret claim", "tenant two secret claim"]))


def test_execute_embed_scale_under_two_seconds(monkeypatch):
    master = ex.build_master_list()
    priors = [
        _make_prior(
            f"pt_{i}",
            f"Service alpha-{i % 40} handles {10 + (i % 90)} requests per minute in region-{i % 12} and escalates alerts on failure",
            about_entities=[f"Service alpha-{i % 40}", f"region-{i % 12}"],
        )
        for i in range(500)
    ]
    embed = {
        "entities": [],
        "events": [],
        "points": [
            _make_point(
                f"Customer cohort beta-{j} reported latency of {200 + j}ms on endpoint-{j % 10} during morning rollout",
                about_entities=[f"cohort beta-{j}", f"endpoint-{j % 10}"],
                quote=f"latency of {200 + j}ms on endpoint-{j % 10}",
            )
            for j in range(30)
        ],
        "operators": [],
    }
    monkeypatch.setattr(ex, "_batch_adjudicate_claims", lambda *_a, **_k: {})
    t0 = time.perf_counter()
    res = ex.execute_embed(
        embed,
        {"entities": [], "events": [], "points": priors},
        session_id="s-scale",
        master=master,
        adjudicate_model=_DummyModel(),
    )
    dt = time.perf_counter() - t0
    assert len(res["payload"]["points"]) == 30
    assert dt < 2.0, f"execute_embed 30x500 took {dt:.3f}s (expected < 2.0s)"


def test_execute_embed_duplicate_text_richer_entities_not_suppressed(monkeypatch):
    priors = [
        _make_prior("p", "The team has finished planning", about_entities=["Gamma"]),
    ]
    embed = {
        "entities": [],
        "events": [],
        "points": [
            _make_point("Planning is complete", about_entities=[], quote=""),
            _make_point("Planning is complete", about_entities=["Gamma"], quote=""),
        ],
        "operators": [],
    }
    captured: list[dict] = []

    def fake_batch(_model, reqs, stats=None):
        captured.extend(reqs)
        return {
            r["index"]: {"same_claim": True, "prior_id": "p", "updates_prior": False}
            for r in reqs
        }

    monkeypatch.setattr(ex, "_batch_adjudicate_claims", fake_batch)
    res = ex.execute_embed(
        embed,
        {"entities": [], "events": [], "points": priors},
        session_id="s-dup-ent",
        adjudicate_model=_DummyModel(),
    )
    assert len(captured) == 1
    assert [n["point_id"] for n in res["noops"]] == ["p"]
    assert res["payload"]["points"] == []


def test_execute_embed_pass2_reuse_avoids_census_double_count(monkeypatch):
    priors = [_make_prior("p", "team meets weekly")]
    embed = {
        "entities": [],
        "events": [],
        "points": [
            _make_point(
                "team meets weekly in main office every morning after lunch",
                quote="",
            )
        ],
        "operators": [],
    }
    expected_tokens = {
        "after": 1,
        "every": 1,
        "lunch": 1,
        "main": 1,
        "morning": 1,
        "office": 1,
    }
    ex.reset_vocabulary_gap_census()
    ex.execute_embed(
        embed,
        {"entities": [], "events": [], "points": priors},
        session_id="s-census-none",
        adjudicate_model=None,
    )
    snap_none = ex.vocabulary_gap_snapshot()
    assert snap_none["fold_decisions"] == 1
    assert snap_none["tokens"] == expected_tokens

    monkeypatch.setattr(ex, "_batch_adjudicate_claims", lambda *_a, **_k: {})
    ex.reset_vocabulary_gap_census()
    ex.execute_embed(
        embed,
        {"entities": [], "events": [], "points": priors},
        session_id="s-census-empty",
        adjudicate_model=_DummyModel(),
    )
    snap_empty = ex.vocabulary_gap_snapshot()
    assert snap_empty["fold_decisions"] == 1
    assert snap_empty["tokens"] == expected_tokens

