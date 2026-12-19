"""#14691 Wave 2 PR-A — coarse behavioural coverage for T1/T2 fold & admission.

One test per functionality at the largest sensible grain:
  * corpus paraphrase folds + the #5080/#5139 adversarial refusals;
  * the T2 goal pair fold + point-query tail retention;
  * prior-Event resolution for operator endpoints (#2552/#14691);
  * entity-name phrase order + claim-shape admission gates;
  * T1 scorer accounting separating `content_hash_hit` folds from new rows.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from tortoise import admission, dedup_classify
from tortoise import dedup_service as svc
from tortoise import extractor_v2 as v2

REPO_ROOT = Path(__file__).resolve().parent.parent
BUNDLE = REPO_ROOT / "docs" / "evidence" / "14691-noise-validation"


def _fold_pair(a: str, b: str):
    decision = svc.resolve_claim(
        {"content": b}, [{"id": "pt_prior", "content": a}],
        mode=svc.CallerMode.EXTRACTION)
    record = v2.classify_consolidation(
        {"content": b}, [{"id": "pt_prior", "content": a}])
    return decision, record


def test_corpus_paraphrase_folds_and_adversarial_refusals() -> None:
    folds = [
        ("Chilled goods cannot be delivered without a temperature log entry "
         "for that delivery.",
         "Chilled goods cannot be delivered without a log entry for that "
         "delivery."),
        ("The growth goal depends on the delivery partner continuing to provide "
         "morning slots.",
         "The growth goal depends on the delivery partner keeping the morning "
         "slots."),
        ("The wholesale licence forbids subcontracting chilled goods to a "
         "partner without a validated cold-chain certificate.",
         "Our wholesale licence forbids subcontracting chilled goods to a "
         "partner without a validated cold-chain certificate."),
        ("NordicFreight's 6pm cutoff still cannot make our morning restaurant "
         "slots, so delivery capacity is now the binding limit on the growth goal.",
         "NordicFreight's 6pm cutoff still cannot make our morning restaurant "
         "slots."),
        ("Delivery capacity, not demand, is the binding constraint on adding "
         "restaurant accounts.",
         "Delivery capacity — not demand — is now the binding limit on the "
         "growth goal."),
        ("Each restaurant account requires a morning delivery slot with the cold "
         "chain held below four degrees.",
         "Each restaurant account needs a morning delivery slot with the cold "
         "chain held below four degrees."),
        ("we ship if the build passes",
         "we ship today if the build passes"),
        ("we ship if the build passes by 6pm",
         "we ship if the build passes by six pm"),
        ("we ship if the build passes and we test",
         "we ship if the build passes, and we test"),
        ("we ship this widget to Europe in 3 days",
         "we ship the widget to Europe in 3 days"),
        ("we ship this widget if the build passes",
         "we ship the widget if the build passes"),
        ("we do not ship at 3.5 degrees",
         "we do not ship at 3.5 degrees today"),
        ("The growth goal depends on the delivery partner keeping the "
         "morning slots.",
         "The growth goal depends on the delivery partner continuing to "
         "provide morning slots."),
        ("the plan is approved 5 times",
         "our plan is approved 5 times"),
    ]
    for prior, candidate in folds:
        decision, record = _fold_pair(prior, candidate)
        assert decision.outcome in svc.FOLD_OUTCOMES, (prior, decision)
        assert record.decision == "NOOP", (prior, record.decision)
        # The in-capture seam uses the same fold gate as the classifier.
        assert dedup_classify.rephrase_hit(
            [("pt_prior", prior)], candidate) is not None, (prior, candidate)

    refusals = [
        ("the plan is approved", "our plan is approved"),
        ("the plan is approved", "our plan is approved in staging"),
        ("the plan is approved", "our plan is approved by the board"),
        ("our delivery window needs europe asia africa brazil chile peru updates",
         "delivery window requires europe asia africa brazil chile peru updates"),
        ("the plan is not approved", "our plan is not approved"),
        ("the plan is not approved 5 times",
         "our plan is not approved 5 times"),
        ("the deploy succeeded at 3pm", "the deploy failed at 3pm"),
        ("the cat chased the dog", "the dog chased the cat"),
        ("we ship and test", "we ship or test"),
        ("we ship as planned and test", "we ship as planned or test"),
        ("the cache is not the problem, the lock is",
         "the cache is the problem, the lock is not"),
        ("we ship if the build passes and rollback if the tests fail",
         "we ship if the tests fail and rollback if the build passes"),
        ("we paused for the build failed", "we paused and the build failed"),
        ("we shipped as the build passed", "we shipped and the build passed"),
        # #14691 review: reordering must not bypass the other identity rules.
        ("the deploy did not fail catastrophically at 3pm",
         "the deploy did not succeed at 3pm"),
        ("the deploy did not succeed in staging",
         "the deploy did not fail catastrophically in staging"),
        ("the dog chased the cat in the park",
         "the cat chased the dog in the park today"),
        ("the cat chased the dog in the park",
         "the dog chased the cat in the park now"),
        ("the cat chased the dog in the park",
         "the dog chased the cat in a park"),
        ("we ship if the build passes",
         "we ship if the build passes and the tests pass"),
        ("we ship the blue widget if, for example, the build pipeline passes",
         "we ship the blue widget if the tests pass"),
        ("The deploy succeeded in staging and the cache is on",
         "The deploy failed in staging and the cache is off"),
        ("we ship widgets to Europe and store crates",
         "we ship gadgets to Europe and store boxes"),
        ("we returned the shipment as our audit found damage",
         "we returned the shipment and our audit found damage"),
        ("we kept the old vendor as our costs rose",
         "we kept the old vendor and our costs rose"),
        ("we kept the old vendor as our supplier failed",
         "we kept the old vendor and our supplier failed"),
        ("we paused for the day the build failed",
         "we paused and the day the build failed"),
        ("we ship if the build does not fail catastrophically",
         "we ship if the build does not fail"),
        ("we ship if the build does not fail in staging",
         "we ship if the build does not fail"),
        ("the deploy failed in staging",
         "the deploy failed in production region"),
        ("we ship to northern europe", "we ship to asia"),
        ("the client approved the blue widget plan in the northern region",
         "the client rejected the blue widget plan quickly in the northern region"),
        ("the contract requires fast delivery to depots if the build passes",
         "the contract requires slow delivery to regional depots if the build passes"),
        ("we ship widgets if the build doesn\u2019t pass",
         "we ship widgets if the tests suite doesn't pass"),
        ("the team provides a temperature log for every delivery and stores "
         "crates in the northern depot",
         "the team keeps a temperature log for every delivery and stores "
         "crates in the northern depot"),
        ("we ship widgets and crates to the northern depot",
         "we ship crates to the northern depot daily"),
        ("the cache is not the problem, we ship widgets and crates to the "
         "northern depot",
         "the cache is not the problem, we ship crates to the northern "
         "depot daily"),
        ("we add restaurant widgets across northern europe depots quickly",
         "we add goal widgets across northern europe depots"),
        ("we shipped the order in the morning and the client confirmed receipt",
         "we cancelled the order quickly in the morning and the client confirmed receipt"),
        ("we choose ColdPath Logistics as our delivery partner",
         "we choose ColdPath Logistics or our delivery partner"),
        ("we keep NordicFreight as our delivery partner",
         "we keep NordicFreight but our delivery partner"),
        ("the build passed and the tests failed",
         "the tests failed or the build passed"),
        ("the flag is on and the cache is empty",
         "the cache is empty and the flag is off"),
        ("the cache is not the problem", "the lock is not the real issue"),
        ("we ship if the build pipeline passes", "we ship if the tests pass"),
        ("we ship if at 6:30pm the build pipeline passes",
         "we ship if at 6:30pm the tests pass"),
        ("we ship if the temp is 3.5 degrees and the build pipeline passes",
         "we ship if the temp is 3.5 degrees and the tests pass"),
        ("we ship if the U.S. build pipeline passes",
         "we ship if the U.S. tests pass"),
        ("we ship as long as the build pipeline passes",
         "we ship as long as the tests pass"),
        ("we ship so-long-as the build pipeline passes",
         "we ship so-long-as the tests pass"),
        ("we ship as our build passes", "we ship or our build passes"),
        ("we use the data as our model predicts",
         "we use the data and our model predicts"),
        ("the deploy failed urgently while the build passed",
         "the release failed while the build passed"),
        ("the cache is not the bottleneck for 5 reads",
         "the database is really not the bottleneck for 5 reads"),
        ("we ship 5 widgets to Europe",
         "we ship 5 gadgets and tools to Europe"),
        ("we ship 5 widgets and crates to the northern depot in 3 days",
         "we ship 5 crates to the northern depot daily in 3 days"),
        ("we ship 5 widgets",
         "we ship 5 widgets across all regional depots and every partner"),
        ("our limit is 5 widgets", "pound limit is 5 widgets and crates"),
        ("our rollout plan is approved", "my approved rollout plan"),
        ("we did not ship 1,000 units",
         "we did not ship 1,000 crates and boxes"),
        ("we ship widgets to Europe and store crates",
         "we ship gadgets and tools to Europe and store boxes"),
        ("we ship gadgets and tools to Europe and store boxes",
         "we ship widgets to Europe and store crates"),
        ("we ship the red widget to the store and hold the rest",
         "we ship the blue and green widget to the store and hold the rest"),
        ("we do not ship widgets, we sell red units",
         "we do not ship widgets, we sell blue crates and boxes"),
        ("the client approved 3 blue widget plan in the northern region",
         "the client rejected 3 blue widget plan quickly in the northern region"),
        ("we ship 18 widgets to Europe",
         "we ship 18 crates and boxes to Europe"),
        ("the contract requires fast delivery to depots at 3pm",
         "the contract requires slow delivery to regional depots at 3pm"),
        ("the cat chased the dog in the park quickly",
         "the dog chased the cat in the park"),
        ("the manager hired the engineer for 10 days in the office at 3pm",
         "the engineer hired the manager for 10 days quickly in the office at 3pm"),
        ("the dog chased the cat in the park at 6pm",
         "the cat chased the dog at the park at 6pm"),
        ("we ship 5 widgets and 3 crates to the northern depot at 6pm",
         "we ship 5 crates and 3 pallets to the northern depot at 6pm"),
        ("our plan costs 5 dollars in total",
         "the pound plan costs 5 dollars"),
        ("delivery capacity and the binding limit are set by the wholesale "
         "licence network partners and regional teams in the northern area",
         "delivery capacity binding limit"),
    ]
    for prior, candidate in refusals:
        decision, record = _fold_pair(prior, candidate)
        assert decision.outcome not in svc.FOLD_OUTCOMES, (prior, candidate)
        assert record.decision != "NOOP", (prior, record.decision)

    for prior, candidate in (
        ("the plan is approved", "our plan is approved by the board"),
        ("the plan is not approved", "our plan is not approved"),
        ("the plan is not approved 5 times",
         "our plan is not approved 5 times"),
    ):
        assert svc.canonical_fold(prior, candidate)[0] is False, (prior, candidate)
        assert dedup_classify.rephrase_hit(
            [("pt_prior", prior)], candidate) is None, (prior, candidate)

    assert dedup_classify.rephrase_hit(
        [("pt_prior", "the deploy failed in staging")],
        "the deploy failed in production region") is None
    assert dedup_classify.rephrase_hit(
        [("pt_prior",
          "the client approved 3 blue widget plan in the northern region")],
        "the client rejected 3 blue widget plan quickly in the northern region"
    ) is None
    # A marker-bearing claim with an added qualifier is not an UPDATE/supersede
    # rival (the shared-content fold softening is fold-guard-only).
    assert v2.supersede_allowed(
        "the cache is not the problem",
        "the cache is not the problem in staging") is False
    # A gate-refused subset pair is not promoted to NOOP by the subset band.
    blocked_prior = {"id": "p1", "content":
                     "our team did not ship the blue widget to the northern depot"}
    blocked_cand = {"id": "c1",
                    "content": "the team did not ship the blue widget",
                    "about_entities": ["Acme"]}
    assert v2.classify_consolidation(
        blocked_cand, [blocked_prior], entity_mentions=["Acme"]
    ).decision == "ADD"

    # The in-capture seam and the against-store classifier agree on a
    # gate-refused paraphrase, and an attachment refusal is reported as such.
    goal_prior = ("The growth goal depends on the delivery partner continuing "
                  "to provide morning slots.")
    goal_cand = ("The growth goal depends on the delivery partner keeping the "
                 "morning slots.")
    assert v2.classify_consolidation(
        {"content": goal_cand},
        [{"id": "pt", "content": goal_prior}]).decision == "NOOP"
    assert svc.canonical_fold(goal_prior, goal_cand)[0] is True
    before = v2.vocabulary_gap_snapshot()["fold_decisions"]
    v2.classify_consolidation(
        {"content": goal_cand}, [{"id": "pt", "content": goal_prior}])
    assert v2.vocabulary_gap_snapshot()["fold_decisions"] > before
    wider = v2.classify_consolidation(
        {"content": goal_cand, "about_entities": ["A", "B"]},
        [{"id": "pt", "content": goal_prior, "about_entities": ["A"]}])
    assert wider.decision == "ADD"
    assert wider.near_miss["refused"] == "attachments"
    scope_prior = {"id": "pt_scope",
                   "content": "the cache is not the problem",
                   "about_entities": ["A"], "when": "2026-12-01"}
    scope_cand = {"content": "the cache is not the problem in staging",
                  "about_entities": ["A", "B"]}
    for current_date in ("2026-12-09", "2026-11-01"):
        scope_add = v2.classify_consolidation(
            scope_cand, [scope_prior], current_date=current_date)
        assert scope_add.decision == "ADD", scope_add
        assert scope_add.near_miss["refused"] == "identity", scope_add.near_miss
    # The classifier records the absorbed census ONCE for a boundary-clean NOOP.
    v2.reset_vocabulary_gap_census()
    assert v2.classify_consolidation(
        {"content": "the team meets weekly"},
        [{"id": "pt", "content": "the team meets weekly in main office"}]
    ).decision == "NOOP"
    assert v2.vocabulary_gap_snapshot()["fold_decisions"] == 1


def test_t2_goal_pair_folds_and_point_query_retains_tail() -> None:
    prior = ("The company currently holds 18 restaurant accounts, so reaching "
             "40 by December requires 22 more.")
    candidate = ("As of this check, eighteen restaurant accounts are held, "
                 "leaving twenty-two outstanding against the target of forty "
                 "by the end of December.")
    decision = svc.resolve_claim(
        {"content": candidate}, [{"id": "pt_70db", "content": prior}],
        mode=svc.CallerMode.EXTRACTION)
    assert decision.outcome in svc.FOLD_OUTCOMES, decision
    assert decision.prior_id == "pt_70db"
    assert dedup_classify.rephrase_hit([("pt_70db", prior)], candidate) \
        is not None
    assert v2.classify_consolidation(
        {"content": candidate},
        [{"id": "pt_70db", "content": prior}]).decision == "NOOP"
    # Single-valued agreement between the classifier and the shared arm.
    single_prior = "the plan costs 5 dollars"
    single_cand = "our plan costs 5 dollars"
    assert v2.classify_consolidation(
        {"content": single_cand},
        [{"id": "pt", "content": single_prior}]).decision == "NOOP"
    assert svc.canonical_fold(single_prior, single_cand)[0] is True
    # Single-value additive broadening is refused consistently by the
    # classifier, canonical_fold and the in-capture seam.
    cutoff_prior, cutoff_cand = "the cutoff is 6pm", "the order cutoff time is six pm"
    assert v2.classify_consolidation(
        {"content": cutoff_cand},
        [{"id": "pt", "content": cutoff_prior}]).decision == "ADD"
    assert svc.canonical_fold(cutoff_prior, cutoff_cand)[0] is False
    assert dedup_classify.rephrase_hit(
        [("pt", cutoff_prior)], cutoff_cand) is None

    query = v2._candidate_query_text("point", candidate)
    assert len(query) <= v2._QUERY_TEXT_WIDTH["point"]
    for token in ("target", "forty", "december"):
        assert token in query.lower(), (token, query)


def test_operator_endpoint_resolves_prior_event_without_minting_a_point() -> None:
    prior_event = ("The company chose ColdPath Logistics as its delivery "
                   "partner, replacing incumbent NordicFreight, because "
                   "ColdPath meets the morning restaurant slots.")
    embed = {
        "entities": [], "events": [],
        "points": [{"content": "the cutoff decision holds for the quarter",
                    "pointKind": "statement", "about_entities": []}],
        "operators": [{"src": "the cutoff decision holds for the quarter",
                       "dst": prior_event, "op_type": "IMPL"}],
        "chain_notes": [], "link_before_create": [],
    }
    search = {
        "mode": "real", "degraded": False, "reason": None,
        "entities": [], "points": [],
        "events": [{"id": "ev_prior", "content": prior_event}],
        "queries_run": 2,
        "query_coverage": {"derived": {"point": 1, "event": 1},
                           "ran": {"point": 1, "event": 1},
                           "failed": {"point": 0, "event": 0}},
    }
    result = v2.execute_embed(embed, search, session_id="s1")
    ops = result["payload"]["operators"]
    assert len(ops) == 1
    assert ops[0]["dst"] == "ev_prior"
    assert all(p["content"] != prior_event for p in result["payload"]["points"])
    assert result["stats"]["operator_endpoints_minted"] == 0


def test_admission_phrase_order_and_claim_shape_gate() -> None:
    corpus = json.loads((BUNDLE / "corpus" / "noise-corpus.json").read_text())
    edus = [{"role": "user", "text": turn["content"]}
            for doc in corpus["documents"] for turn in doc["turns"]]
    bad_phrase = "missing cold-chain log entry accountability"
    bad_shape = ("morning delivery slot with the cold chain held below "
                 "four degrees")
    valid = [
        ("Dev Patel", "core:naturalPerson"),
        ("validated cold-chain certificate", "core:standard"),
        ("first delivery with a temperature log", "core:standard"),
        ("40 restaurant accounts by December", "core:goal"),
        ("cold-chain rule", "core:rule"),
    ]
    batch = {
        "entities": ([{"name": n, "kind": k} for n, k in valid]
                     + [{"name": bad_shape, "kind": "core:rule"}]),
        "points": [],
        "events": [{
            "content": "No capital spend is approved unless Dev Patel approves it.",
            "quote": "No capital spend is approved unless Dev Patel approves it.",
            "eventKind": "core:decision",
            "about_entities": ["Dev Patel"],
        }],
        "operators": [], "relations": [],
    }
    result = admission.admit_entities(batch, source="session:test", edus=edus)
    admitted_names = {e["name"] for e in result["entities"]}
    assert {n for n, _ in valid} <= admitted_names
    assert bad_shape not in admitted_names

    # Phrase ORDER is graded against the capture's own source (one document's
    # turns in the real ingest path). The scrambled phrase from doc-04 is
    # refused there; the four nominalised corpus entities still ground
    # (#14691 review: the strict span bound over-blocked them).
    doc04_index = admission.build_raw_source_index([
        {"role": "user", "text": t["content"]}
        for t in corpus["documents"][3]["turns"]])
    assert admission.verify_entity_in_source(bad_phrase, doc04_index)[0] \
        is False
    for di, name in ((0, "the delivery partner decision"),
                     (0, "the own refrigerated van option"),
                     (1, "the cold-chain rules as operational preferences"),
                     (1, "the 4 degrees Celsius cold-chain constraint")):
        doc_index = admission.build_raw_source_index([
            {"role": "user", "text": t["content"]}
            for t in corpus["documents"][di]["turns"]])
        assert admission.verify_entity_in_source(name, doc_index)[0] is True, \
            name
    verdicts = {d["name"]: d["verdict"] for d in result["demoted"]}
    assert verdicts[bad_shape] == admission.CLAIM_SHAPED_ENTITY
    assert result["stats"]["claim_shaped_entity"] == 1
    # Event CONTENTS are legitimately sentences and are never shape-gated.
    assert len(result["admitted_events"]) == 1

    # Title-Cased proper names are names, not clauses — a capitalised word that
    # spells an auxiliary/connective must not demote them (#14691 review).
    for proper in ("Will Smith", "May Parker", "Good Will Industries",
                   "No Frills", "No Frills of America", "IF Insurance",
                   "That Place", "Will of the People", "May the Force",
                   "U.S.", "Washington, D.C.", "Yahoo!", "Ph.D.",
                   "No Country for Old Men", "No 10 Garden",
                   "first delivery with a validated cold-chain certificate",
                   "last will and testament", "no-show fee", "can opener",
                   "will smith", "good will industries", "will smith jr",
                   "may parker jones", "if insurance group", "Sales Dept.",
                   "Order No.", "Acme Bros.", "Berlin Mfg.",
                   "the will call fee policy", "no can opener policy",
                   "the can recycling program", "Can Opener Set",
                   "Will Call Set", "No Left Turn", "No Frills Clothing Set",
                   "No Frills Made", "Smith, J.", "John F.",
                   "Be Well Clinic", "Have a Nice Day Cafe",
                   "no frills clothing set", "will call set",
                   "can opener set", "no frills made",
                   "vendor approved list", "pre-approved vendor"):
        assert admission.is_claim_shaped_entity_name(proper) is False, proper
    for claim_name in ("The Flag Is Off", "No Capital Spend Approved",
                       "No Capital Spend Approved This Quarter",
                       "Do Not Ship This Widget", "Can We Ship This Widget",
                       "Will We Approve This Spend",
                       "Should We Buy More Stock", "The Build Will Pass",
                       "Dogs Can Swim", "The Deploy Must Ship",
                       "the build will pass", "will we ship",
                       "Is the flag off", "Was the deploy successful",
                       "Are we shipping", "Did the deploy fail",
                       "Marta Reyes owns delivery scheduling",
                       "delivery scheduled for tomorrow",
                       "delivery scheduled tomorrow",
                       "invoice approved yesterday",
                       "order approved last week",
                       "delivery completed successfully",
                       "order approved two weeks ago",
                       "invoice approved 3 times",
                       "order approved last 2 days",
                       "order approved last Friday",
                       "Order Approved Last Friday",
                       "delivery scheduled next Monday",
                       "Delivery Scheduled Next Monday",
                       "invoice paid last Tuesday",
                       "invoice approved via email",
                       "invoice approved pending payment",
                       "delivery scheduled pending approval",
                       "delivery scheduled Q1",
                       "payment confirmed via stripe",
                       "order approved last night",
                       "delivery scheduled last weekend",
                       "delivery scheduled week after next",
                       "invoice approved once reviewed",
                       "order approved subject to review",
                       "delivery scheduled 6pm",
                       "invoice approved 6pm",
                       "Delivery Scheduled 6pm",
                       "delivery scheduled morning",
                       "invoice paid cash",
                       "delivery scheduled noon",
                       "delivery scheduled overnight",
                       "delivery scheduled weekend",
                       "invoice paid Tuesday",
                       "Order Approved Tuesday",
                       "Delivery Scheduled Tuesday",
                       "no changes made", "no results found",
                       "no records kept", "no harm done", "no stock left",
                       "no seats left", "no time left", "no calls made",
                       "no claims made", "no bids made", "no deposits held",
                       "no deadline set", "no offers held", "no money left",
                       "no rooms left",
                       "capital spend approved", "delivery slot approved",
                       "ColdPath Logistics offers a 9pm cutoff"):
        assert admission.is_claim_shaped_entity_name(claim_name) is True, claim_name

    # A pack-authored kind is never claim-shape-gated, even when its local name
    # collides with a core kind (`product-strategy:workflow`).
    pack_batch = {"entities": [{"name": bad_shape,
                                "kind": "product-strategy:workflow"}],
                  "points": [], "events": [], "operators": [],
                  "relations": []}
    pack_result = admission.admit_entities(
        pack_batch, source="session:test", edus=edus)
    assert [e["name"] for e in pack_result["entities"]] == [bad_shape]
    assert pack_result["stats"]["claim_shaped_entity"] == 0

    # The documented `edus is None` back-compat contract stays kind-only.
    legacy = admission.admit_entities(
        {"entities": [{"name": bad_shape, "kind": "core:rule"}],
         "points": [], "events": [], "operators": [], "relations": []},
        source=None, edus=None)
    assert [e["name"] for e in legacy["entities"]] == [bad_shape]


def _score_module():
    path = BUNDLE / "score_t1_t5.py"
    spec = importlib.util.spec_from_file_location("noise_score_14691", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_t1_scorer_separates_content_hash_folds_from_new_restatements() -> None:
    module = _score_module()
    module.load = lambda _name: {"entities": [], "neighbours": {}}
    overview = {
        "taxonomy": {"Point": 1, "Event": 0, "Subject": 0, "Object": 0,
                     "Source": 1},
        "structure": {"total": 1, "operators": 0},
        "pointkinds": {"by_kind": {"statement": 1}},
        "sources": {"total": 1, "with_points": 1},
    }
    empty = {
        "taxonomy": {"Point": 0, "Event": 0, "Subject": 0, "Object": 0,
                     "Source": 0},
        "structure": {"total": 0, "operators": 0},
        "pointkinds": {"by_kind": {}},
        "sources": {"total": 0, "with_points": 0},
    }

    def receipt(p2_points):
        return {
            "passes": [
                {"pass": 1, "overview_before": empty,
                 "overview_after": overview,
                 "documents": [{"doc_id": "doc-01", "result": {
                     "points": [{"point_id": "pt_1",
                                 "text": "the cache is the lock",
                                 "dedup": "new"}],
                     "relation_write": {"edges": []}, "stats": {}}}]},
                {"pass": 2, "overview_before": overview,
                 "overview_after": overview,
                 "documents": [{"doc_id": "doc-01-replay", "result": {
                     "points": p2_points,
                     "relation_write": {"edges": []}, "stats": {}}}]},
            ],
        }

    folded = module.t1(receipt([{
        "point_id": "pt_1", "text": "the cache is the lock",
        "dedup": "content_hash_hit"}]))
    assert folded["restated_points_pass_2"]["restating_a_pass_1_point"] == 1
    assert folded["restated_points_pass_2"]["restating_new_points"] == 0
    assert folded["verdict"] == "PASS", folded["verdict"]

    restated = module.t1(receipt([{
        "point_id": "pt_2", "text": "the cache is the lock",
        "dedup": "new"}]))
    assert restated["restated_points_pass_2"]["restating_new_points"] == 1
    assert restated["verdict"] == "FAIL", restated["verdict"]
