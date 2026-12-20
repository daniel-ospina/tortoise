"""#14691 Wave 3 — T1/T2 deduplication, Rung 0 default, merge write seam, and
Rung 3c batched closed-choice claim adjudicator.

Covers:
  * Rung 0 document fingerprint default-ON on public
    ``TortoiseSDK.ingest_knowledge(conversation=...)`` (distinct session_ids,
    identical turns -> 1 LLM extraction call, +0 Points/Objects/Subjects, both
    Sources attached & durable across rebuild, ``write_links`` emitted for
    pass 2 ``sessionCaptured``, explicit ``TORTOISE_DOCUMENT_FINGERPRINT=0``
    opt-out, same-session replay unchanged).
  * ``MERGE_ATTACHMENTS`` write seam in ``_extract_session_v2``: ``aboutObject``
    union written AND recorded in ``write_links``, journal-attached Source
    surviving ``rebuild_all``, survivor appended to ``points`` with
    ``dedup="content_hash_hit"``, and no double-counting of ``sources_attached``
    when two folds target the same survivor in one capture.
  * T2 goal pairs from Eval B (``doc-03`` vs ``doc-05``, ``doc-03`` vs
    ``doc-06 pt 1``, ``doc-03`` vs ``doc-06 pt 2``) pass
    ``hard_never_across_difference(..., allow_value_subset=True)``, rank
    ``doc-03`` first in ``_rank_adjudicator_priors``, and fold onto
    ``doc-03``'s id via ``resolve_claim(..., adjudicator=...)`` without
    rewriting canonical text.
  * Adversarial guard preservation: all 77 ``NEVER_ACROSS`` pairs, reverse
    subset direction, empty candidate values, clock/currency/percent drop,
    value change, directional ``to``/``from``, minimal ``so``/``and``, and
    hostile adjudicator verdicts (refused/hallucinated id, non-boolean).
  * Batched adjudicator in ``execute_embed``: single batch call, fail-safe on
    malformed JSON or exceptions, zero calls when no relevant gray prior exists,
    stats rolled into ``llm_stats``, and ``_is_real_adjudicator_model`` false
    for scripted fakes.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any

import pytest

from tortoise import dedup_service as svc
from tortoise import extractor_v2 as v2
from tortoise.dedup_service import CallerMode, DedupOutcome, resolve_claim
from tortoise.sdk import TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent


def _never_across_rows() -> list[tuple[str, str, str]]:
    spec = importlib.util.spec_from_file_location(
        "_never_across_5080_wave3",
        REPO_ROOT / "tests" / "test_never_across_fold_5080.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [(a, b, d) for a, b, d in module.NEVER_ACROSS]


def _make_sdk(tmp_path: Path, name: str = "wave3") -> tuple[TortoiseSDK, Path]:
    events_dir = tmp_path / f"events-{name}"
    events_dir.mkdir(parents=True, exist_ok=True)
    log_path = events_dir / "events.jsonl"
    sdk = TortoiseSDK(
        str(tmp_path / f"{name}.db"),
        event_log_path=str(log_path),
        namespace=f"test_suite_{os.urandom(4).hex()}",
    )
    return sdk, events_dir


def _extract_payload(
    *,
    entities: list[dict] | None = None,
    events: list[dict] | None = None,
    points: list[dict] | None = None,
    noops: list[dict] | None = None,
    merges: list[dict] | None = None,
) -> dict:
    return {
        "payload": {
            "entities": list(entities or ()),
            "events": list(events or ()),
            "points": list(points or ()),
            "operators": [],
            "supersessions": [],
        },
        "noops": list(noops or ()),
        "merges": list(merges or ()),
        "errors": [],
        "warnings": [],
        "minted_kinds": [],
        "chain_notes": [],
        "link_before_create": [],
        "supersessions": [],
        "story_arc": "",
        "search": {},
        "stats": {},
    }


def test_ingest_knowledge_rung0_default_on_and_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)

    calls: list[str] = []

    def _counting_extract(model, conv, session_id=None, **kw):
        calls.append(str(session_id or ""))
        return _extract_payload(
            entities=[{"name": "ColdPath Logistics", "kind": "core:organization"}],
            points=[{
                "id": "pt_wave3_fp_1",
                "content": "ColdPath Logistics offers a 9pm delivery cutoff.",
                "pointKind": "statement",
                "about_entities": ["ColdPath Logistics"],
                "search_keys": [],
                "quote": "ColdPath Logistics offers a 9pm delivery cutoff.",
            }],
        )

    monkeypatch.setattr(v2, "extract_session_v2", _counting_extract)
    conv = [
        {"role": "user", "content": "What cutoff does ColdPath offer?"},
        {"role": "assistant", "content": "ColdPath Logistics offers a 9pm delivery cutoff."},
    ]

    sdk, events_dir = _make_sdk(tmp_path, "rung0")
    try:
        r1 = sdk.ingest_knowledge(conversation=conv, session_id="doc-01")
        assert r1["ok"] is True, r1
        assert len(calls) == 1
        g = sdk._get_proj().g

        def _counts() -> dict[str, int]:
            return {
                label: int(g.ro_query(f"MATCH (n:{label}) RETURN count(n)").result_set[0][0])
                for label in ("Object", "Subject")
            } | {
                "pt_claims": int(
                    g.ro_query(
                        "MATCH (n:Point) WHERE n.id STARTS WITH 'pt_' RETURN count(n)"
                    ).result_set[0][0]
                )
            }

        c1 = _counts()
        assert c1["pt_claims"] == 1

        # Distinct session_id with identical turns hits Rung 0: 0 extra LLM calls.
        r2 = sdk.ingest_knowledge(conversation=conv, session_id="doc-01-replay")
        assert r2["ok"] is True, r2
        assert r2.get("extraction_mode") == "llm:fingerprint", r2
        assert len(calls) == 1, f"expected Rung 0 hit, saw {calls}"
        c2 = _counts()
        assert c2 == c1, (c1, c2)
        assert any(
            row.get("rel") == "references" and "doc-01-replay" in str(row.get("dst_id", ""))
            for row in (r2.get("write_links") or [])
        ) or any(
            row.get("rel") == "references" for row in (r2.get("write_links") or [])
        ), f"expected pass-2 sessionCaptured write_links, got {r2.get('write_links')}"

        # Both Sources attached and survive journal rebuild.
        expected_sources = {"session:doc-01", "session:doc-01-replay"}
        live_sources = {
            str(r[0])
            for r in g.ro_query(
                "MATCH (:Point {id:'pt_wave3_fp_1'})-[:extractedFrom]->(s:Source) RETURN s.url"
            ).result_set
        }
        assert expected_sources <= live_sources, live_sources
        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        rebuilt_sources = {
            str(r[0])
            for r in g.ro_query(
                "MATCH (:Point {id:'pt_wave3_fp_1'})-[:extractedFrom]->(s:Source) RETURN s.url"
            ).result_set
        }
        assert expected_sources <= rebuilt_sources, rebuilt_sources

        # Same-session replay keeps existing behavior and still makes no LLM call.
        r_same = sdk.ingest_knowledge(conversation=conv, session_id="doc-01")
        assert r_same["ok"] is True, r_same
        assert len(calls) == 1

        # Explicit TORTOISE_DOCUMENT_FINGERPRINT=0 opts out and re-extracts.
        monkeypatch.setenv("TORTOISE_DOCUMENT_FINGERPRINT", "0")
        r3 = sdk.ingest_knowledge(conversation=conv, session_id="doc-01-optout")
        assert r3["ok"] is True, r3
        assert len(calls) == 2, f"expected opt-out to re-extract, saw {calls}"
    finally:
        sdk.close()


def test_merge_attachments_write_seam_and_noop_source_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_DOCUMENT_FINGERPRINT", "0")

    sdk, events_dir = _make_sdk(tmp_path, "merge-seam")
    try:
        # Seed prior claim + two Objects (only "alpha" linked initially).
        prior = sdk._create_point(
            "statement",
            "Alpha service requires nightly backup.",
            session_id="seed-s1",
        )
        prior_id = prior["id"]
        alpha = sdk.create_entity(type="object", name="Alpha Service", objectKind="core:agreement")
        beta = sdk.create_entity(type="object", name="Beta Vault", objectKind="core:agreement")
        alpha_id = alpha["node"]["id"]
        beta_id = beta["node"]["id"]

        # Return two NOOP folds targeting the SAME prior + one MERGE attaching Beta Vault.
        monkeypatch.setattr(
            v2,
            "extract_session_v2",
            lambda model, conv, session_id=None, **kw: _extract_payload(
                noops=[
                    {"point_id": prior_id, "reason": "identical", "overlap": 1.0},
                    {"point_id": prior_id, "reason": "paraphrase", "overlap": 0.9},
                ],
                merges=[{
                    "point_id": prior_id,
                    "session_ref": session_id,
                    "overlap": 0.96,
                    "reason": "near_dup_merge",
                    "about_entities": [alpha["node"]["name"], beta["node"]["name"]],
                }],
            ),
        )
        res = sdk.ingest_knowledge(
            conversation=[{"role": "user", "content": "Alpha service nightly backup in Beta Vault"}],
            session_id="merge-s2",
        )
        assert res["ok"] is True, res
        # Two NOOPs + one MERGE onto the SAME survivor must attach session:merge-s2 ONCE.
        assert res["sources_attached"] == 1, res
        assert any("1 folded claim(s) gained a NEW source" in w for w in res["warnings"]), res

        # Unioned aboutObject links recorded in write_links.
        wlinks = {(r["src_id"], r["dst_id"], r["rel"]) for r in (res.get("write_links") or [])}
        assert (prior_id, alpha_id, "aboutObject") in wlinks, wlinks
        assert (prior_id, beta_id, "aboutObject") in wlinks, wlinks

        # Survivor appears in res["points"] with content_hash_hit.
        assert any(
            pt.get("id") == prior_id and pt.get("dedup") == "content_hash_hit"
            for pt in (res.get("points") or [])
        ), res.get("points")

        # Source link AND aboutObject union survive journal rebuild.
        g = sdk._get_proj().g
        expected_sources = {"session:seed-s1", "session:merge-s2"}
        live_sources = {
            str(r[0])
            for r in g.ro_query(
                "MATCH (:Point {id:$pid})-[:extractedFrom]->(s:Source) RETURN s.url",
                params={"pid": prior_id},
            ).result_set
        }
        assert expected_sources <= live_sources, live_sources
        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        rebuilt_sources = {
            str(r[0])
            for r in g.ro_query(
                "MATCH (:Point {id:$pid})-[:extractedFrom]->(s:Source) RETURN s.url",
                params={"pid": prior_id},
            ).result_set
        }
        assert expected_sources <= rebuilt_sources, rebuilt_sources
        rebuilt_objs = {
            str(r[0])
            for r in g.ro_query(
                "MATCH (:Point {id:$pid})-[:aboutObject]->(o:Object) RETURN o.id",
                params={"pid": prior_id},
            ).result_set
        }
        assert {alpha_id, beta_id} <= rebuilt_objs, rebuilt_objs
    finally:
        sdk.close()


def test_t2_eval_b_goal_pairs_pass_subset_guard_rank_and_fold() -> None:
    doc03 = (
        "The goal is to reach 40 restaurant accounts by December, against a "
        "current base of 18 restaurant accounts, so 22 more accounts must be added."
    )
    doc05 = "The goal of 40 restaurant accounts by December stands."
    doc06_pt1 = (
        "The restaurant-account goal is unchanged from the start of the year: "
        "forty restaurant accounts by the end of December."
    )
    doc06_pt2 = (
        "As of this check, eighteen restaurant accounts are held and twenty-two "
        "are outstanding against the goal of forty by the end of December."
    )
    priors = [
        {"id": "pt_noise", "content": "Priya Nair owns account onboarding.", "about_entities": ["Priya Nair"]},
        {"id": "pt_doc03", "content": doc03, "about_entities": ["40 restaurant accounts by December"]},
    ]
    for cand in (doc05, doc06_pt1, doc06_pt2):
        assert v2.hard_never_across_difference(doc03, cand, allow_value_subset=True) is None, cand
        ranked = svc._rank_adjudicator_priors(
            priors, cand, point={"about_entities": ["40 restaurant accounts by December"]}
        )
        assert ranked[0]["id"] == "pt_doc03", (cand, ranked)
        dec = resolve_claim(
            {"content": cand, "about_entities": ["40 restaurant accounts by December"]},
            priors,
            mode=CallerMode.EXTRACTION,
            prior_sources={"pt_doc03": ("session:doc-03",)},
            source="session:doc-06",
            adjudicator=lambda _c, _p: {"same_claim": True, "prior_id": "pt_doc03"},
        )
        assert dec.outcome is DedupOutcome.ATTACH_SOURCE, (cand, dec)
        assert dec.prior_id == "pt_doc03", dec
        assert priors[1]["content"] == doc03


def test_adversarial_guard_controls_stay_refused() -> None:
    corpus = _never_across_rows()
    assert len(corpus) >= 70
    for a, b, _dim in corpus:
        dec = resolve_claim(
            {"content": b},
            [{"id": "pt_prior", "content": a}],
            mode=CallerMode.EXTRACTION,
            adjudicator=lambda _c, _p: {"same_claim": True, "prior_id": "pt_prior"},
        )
        assert dec.outcome not in svc.FOLD_OUTCOMES, (a, b, dec)
        if (a, b) != ("the plan is approved", "our plan is approved"):
            assert v2.hard_never_across_difference(a, b, allow_value_subset=True) is not None, (a, b)

    # Extra subset & connective adversarial checks.
    refusals = [
        # Reverse subset direction (candidate introduces extra numbers)
        ("The goal of 40 restaurant accounts by December stands.",
         "The goal is to reach 40 restaurant accounts by December, against a current base of 18, so 22 more are needed."),
        # Empty candidate values
        ("We hold 5 restaurant accounts by December.",
         "We hold restaurant accounts by December."),
        # Clock token dropped
        ("The delivery cutoff is 6pm and 5 slots are reserved.",
         "The delivery cutoff has 5 slots reserved."),
        # Currency token dropped
        ("The budget is £48,000 for 2 vans.",
         "The budget covers 2 vans."),
        # Percentage token dropped
        ("Share is 50% across 2 regions.",
         "Share spans 2 regions."),
        # Changed numeric value
        ("The goal is 40 restaurant accounts by December.",
         "The goal is 50 restaurant accounts by December."),
        # Conflicting following-noun binding
        ("We have 2 cats and 3 dogs at home.",
         "We have 3 cats at home."),
        # Directional to / from
        ("we ship to the store", "we ship from the store"),
        # Minimal so / and swap
        ("it rained so we stayed", "it rained and we stayed"),
    ]
    for prior_txt, cand_txt in refusals:
        assert v2.hard_never_across_difference(
            prior_txt, cand_txt, allow_value_subset=True
        ) is not None, (prior_txt, cand_txt)

    # Hostile adjudicator replies: hallucinated id, refused id, non-boolean same_claim.
    doc03 = "The goal is to reach 40 restaurant accounts by December."
    refused_prior = "The goal is to reach 50 restaurant accounts by December."
    cand = "Forty restaurant accounts by the end of December."
    for hostile in (
        lambda _c, _p: {"same_claim": True, "prior_id": "pt_missing"},
        lambda _c, _p: {"same_claim": True, "prior_id": "pt_refused"},
        lambda _c, _p: {"same_claim": "true", "prior_id": "pt_clean"},
    ):
        dec = resolve_claim(
            {"content": cand},
            [
                {"id": "pt_clean", "content": doc03},
                {"id": "pt_refused", "content": refused_prior},
            ],
            mode=CallerMode.EXTRACTION,
            adjudicator=hostile,
        )
        assert dec.outcome is DedupOutcome.NEW, (hostile, dec)

    # _union_needed preserves prior spelling and returns full union.
    union = svc._union_needed(
        {"about_entities": ["Alpha"], "about_subject_entities": ["Marta Reyes"]},
        {"about_entities": ["alpha", "Beta", "marta reyes"]},
    )
    assert union == ("Alpha", "Beta"), union


def test_execute_embed_batched_adjudicator_and_fail_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc03 = (
        "The goal is to reach 40 restaurant accounts by December, against a "
        "current base of 18 restaurant accounts, so 22 more accounts must be added."
    )
    doc06_a = (
        "The restaurant-account goal is unchanged from the start of the year: "
        "forty restaurant accounts by the end of December."
    )
    doc06_b = (
        "As of this check, eighteen restaurant accounts are held and twenty-two "
        "are outstanding against the goal of forty by the end of December."
    )
    search = {
        "mode": "real",
        "degraded": False,
        "reason": None,
        "entities": [],
        "events": [],
        "points": [{
            "id": "pt_doc03_goal",
            "content": doc03,
            "kind": "statement",
            "about_entities": [],
        }],
        "queries_run": 1,
        "query_coverage": {
            "derived": {"point": 1},
            "ran": {"point": 1},
            "failed": {"point": 0},
        },
    }
    embed = {
        "entities": [],
        "events": [],
        "points": [
            {"content": doc06_a, "pointKind": "statement", "about_entities": []},
            {"content": doc06_b, "pointKind": "statement", "about_entities": []},
            {"content": "Unrelated warehouse floor cleaning schedule.", "pointKind": "statement", "about_entities": []},
        ],
        "operators": [],
        "chain_notes": [],
        "link_before_create": [],
    }

    class _FakeRealModel:
        def __init__(self, reply: str, should_raise: bool = False) -> None:
            self.reply = reply
            self.should_raise = should_raise
            self.calls = 0

        def complete(self, *, system: str, user: str, max_tokens: int | None = None) -> str:
            self.calls += 1
            if self.should_raise:
                raise RuntimeError("boom")
            assert "CLAIM DEDUPLICATION ADJUDICATOR" in system
            assert "Unrelated warehouse floor cleaning schedule." not in user
            return self.reply

    # Scripted fakes must NOT trigger _is_real_adjudicator_model.
    fake = _FakeRealModel("{}")
    assert v2._is_real_adjudicator_model(fake) is False
    monkeypatch.delenv("TORTOISE_DEDUP_ADJUDICATOR", raising=False)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    assert v2._is_real_adjudicator_model(fake) is False
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)

    # One single batched call folds both goal candidates onto pt_doc03_goal and rolls stats.
    good_reply = json.dumps({
        "decisions": [
            {"index": 0, "same_claim": True, "prior_id": "pt_doc03_goal", "updates_prior": False},
            {"index": 1, "same_claim": True, "prior_id": "pt_doc03_goal", "updates_prior": False},
        ]
    })
    model = _FakeRealModel(good_reply)
    adj_stats: dict[str, Any] = {}
    res = v2.execute_embed(
        embed, search, session_id="s-doc06",
        adjudicate_model=model, adjudicate_stats=adj_stats,
    )
    assert model.calls == 1, f"expected 1 batch call, got {model.calls}"
    assert len(res["noops"]) == 2, res["noops"]
    assert {n["point_id"] for n in res["noops"]} == {"pt_doc03_goal"}
    assert len(res["payload"]["points"]) == 1, res["payload"]["points"]
    assert adj_stats.get("attempts") == 1, adj_stats
    llm_stats = {"calls": 0, "retries": 0, "truncated": 0, "deadline_aborts": 0}
    v2._rollup_llm(llm_stats, adj_stats, "dedup_adjudicate")
    assert llm_stats["calls"] == 1, llm_stats

    # Malformed JSON (1 call) and raised exceptions (1 attempt + 1 retry = 2 calls)
    # fail safe toward NEW (no crash).
    for bad_model, expected_calls in (
        (_FakeRealModel("not json"), 1),
        (_FakeRealModel("{}", should_raise=True), 2),
    ):
        res_bad = v2.execute_embed(embed, search, session_id="s-doc06-bad", adjudicate_model=bad_model)
        assert bad_model.calls == expected_calls
        assert len(res_bad["noops"]) == 0
        assert len(res_bad["payload"]["points"]) == 3

    # Zero calls when no candidate has a relevant gray prior.
    unrelated_embed = {
        "entities": [], "events": [],
        "points": [{"content": "Unrelated warehouse floor cleaning schedule.", "pointKind": "statement", "about_entities": []}],
        "operators": [], "chain_notes": [], "link_before_create": [],
    }
    idle_model = _FakeRealModel(good_reply)
    v2.execute_embed(unrelated_embed, search, session_id="s-idle", adjudicate_model=idle_model)
    assert idle_model.calls == 0


def test_value_subset_date_guards_and_no_double_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc03 = (
        "The goal is to reach 40 restaurant accounts by December, against a "
        "current base of 18 restaurant accounts, so 22 more accounts must be added."
    )
    dateless_subclaim = (
        "Eighteen restaurant accounts are held today, leaving twenty-two "
        "outstanding against the target."
    )
    assert v2.hard_never_across_difference(
        doc03, dateless_subclaim, allow_value_subset=True
    ) is None
    dec_sub = resolve_claim(
        {"content": dateless_subclaim},
        [{"id": "pt_doc03", "content": doc03}],
        mode=CallerMode.EXTRACTION,
        prior_sources={"pt_doc03": ("session:doc-03",)},
        source="session:doc-06",
        adjudicator=lambda _c, _p: {"same_claim": True, "prior_id": "pt_doc03"},
    )
    assert dec_sub.outcome is DedupOutcome.ATTACH_SOURCE, dec_sub
    assert dec_sub.prior_id == "pt_doc03", dec_sub

    # Equal-value deadline drop and conflicting-date sub-claim MUST stay refused.
    deadline_drop_prior = "Our goal is 40 restaurant accounts by December."
    deadline_drop_cand = "Our goal is 40 restaurant accounts."
    assert v2.hard_never_across_difference(
        deadline_drop_prior, deadline_drop_cand, allow_value_subset=True
    ) == "date"

    conflict_date_prior = (
        "Our goal is to reach 40 restaurant accounts by December, against "
        "18 restaurant accounts held, so 22 needed."
    )
    conflict_date_cand = "18 restaurant accounts held in March, 22 needed."
    assert v2.hard_never_across_difference(
        conflict_date_prior, conflict_date_cand, allow_value_subset=True
    ) == "date"

    for pr, cd in (
        (deadline_drop_prior, deadline_drop_cand),
        (conflict_date_prior, conflict_date_cand),
    ):
        refused = resolve_claim(
            {"content": cd},
            [{"id": "pt_refused", "content": pr}],
            mode=CallerMode.EXTRACTION,
            adjudicator=lambda _c, _p: {"same_claim": True, "prior_id": "pt_refused"},
        )
        assert refused.outcome not in svc.FOLD_OUTCOMES, (pr, cd, refused)

    # Active adjudicate_model must not double-invoke resolve_claim or
    # record_fold_absorbed on a deterministic paraphrase fold.
    prior_para = "Our goal is to reach 40 restaurant accounts by December."
    cand_para = (
        "We are still chasing the same number as at the start of the year, "
        "forty restaurant accounts by the end of December."
    )
    assert v2.value_anchored_paraphrase(prior_para, cand_para) is not None

    resolve_calls = 0
    real_resolve = svc.resolve_claim

    def _counting_resolve(*args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return real_resolve(*args, **kwargs)

    absorbed_calls = 0
    real_absorbed = v2.record_fold_absorbed

    def _counting_absorbed(*args, **kwargs):
        nonlocal absorbed_calls
        absorbed_calls += 1
        return real_absorbed(*args, **kwargs)

    monkeypatch.setattr(svc, "resolve_claim", _counting_resolve)
    monkeypatch.setattr(v2, "record_fold_absorbed", _counting_absorbed)

    class _NoCallModel:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, *, system: str, user: str, max_tokens: int | None = None) -> str:
            self.calls += 1
            return json.dumps({"decisions": []})

    model = _NoCallModel()
    search = {
        "mode": "real",
        "degraded": False,
        "reason": None,
        "entities": [],
        "events": [],
        "points": [{
            "id": "pt_para_prior",
            "content": prior_para,
            "kind": "statement",
            "about_entities": [],
        }],
        "queries_run": 1,
        "query_coverage": {
            "derived": {"point": 1},
            "ran": {"point": 1},
            "failed": {"point": 0},
        },
    }
    embed = {
        "entities": [],
        "events": [],
        "points": [
            {"content": cand_para, "pointKind": "statement", "about_entities": []},
        ],
        "operators": [],
        "chain_notes": [],
        "link_before_create": [],
    }
    res = v2.execute_embed(embed, search, session_id="s-nodup", adjudicate_model=model)
    assert model.calls == 0
    assert len(res["noops"]) == 1, res["noops"]
    assert res["noops"][0]["point_id"] == "pt_para_prior"
    assert resolve_calls == 1, f"expected 1 resolve_claim call, got {resolve_calls}"
    assert absorbed_calls == 1, f"expected 1 record_fold_absorbed call, got {absorbed_calls}"


def test_value_subset_so_and_guard_eval_c_and_adversarial() -> None:
    # Eval C doc-03 vs doc-06 pt 2: multi-value subset rewording swapping so -> and
    # must pass only when allow_value_subset=True and fold when adjudicator affirms.
    prior_c = (
        "The company currently holds 18 restaurant accounts, so reaching the goal "
        "of 40 restaurant accounts by December requires 22 more accounts."
    )
    cand_c = (
        "As of this check, eighteen restaurant accounts are held and twenty-two "
        "are outstanding."
    )
    assert v2.hard_never_across_difference(
        prior_c, cand_c, allow_value_subset=False
    ) is not None
    assert v2.hard_never_across_difference(
        prior_c, cand_c, allow_value_subset=True
    ) is None
    priors = [
        {"id": "pt_noise", "content": "Priya Nair owns account onboarding."},
        {"id": "pt_doc03_c", "content": prior_c},
    ]
    ranked = svc._rank_adjudicator_priors(priors, cand_c)
    assert ranked[0]["id"] == "pt_doc03_c", ranked
    dec = resolve_claim(
        {"content": cand_c},
        priors,
        mode=CallerMode.EXTRACTION,
        prior_sources={"pt_doc03_c": ("session:doc-03",)},
        source="session:doc-06",
        adjudicator=lambda _c, _p: {"same_claim": True, "prior_id": "pt_doc03_c"},
    )
    assert dec.outcome is DedupOutcome.ATTACH_SOURCE, dec
    assert dec.prior_id == "pt_doc03_c", dec

    # Single-value and minimal so/and subset swaps MUST stay refused even with
    # allow_value_subset=True and a hostile adjudicator.
    # Pair 1 keeps shared tokens ['guests', 'booths'] in order with zero anchor/
    # following-noun conflict so ONLY len(vals_b) >= 2 blocks it (kills M3).
    pair_m3 = (
        "The team reserves 40 tables for guests, so 18 booths stay open.",
        "For guests, staff monitor 18 booths and prepare menus.",
    )
    assert v2.hard_never_across_difference(
        pair_m3[0], pair_m3[1], allow_value_subset=True
    ) == "substituted_content", pair_m3
    for pr, cd in (
        pair_m3,
        (
            "The goal is 40 restaurant accounts by December, so we track 18 held.",
            "The team tracks 18 restaurant accounts and logs monthly updates.",
        ),
        (
            "We sold 5 boxes so revenue rose.",
            "We sold 5 boxes and revenue rose.",
        ),
    ):
        assert v2.hard_never_across_difference(
            pr, cd, allow_value_subset=True
        ) is not None, (pr, cd)
        refused = resolve_claim(
            {"content": cd},
            [{"id": "pt_refused", "content": pr}],
            mode=CallerMode.EXTRACTION,
            adjudicator=lambda _c, _p: {"same_claim": True, "prior_id": "pt_refused"},
        )
        assert refused.outcome not in svc.FOLD_OUTCOMES, (pr, cd, refused)


def test_review_round1_p1_p2_guard_regressions_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P1 #1: directional from/to around temporal frame nouns must stay refused
    # under BOTH allow_value_subset=False and allow_value_subset=True.
    for pr, cd in (
        (
            "We moved the deadline from the start of the year.",
            "We moved the deadline to the start of the year.",
        ),
        (
            "We measured from the end of the quarter.",
            "We measured to the end of the quarter.",
        ),
        (
            "The rule applied from the start.",
            "The rule applied to the start.",
        ),
        (
            "We measured 5 samples from the end of the quarter.",
            "We measured 5 samples to the end of the quarter.",
        ),
    ):
        for flag in (False, True):
            assert v2.hard_never_across_difference(
                pr, cd, allow_value_subset=flag
            ) == "substituted_content", (pr, cd, flag)

    # P1 #2: causal so/and flips must stay refused under BOTH flags.
    for pr, cd in (
        (
            "We shipped 5 boxes in rain so 2 crates broke.",
            "We shipped 5 boxes and 2 crates arrived intact.",
        ),
        (
            "We hit 5 targets so we earned 2 bonuses, which helped the team.",
            "We hit 5 targets and we earned 2 bonuses this quarter.",
        ),
    ):
        for flag in (False, True):
            assert v2.hard_never_across_difference(
                pr, cd, allow_value_subset=flag
            ) == "substituted_content", (pr, cd, flag)

    # P1 #3: spelled-out currency and percent drops must stay refused under subset mode.
    for pr, cd in (
        ("Budget is 48,000 pounds across 2 vans.", "Budget covers 2 vans."),
        ("Budget is 50 dollars across 2 vans.", "Budget covers 2 vans."),
        ("Margin is 50 percent across 2 regions.", "Margin spans 2 regions."),
    ):
        assert v2.hard_never_across_difference(
            pr, cd, allow_value_subset=True
        ) == "number", (pr, cd)

    # P2 #4: subset anchor subsequence order and disjoint content following nouns.
    for pr, cd in (
        ("Targets went 18 then 40 then 22.", "Targets went 40 then 18."),
        (
            "We have 10 apples and 10 oranges and 5 pears.",
            "We have 10 bananas and 5 pears.",
        ),
    ):
        assert v2.hard_never_across_difference(
            pr, cd, allow_value_subset=True
        ) == "number", (pr, cd)

    # P2 #5: failed noops ro_query propagates to merges on the same survivor so
    # merges degrades to NOOP (source_state='unknown') instead of ATTACH_SOURCE.
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_DOCUMENT_FINGERPRINT", "0")
    sdk, _events_dir = _make_sdk(tmp_path, "noop-merge-ro-fail")
    try:
        prior = sdk._create_point(
            "statement",
            "Alpha service requires nightly backup.",
            session_id="seed-s1",
        )
        prior_id = prior["id"]
        proj = sdk._get_proj()

        class _PartialResult:
            def __init__(self, pid: str) -> None:
                self._pid = pid

            @property
            def result_set(self):
                def _gen():
                    yield (self._pid, "session:seed-s1")
                    raise RuntimeError("simulated partial source read outage")

                return _gen()

        class _ProxyGraph:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def ro_query(self, cypher: str, *args: Any, **kwargs: Any) -> Any:
                if "extractedFrom" in cypher:
                    return _PartialResult(prior_id)
                return self._inner.ro_query(cypher, *args, **kwargs)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        monkeypatch.setattr(proj, "g", _ProxyGraph(proj.g))
        monkeypatch.setattr(
            v2,
            "extract_session_v2",
            lambda model, conv, session_id=None, **kw: _extract_payload(
                noops=[{"point_id": prior_id, "reason": "identical", "overlap": 1.0}],
                merges=[{
                    "point_id": prior_id,
                    "session_ref": session_id,
                    "overlap": 0.96,
                    "reason": "near_dup_merge",
                    "about_entities": [],
                }],
            ),
        )
        res = sdk.ingest_knowledge(
            conversation=[{"role": "user", "content": "Alpha service nightly backup"}],
            session_id="ro-fail-s2",
        )
        assert res["ok"] is True, res
        assert res["sources_attached"] == 0, res
        assert any("noop source read failed" in w for w in res["warnings"]), res
        merged_pts = [pt for pt in (res.get("points") or []) if pt.get("id") == prior_id]
        assert merged_pts, res.get("points")
        assert all(
            (pt.get("identity_outcome") or {}).get("source_state") == "unknown"
            for pt in merged_pts
        ), merged_pts

        # Also cover merges-only partial source read failure (sdk.py _merge_ids).
        monkeypatch.setattr(
            v2,
            "extract_session_v2",
            lambda model, conv, session_id=None, **kw: _extract_payload(
                noops=[],
                merges=[{
                    "point_id": prior_id,
                    "session_ref": session_id,
                    "overlap": 0.96,
                    "reason": "near_dup_merge",
                    "about_entities": [],
                }],
            ),
        )
        res_m = sdk.ingest_knowledge(
            conversation=[{"role": "user", "content": "Alpha service nightly backup merge only"}],
            session_id="ro-fail-merge-s3",
        )
        assert res_m["ok"] is True, res_m
        assert res_m["sources_attached"] == 0, res_m
        assert any("merge source read failed" in w for w in res_m["warnings"]), res_m
        merge_only_pts = [pt for pt in (res_m.get("points") or []) if pt.get("id") == prior_id]
        assert merge_only_pts, res_m.get("points")
        assert all(
            (pt.get("identity_outcome") or {}).get("source_state") == "unknown"
            for pt in merge_only_pts
        ), merge_only_pts
    finally:
        sdk.close()


def test_dateless_reordered_multivalue_paraphrase_and_deadline_drop_guard() -> None:
    # Eval E doc-03 vs doc-06 pt 2: reordered 3-value paraphrase dropping the
    # parent deadline ("by December") must pass only under allow_value_subset=True
    # and fold when the adjudicator affirms.
    prior_e = (
        "The growth goal is to reach 40 restaurant accounts by December, "
        "from a current base of 18 restaurant accounts — a gap of 22 accounts to close."
    )
    cand_e = (
        "Eighteen restaurant accounts are held today, leaving twenty-two "
        "outstanding against the target of forty."
    )
    assert v2.hard_never_across_difference(
        prior_e, cand_e, allow_value_subset=False
    ) == "date"
    assert v2.hard_never_across_difference(
        prior_e, cand_e, allow_value_subset=True
    ) is None
    dec = resolve_claim(
        {"content": cand_e},
        [{"id": "pt_doc03_e", "content": prior_e}],
        mode=CallerMode.EXTRACTION,
        prior_sources={"pt_doc03_e": ("session:doc-03",)},
        source="session:doc-06",
        adjudicator=lambda _c, _p: {"same_claim": True, "prior_id": "pt_doc03_e"},
    )
    assert dec.outcome is DedupOutcome.ATTACH_SOURCE, dec
    assert dec.prior_id == "pt_doc03_e", dec

    # Same-order multi-value deadline drop MUST stay refused under both flags.
    drop_prior = "We ship 18 boxes and 22 crates in December."
    drop_cand = "We ship 18 boxes and 22 crates."
    for flag in (False, True):
        assert v2.hard_never_across_difference(
            drop_prior, drop_cand, allow_value_subset=flag
        ) == "date", flag
