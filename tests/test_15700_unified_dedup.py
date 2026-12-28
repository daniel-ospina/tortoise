"""#15700 — the unified write-time deduplication SERVICE, at a behavioural grain.

⛔ WHAT THIS FILE IS FOR, and what it deliberately does not do. One test per
FUNCTIONALITY, at the coarsest grain that can still fail:

* the never-across guard, driven against the WHOLE committed #5080 corpus
  (imported, not re-listed — a copy would be a second source of truth) and under
  a hostile adjudicator that answers "same claim" to everything;
* exact re-ingest across a NEW location, including the SDK-minted (non-``pt_``)
  prior whose fold-and-attach the baseline instrument measured as LOST;
* a paraphrase fold: no new Point, canonical text UNCHANGED (D12/O4), the new
  Source attached;
* the authored door's default fold, its ``folded_into`` receipt, the
  ``dedup=False`` bypass, and the value-revision advisory;
* the Rung 0 document fingerprint: identical bytes skip re-extraction, a new
  extractor version does not, a new URL attaches.

It pins no private helper's shape and no number the baseline receipt carries —
those are properties in ``tests/test_15700_baseline_script.py``. A test here
that would red on a legitimate re-implementation of the same behaviour is a
shape-pin and does not belong (agent-infra PR #4318).
"""

from __future__ import annotations

import importlib.util
import os
import pathlib

import pytest

from tortoise import dedup_service as svc
from tortoise.dedup_service import (
    CallerMode,
    DedupOutcome,
    resolve_claim,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _never_across_corpus() -> list[tuple[str, str, str]]:
    """The committed #5080 corpus, imported rather than copied.

    ⛔ Imported on purpose. A copy here would drift from the file the repo's own
    boundary suite grades, and the drift would look like extra coverage.
    """
    spec = importlib.util.spec_from_file_location(
        "_never_across_5080_for_15700",
        REPO_ROOT / "tests" / "test_never_across_fold_5080.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [(a, b, d) for a, b, d in module.NEVER_ACROSS]


def _prior(content: str, pid: str = "pt_prior", **extra) -> dict:
    return {"id": pid, "content": content, "kind": "statement", **extra}


# ── the guard: the property that may never be spent ────────────────────────

def test_the_guard_refuses_every_committed_never_across_pair_even_hostile():
    """Every pair the repo's boundary corpus calls distinguishing stays NEW.

    ⛔ TWO legs, and the second is the one that matters: a hostile adjudicator
    (`merge_flagged=True`) stands in for a degraded, injected or prompt-injected
    arbiter that answers "same claim" to everything. The deterministic guard runs
    FIRST, so a fold is impossible whichever way the arbiter answers — the flag
    is necessary and never sufficient (D12/O4).

    ⛔ And the corpus is adversarial by construction: each pair differs in a
    dimension `fold_allowed` refuses, so a guard that stopped asking the question
    would fold something here rather than pass vacuously.
    """
    corpus = _never_across_corpus()
    assert len(corpus) >= 70, "the committed corpus went missing or shrank"

    folded: list[tuple[str, str]] = []
    hostile: list[tuple[str, str]] = []
    for a, b, _dimension in corpus:
        for flagged, sink in ((False, folded), (True, hostile)):
            decision = resolve_claim(
                {"content": b}, [_prior(a)],
                mode=CallerMode.EXTRACTION, merge_flagged=flagged)
            if decision.outcome in svc.FOLD_OUTCOMES:
                sink.append((a, b))

    assert folded == [], f"the guard folded a distinguishing pair: {folded[:3]}"
    assert hostile == [], (
        "a hostile adjudicator defeated the guard: " + repr(hostile[:3]))


def test_a_free_form_adjudicator_verdict_is_discarded_not_obeyed():
    """Only a closed-choice boolean verdict can fold; prose cannot.

    A verdict that can return a sentence is a verdict that can rewrite a
    canonical claim, so the contract is enforced at the seam: a callable that
    answers ``{"same_claim": "YES", "content": "merged text"}`` is not an answer
    and the claim is stored as NEW (with ``possible_duplicate``, never silently).
    """
    a = "the quarterly report was filed on the ninth of May"
    b = "we filed the quarterly report on the ninth of May, as required"
    decision = resolve_claim(
        {"content": b}, [_prior(a)],
        mode=CallerMode.AUTHORED,
        adjudicator=lambda _c, _p: {"same_claim": "YES", "content": "merged"})
    assert decision.outcome is DedupOutcome.NEW
    assert any(note["code"] == "possible_duplicate"
               for note in decision.advisories)


def test_a_closed_choice_same_claim_verdict_folds_and_unions_attachments():
    """A real boolean verdict folds — and a candidate naming MORE entities than
    the prior produces the UNION, never a silent drop.

    This is the #5006 half of D12/O4 on the adjudicated rung: the fold emits no
    payload point, so any entity only the candidate names would vanish unless the
    outcome is `MERGE_ATTACHMENTS` carrying the union.
    """
    prior = _prior("the ingest queue is missing backpressure control",
                   about_entities=["ingest queue"])
    candidate = {"content": "the ingest queue lacks backpressure control entirely",
                 "about_entities": ["ingest queue", "backpressure"]}
    decision = resolve_claim(
        candidate, [prior], mode=CallerMode.EXTRACTION,
        adjudicator=lambda _c, _p: {"same_claim": True,
                                    "prior_id": "pt_prior"})
    assert decision.outcome is DedupOutcome.MERGE_ATTACHMENTS
    assert "backpressure" in decision.union_entities
    assert decision.prior_id == "pt_prior"


def test_the_adjudicators_prior_id_is_validated_against_the_guard_clean_set():
    """A model reply may not choose a prior the guard did not clear.

    ⛔ The adjudicator is an INJECTED MODEL CALL — the component D12/O4 assumes
    may be degraded or prompt-injected — and `_run_adjudicator` enforces only the
    SHAPE of its answer. Two hostile replies, both refused (the claim is stored
    NEW, with `possible_duplicate`, never silently):

      * `prior_id` naming a prior the GUARD REFUSED. Folding there defeats
        `hard_never_across_difference` from the reply side — the unbypassable
        property D12/O4 mandates would hold for the deterministic ladder and
        leak through the model seam.
      * `prior_id` naming NO candidate at all (a hallucinated id). Folding onto
        a node nothing holds drops the caller's claim and targets nothing, and
        `_union_needed`/`_attachments_preserved` fail open on an absent row.

    The guard-clean candidate is present in both cases, so the rung RUNS — the
    test cannot pass vacuously by never reaching the adjudicator.
    """
    gray = _prior("the ingest queue is missing backpressure control",
                  pid="pt_clean")
    refused = _prior("the ingest queue is missing 5 backpressure controls",
                     pid="pt_refused")
    # Below the lexical NOOP band so the adjudicator rung is actually reached
    # (the old candidate folded deterministically at rung 3a after #14691).
    candidate = {"content": "the ingest pipeline lacks flow regulation entirely"}
    # Precondition: the guard really does refuse the second prior, so the
    # refused-id leg is not testing a prior that was clean all along.
    assert svc.hard_never_across_difference(
        str(refused["content"]), candidate["content"]) is not None

    for hostile_id in ("pt_refused", "pt_never_existed"):
        decision = resolve_claim(
            candidate, [gray, refused], mode=CallerMode.EXTRACTION,
            adjudicator=lambda _c, _p, pid=hostile_id: {
                "same_claim": True, "prior_id": pid})
        assert decision.outcome is DedupOutcome.NEW, (
            f"the adjudicator folded onto {hostile_id!r}: ", decision)
        assert decision.prior_id in (None, ""), decision
        assert any(note["code"] == "possible_duplicate"
                   for note in decision.advisories), decision.advisories


# ── Rung 1: exact identity, including the id shape that lost the witness ───

def test_an_exact_re_ingest_from_a_new_location_attaches_its_source():
    """Identical bytes at a NEW source: +0 Points, +1 source link.

    ⛔ The `minted_id` leg is the WU 0 baseline's measured defect: the shipped
    capture handler gated its fold on the surviving Point's `pt_` prefix, so an
    SDK-minted claim folded the DECISION and dropped the new document's
    provenance. Both id shapes must behave identically now — the id spelling is
    not an input to the decision.
    """
    content = "ColdPath Logistics offers a 9pm cutoff and a validated certificate."
    for prior_id in ("pt_9f2c1a", "01J8ZK4MINTEDID"):
        decision = resolve_claim(
            {"content": content},
            [_prior(content, pid=prior_id)],
            mode=CallerMode.EXTRACTION,
            prior_sources={prior_id: ("session:doc-03",)},
            source="session:doc-06",
        )
        assert decision.outcome is DedupOutcome.ATTACH_SOURCE, prior_id
        assert decision.prior_id == prior_id
        # …and re-reading the SAME document is idempotent: nothing is linked.
        again = resolve_claim(
            {"content": content}, [_prior(content, pid=prior_id)],
            mode=CallerMode.EXTRACTION,
            prior_sources={prior_id: ("session:doc-06",)},
            source="session:doc-06")
        assert again.outcome is DedupOutcome.NOOP


def test_a_user_forced_alias_folds_deterministically():
    """A wording the user merged into a Point (#15794) must not be re-minted.

    The user already decided those two sentences are one claim, so the fold is
    an IDENTITY, not a paraphrase to be adjudicated — and it must not depend on
    either sentence's token overlap with the other.
    """
    prior = _prior("we ship the client on the legacy path")
    decision = resolve_claim(
        {"content": "client shipping follows the legacy route"},
        [prior], mode=CallerMode.AUTHORED,
        prior_aliases={"pt_prior": ["client shipping follows the legacy route"]})
    assert decision.outcome in svc.FOLD_OUTCOMES
    assert decision.match_method == "user_merged_alias"


def test_the_entity_identity_is_parent_scoped_and_never_mints(sdk_factory):
    """Rung 1's entity leg, EXERCISED against real holders (not just key maths).

    ⛔ The #15700 review's P3: this row used to assert only that
    `entity_identity_key` returns equal strings for two spellings — nothing
    called the resolver, so a mutant that returned the FIRST holder
    unconditionally left it green while the docstring claimed three properties.
    `resolve_entity_identity` was trimmed from `dedup_service` because it had no
    caller (the canonical `entity_identity.resolve_fold_name` is what the real
    entity-fold sites call), so this test pins the CANONICAL resolver — the
    contract the trim now names.

    All three properties in one test because they are one contract (the
    resolver's answer set), and each is a different branch of it:
      * one live holder → that id (the link is wired on it);
      * two live holders → ambiguous, NOT a fold;
      * no holder → never mints, NOT a fold.
    """
    from tortoise.entity_identity import resolve_fold_name

    key_a = svc.entity_identity_key("Object", "Acme Ltd.")
    key_b = svc.entity_identity_key("object", "  acme ltd. ")
    assert key_a == key_b, "a folded name must be kind-bounded and case-folded"
    assert svc.entity_identity_key("Subject", "Acme Ltd.") != key_a
    # A different name is a different identity — the alias table, never a
    # similarity score, is what collapses two spellings.
    assert svc.entity_identity_key("Object", "Acme") != key_a

    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g

        def _raw(node_id: str, name: str, ts: str) -> None:
            props = {"id": node_id, "name": name, "objectKind": "organization",
                     "status": "live", "createdAt": ts}
            assigns = ", ".join(f"{k}: ${k}" for k in props)
            g._query(f"CREATE (n:Object {{{assigns}}})", params=props)

        # 0 holders → no fold and NOTHING minted (a fold-time mint cannot be
        # journaled, so replay would create a different id).
        assert resolve_fold_name(g, "Object", "Never Registered Ltd.") is None
        before = g._query(
            "MATCH (o:Object) RETURN count(o)").result_set[0][0]
        assert resolve_fold_name(g, "Object", "Never Registered Ltd.") is None
        after = g._query(
            "MATCH (o:Object) RETURN count(o)").result_set[0][0]
        assert after == before, "the resolver minted a holder — it never may"

        # 1 live holder → its id, so the edge is wired on the entity itself.
        _raw("obj_solo", "Solo Holdings", "2026-01-01")
        assert resolve_fold_name(g, "Object", "Solo Holdings") == "obj_solo"

        # 2 live holders → AMBIGUOUS: two twins are not one entity, so no fold.
        _raw("obj_twin_a", "Twin Holdings", "2026-01-01")
        _raw("obj_twin_b", "Twin Holdings", "2026-01-02")
        assert resolve_fold_name(g, "Object", "Twin Holdings") is None, (
            "two live holders must be ambiguous, never a silent pick")
    finally:
        sdk.close()


# ── Rung 3: the paraphrase fold, and D12/O4's two halves ───────────────────

@pytest.mark.parametrize(("a", "b"), [
    ("Our goal is to reach 40 restaurant accounts by December.",
     "We are still chasing the same number as at the start of the year, "
     "forty restaurant accounts by the end of December."),
    ("We currently hold 18 restaurant accounts, so we need 22 more.",
     "We hold eighteen today, so twenty-two are outstanding."),
    ("ColdPath Logistics offers a 9pm cutoff and a validated cold-chain "
     "certificate.",
     "ColdPath Logistics offers a 9pm cutoff that meets the cold-chain "
     "certificate requirement."),
])
def test_a_paraphrase_folds_and_attaches_without_touching_the_canonical(a, b):
    """The same fact re-worded: fold + attach, canonical text UNCHANGED.

    ⛔ The canonical text assertion is the D12/O4 "never fuse the claim" half —
    the service decides and the caller writes, and nothing in either is allowed
    to synthesize a blended third sentence.
    """
    canon = _prior(a)
    before = canon["content"]
    decision = resolve_claim(
        {"content": b}, [canon], mode=CallerMode.EXTRACTION,
        prior_sources={"pt_prior": ("session:doc-03",)},
        source="session:doc-06")
    assert decision.outcome is DedupOutcome.ATTACH_SOURCE
    assert decision.folded_into == "pt_prior"
    assert canon["content"] == before


def test_a_multi_token_predicate_substitution_never_folds():
    """A two-word subject/predicate swap with an EQUAL value is two claims.

    ⛔ The #8447 review finding (P1), pinned at the decision layer: dropping the
    generic two-way arm must not licence a name/predicate substitution. These
    pairs report on a DIFFERENT thing (a migration claim vs a sighting report)
    and carry the same number, so every other guard is satisfied — only the
    substitution arm can refuse them. Both write directions are asserted, because
    the leak was symmetric and a one-directional pin would miss half of it.

    D12/O4 names the dimension directly ("never fold across differences in …
    names … scopes"), so a fold here retires a claim the caller wrote, which the
    ruling calls memory loss. A false KEEP is the acceptable side of that
    asymmetry — which is why the committed paraphrase fixtures (all of them
    insert or drop material) still fold, asserted in the same test so a fix that
    narrowed paraphrases too would be visible here rather than in a recall number.
    """
    for a, b in (
        ("zebra migration claim number 00",
         "zebra sighting report number 00"),
        ("zebra sighting report number 00",
         "zebra migration claim number 00"),
        ("the northern route cost 12 units",
         "the southern track cost 12 units"),
    ):
        for mode in (CallerMode.EXTRACTION, CallerMode.AUTHORED):
            decision = resolve_claim(
                {"content": b}, [_prior(a)], mode=mode,
                # a hostile arbiter must not rescue a substitution either
                merge_flagged=True)
            assert decision.outcome not in svc.FOLD_OUTCOMES, (
                f"a multi-token substitution folded in {mode}: "
                f"{a!r} -> {b!r} ({decision.outcome})")

    # …and the genuine paraphrases still fold, so the refusal is about the
    # SUBSTITUTION shape and not about length or noun phrases in general.
    for a, b in (
        ("Our goal is to reach 40 restaurant accounts by December.",
         "We are still chasing the same number as at the start of the year, "
         "forty restaurant accounts by the end of December."),
        ("ColdPath Logistics offers a 9pm cutoff and a validated cold-chain "
         "certificate.",
         "ColdPath Logistics offers a 9pm cutoff that meets the cold-chain "
         "certificate requirement."),
    ):
        decision = resolve_claim(
            {"content": b}, [_prior(a)], mode=CallerMode.EXTRACTION)
        assert decision.outcome in svc.FOLD_OUTCOMES, (
            f"a genuine paraphrase stopped folding: {a!r} -> {b!r}")


def test_an_unrelated_claim_and_a_value_change_are_not_folds():
    """The control: a claim sharing nothing must mint, and a changed VALUE is a
    revision (SUPERSEDE) — never a fold, never a silent retirement of a rival."""
    prior = _prior("We currently hold 18 restaurant accounts, so we need 22 more.")
    unrelated = resolve_claim(
        {"content": "Priya Nair owns account onboarding."}, [prior],
        mode=CallerMode.EXTRACTION)
    assert unrelated.outcome is DedupOutcome.NEW

    revised = resolve_claim(
        {"content": "We now hold 40 restaurant accounts, so we need 0 more."},
        [prior], mode=CallerMode.EXTRACTION)
    assert revised.outcome is not DedupOutcome.NOOP
    assert revised.outcome is not DedupOutcome.ATTACH_SOURCE


# ── authoured door: default dedup, bypass, and the revision advisory ───────

CLAIM = "Our cash buffer is 31,000 pounds and is committed to the March payments."
PARAPHRASE = "The 31,000 pound cash buffer is committed to March supplier payments."


def test_the_authored_door_dedups_by_default_and_says_so(sdk_factory):
    """`create_entity(type="point")` folds a paraphrase by DEFAULT, mints on
    `dedup=False`, and reports `folded_into` so the caller can opt out.

    One test, four behaviours — they are one contract: a caller must be able to
    tell what happened to their write and how to get the other outcome. Splitting
    them would produce four tests describing one API promise.
    """
    sdk = sdk_factory()
    try:
        first = sdk.create_entity(type="point", name=CLAIM)
        first_id = first["node"]["id"]
        assert first.get("folded_into") is None, first

        repeat = sdk.create_entity(type="point", name=CLAIM)
        assert repeat["node"]["id"] == first_id, (
            "an exact repeat must fold onto the first write: " + repr(repeat))
        assert repeat["identity"]["outcome"] == "merged"

        folded = sdk.create_entity(type="point", name=PARAPHRASE)
        assert folded["node"]["id"] == first_id, (
            "a high-confidence paraphrase must fold by default: " + repr(folded))
        assert folded.get("folded_into") == first_id
        # I1 (#15144): a folded write is never reported as `minted`.
        assert folded["identity"]["outcome"] == "merged"
        fields = {k: folded.get(k) for k in ("dedup_outcome", "dedup_match")}
        assert all(fields.values()), fields
        # …and the canonical text is NOT rewritten (D12/O4).
        assert sdk._get_point(first_id)["content"] == CLAIM
        # …and the caller is told how to get a separate claim.
        assert any(n.get("code") == "dedup_folded"
                   for n in folded.get("advisories") or []), folded

        bypass = sdk.create_entity(
            type="point", name=PARAPHRASE, props={"dedup": False})
        assert bypass["node"]["id"] != first_id, (
            "dedup=False must mint a distinct claim: " + repr(bypass))
    finally:
        sdk.close()


def test_two_source_assessments_with_one_rationale_stay_distinct(sdk_factory):
    """`assessment` is a JOURNAL kind: an equal rationale never folds two rows.

    ⛔ The #15700 review's second P1. An assessment's identity is the measurement
    (targetSource, assessor, instant), NOT its free-text rationale, so folding on
    matching prose deletes an assessment and REWRITES the survivor's
    `targetSource`/`score`/`assessorReputation`/`createdAt` from a second
    caller's props. That breaks three documented invariants at once (latest-wins
    per (url, assessor); reputation snapshotted at write time; the outdated sweep
    excluding the right row), so the assertion is the full row set per source —
    not merely that two ids exist.
    """
    sdk = sdk_factory()
    try:
        shared_rationale = "primary filing, domain-authoritative"
        first = sdk.manage_source_trust(
            "https://u1.test/doc", score=0.8, assessor="assessor-a",
            rationale=shared_rationale)
        second = sdk.manage_source_trust(
            "https://u2.test/doc", score=0.1, assessor="assessor-b",
            rationale=shared_rationale)
        assert first.get("folded_into") is None
        assert second.get("folded_into") is None, (
            "an assessment of a DIFFERENT source folded onto the first: "
            + repr(second))

        rows = sdk._get_proj().g._query(
            "MATCH (p:Point {pointKind:'assessment'}) "
            "RETURN p.id, p.targetSource, p.assessor, p.score, p.createdAt"
        ).result_set
        by_source = {r[1]: r for r in rows if r[1] in
                     ("https://u1.test/doc", "https://u2.test/doc")}
        assert len(rows) == 2, f"two assessments became one: {rows!r}"
        assert by_source["https://u1.test/doc"][2] == "assessor-a"
        assert by_source["https://u1.test/doc"][3] == 0.8
        assert by_source["https://u2.test/doc"][2] == "assessor-b"
        assert by_source["https://u2.test/doc"][3] == 0.1
        # …and each keeps its OWN write instant (never rewritten onto a survivor).
        assert by_source["https://u1.test/doc"][4]
        assert by_source["https://u2.test/doc"][4]
    finally:
        sdk.close()


def test_an_authored_value_revision_is_stored_new_with_a_possible_update(sdk_factory):
    """An authored value change never retires the live belief on a dedup guess.

    The extraction lane may SUPERSEDE (that is what UPDATE is for); the authored
    door stores the revision as a NEW claim and points at the supersede remedy,
    because an 800 ms adjudicator guess must not silently retire an authored
    belief.
    """
    sdk = sdk_factory()
    try:
        first = sdk.create_entity(type="point", name=CLAIM)
        revision = sdk.create_entity(
            type="point", name="Our cash buffer is 75,000 pounds and is "
                               "committed to the March payments.")
        assert revision["node"]["id"] != first["node"]["id"], (
            "a changed number must not fold: " + repr(revision))
        assert any(n.get("code") == "possible_update"
                   for n in revision.get("advisories") or []), revision
    finally:
        sdk.close()


def test_an_authored_point_claim_parity_is_the_service_answer():
    """The authored and extraction modes agree on the DECISION, and differ only
    where a ruling says they must.

    ⛔ This is the "single engine, no divergent rules" indicator in one
    assertion: the same pair, resolved in both modes, must reach the same fold
    verdict for a paraphrase and the same non-fold for a rival. The ONE
    designed difference is the value revision (SUPERSEDE vs NEW+advisory),
    asserted in its own test above.
    """
    a = "We currently hold 18 restaurant accounts, so we need 22 more."
    b = "We hold eighteen today, so twenty-two are outstanding."
    for mode in (CallerMode.EXTRACTION, CallerMode.AUTHORED):
        d = resolve_claim({"content": b}, [_prior(a)], mode=mode)
        assert d.outcome in svc.FOLD_OUTCOMES, mode

    rival_a = "ColdPath Logistics supplies NordicFreight."
    rival_b = "NordicFreight supplies ColdPath Logistics."
    for mode in (CallerMode.EXTRACTION, CallerMode.AUTHORED):
        d = resolve_claim({"content": rival_b}, [_prior(rival_a)], mode=mode)
        assert d.outcome is DedupOutcome.NEW, mode


#: Rung 3a's lexical band admits these two pairs (a bare overlap ratio does),
#: and NEITHER is one claim: the first ABSORBS a time bound the general wording
#: does not carry, the second is the same words in a different binding. #5329 is
#: the capture lane's tracked residual for the first; the authored lane may not
#: spend it, because a fold there silently retires what the caller wrote.
BAND_ONLY_PAIRS = (
    ("the expansion is funded through next spring", "the expansion is funded"),
    ("vector embedding cache invalidation strategy",
     "cache strategy invalidation vector embedding"),
)


@pytest.mark.parametrize("prior_text,candidate", BAND_ONLY_PAIRS)
def test_an_authored_band_only_match_is_not_a_fold(prior_text, candidate):
    """The authored lane folds on the HIGH-CONFIDENCE arm, not on the band.

    ⛔ The property: a fold retires the caller's own claim, so the authored door
    may only take it when the pair clears ``value_anchored_paraphrase`` — the arm
    that carries the refusals #15700 added after measuring them (a single-slot
    substitution, a pure reorder, an anchor permutation). A pair the band admits
    and that arm refuses is two claims: it MINTS, and the caller keeps both.

    The capture lane is deliberately unchanged and asserted here in the same
    test: the band IS its long-standing answer, so a change that also narrowed
    capture would be visible as a failure of the second assertion rather than
    sliding in unnoticed.
    """
    authored = resolve_claim(
        {"content": candidate}, [_prior(prior_text)], mode=CallerMode.AUTHORED)
    assert authored.outcome is DedupOutcome.NEW, (
        "an authored band-only match must mint, not fold: " + repr(authored))
    assert authored.outcome not in svc.FOLD_OUTCOMES, authored

    capture = resolve_claim(
        {"content": candidate}, [_prior(prior_text)],
        mode=CallerMode.EXTRACTION)
    assert capture.outcome in svc.FOLD_OUTCOMES, (
        "the capture lane's band must not have moved: " + repr(capture))


def test_the_authored_door_mints_a_second_claim_when_only_the_band_matches(
        sdk_factory):
    """End to end at the door: the general claim is NOT absorbed.

    The prior carries a time bound the second write does not. Folding would
    leave one claim and no trace of the difference, so the second write mints
    its own Point and reports no ``folded_into``.
    """
    sdk = sdk_factory()
    try:
        specific = sdk.create_entity(
            type="point", name="the expansion is funded through next spring")
        specific_id = specific["node"]["id"]
        general = sdk.create_entity(type="point", name="the expansion is funded")
        assert general["node"]["id"] != specific_id, (
            "a general claim folded onto the specific one it does not "
            "contradict but does not restate: " + repr(general))
        assert general.get("folded_into") is None, general
        assert general["identity"]["outcome"] != "merged", general
        assert sdk._get_point(specific_id)["content"] == (
            "the expansion is funded through next spring")
    finally:
        sdk.close()


# ── the capture NOOP loop: a fold ALWAYS keeps its witness ─────────────────

def _fold_only_extraction(noops):
    """A stub ``extract_session_v2`` producing NOOP folds, no payload claims."""
    def _fake(model, conversation, **kw):
        return {
            "payload": {"points": [], "entities": [], "events": [],
                        "operators": [], "supersessions": []},
            "noops": list(noops), "errors": [], "warnings": [],
            "minted_kinds": [], "chain_notes": [], "link_before_create": [],
            "supersessions": [], "story_arc": "", "search": {}, "stats": {},
        }

    return _fake


def test_a_capture_fold_onto_an_eventid_less_authored_prior_keeps_its_witness(
        tmp_path, monkeypatch):
    """⛔ #15700 review P1 — the LAST silent-loss refusal, `eventId`.

    A prior minted by the AUTHORED door (commit/mine/m2) carries Sources and no
    `eventId`. The capture NOOP loop gated the source attach on `not row[1]`
    (`n.eventId`), so a capture folding onto such a prior dropped the new
    document's provenance — the witness loss #15700 exists to remove, still
    reachable after the `pt_` and `reason` gates were deleted.

    Drives the REAL capture lane (not the service directly, which is why the
    previous round's tests could not see it), then rebuilds the graph: the
    attach rides the journaled writer (#7704), so live and replay must agree.
    """
    from tortoise.batch_normalise import ATTACH_SOURCE
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "t.db"),
        event_log_path=str(events / "events.jsonl"),
        namespace=f"test_suite_{os.urandom(4).hex()}")
    try:
        g = sdk._get_proj().g
        content = ("the reconciliation job runs at 02:00 against the "
                   "reporting replica")
        prior = sdk._create_point("statement", content,
                                  session_id="prior-session")
        # PRECONDITION: this is the shape the removed gate refused — an authored
        # prior with content and NO capture `eventId`.
        rows = g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.content, n.eventId",
            params={"id": prior["id"]}).result_set
        assert rows and rows[0][0] == content, rows
        assert rows[0][1] in (None, ""), (
            "precondition: the prior must carry no capture eventId "
            f"(it has {rows[0][1]!r}) — otherwise this test cannot see the gate")

        import tortoise.extractor_v2 as ev2
        monkeypatch.setattr(ev2, "extract_session_v2", _fold_only_extraction([
            {"point_id": prior["id"], "reason": "identical", "overlap": 1.0,
             "evidence": "exact"}]))
        res = sdk._capture_session([{"role": "user", "content": "hello"}])
        assert res["ok"] is True, res
        assert res["sources_attached"] == 1, (
            "the fold onto an eventId-less authored prior attached no source: "
            f"{res}")
        assert any("gained a NEW source" in w for w in res["warnings"]), res
        assert not any("not surfaced" in w for w in res["warnings"]), (
            "the receipt still reports the fold as deferred: "
            f"{res['warnings']}")
        assert res["points"] and \
            res["points"][0]["identity_outcome"]["outcome"] == ATTACH_SOURCE, res

        pair_query = (
            "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source) "
            "RETURN s.url")
        live = {str(r[0]) for r in g.ro_query(
            pair_query, params={"pid": prior["id"]}).result_set}
        assert live, "the capture's Source was not linked to the prior"

        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        replayed = {str(r[0]) for r in g.ro_query(
            pair_query, params={"pid": prior["id"]}).result_set}
        assert replayed == live, (
            "the source link did not replay — live and rebuild disagree: "
            f"{live} -> {replayed}")
    finally:
        sdk.close()


# ── Rung 0: the document fingerprint fast-path ─────────────────────────────

def test_the_document_fingerprint_is_version_aware_and_the_fast_path_attaches(
        sdk_factory):
    """Identical bytes skip re-extraction and attach a NEW location's Source;
    a different extractor version or pack set does NOT match.

    ⛔ The negative half is the point of "version-aware": a fingerprint over the
    bytes alone would short-circuit a re-extraction a changed extractor or pack
    set makes necessary — the stale-cache failure the design warns about.
    """
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        first = svc.compute_extraction_fingerprint(
            "doc bytes", extractor_version="v2", packs_hash="p1")
        assert first != svc.compute_extraction_fingerprint(
            "doc bytes", extractor_version="v3", packs_hash="p1")
        assert first != svc.compute_extraction_fingerprint(
            "doc bytes", extractor_version="v2", packs_hash="p2")

        assert svc.check_document_fingerprint(g, first) is None

        point = sdk.create_entity(type="point", name=CLAIM)
        point_id = point["node"]["id"]
        # Materialise the source the capture lane would have written, then stamp
        # the fingerprint on it and link it to the claim it produced.
        g._query("MERGE (s:Source {url:$url})",
                params={"url": "session:doc-03"})
        g._query("MATCH (s:Source {url:$url}), (p:Point {id:$pid}) "
                "MERGE (p)-[:extractedFrom]->(s)",
                params={"url": "session:doc-03", "pid": point_id})
        svc.record_document_fingerprint(g, "session:doc-03", first)

        hit = svc.check_document_fingerprint(g, first)
        assert hit is not None and point_id in hit["point_ids"], hit

        applied = svc.apply_document_fingerprint_hit(
            hit, new_source_key="session:doc-06",
            link_source=lambda pid, src: g._query(
                "MATCH (s:Source {url:$url}) MERGE (s0:Source {url:$url}) "
                "WITH s0 MATCH (p:Point {id:$pid}) "
                "MERGE (p)-[:extractedFrom]->(s0)",
                params={"url": src, "pid": pid}))
        assert applied["outcome"] == DedupOutcome.ATTACH_SOURCE.value
        assert applied["sources_attached"] == [point_id]
        assert svc.check_document_fingerprint(g, first)["fingerprint"] == first
    finally:
        sdk.close()


def test_identical_bytes_at_a_new_location_skip_the_extraction_entirely(
        sdk_factory, monkeypatch):
    """The indicator, end to end: +0 claims, +0 extraction calls, +1 Source.

    ⛔ What the service test above cannot show and the receipt cannot either:
    what the CAPTURE LANE does with a fingerprint hit. The extractor is WRAPPED
    and called through, so "no LLM re-extraction" is counted rather than
    asserted, and the graph is read back so "+0 claims" is counted too. The
    extractor itself is the `TORTOISE_SESSION_LLM_MOCK` seam (#1350), which is
    what every keyless lane drives — no network, no key.

    Opt-in (`document_fingerprint=True`) because the fast path replaces the
    extractor's per-capture receipt (money abstention, §4.7 notices): those are
    produced BY an extractor pass, and the re-capture parity contract is pinned
    by `test_capture_session.py`. A caller that wants the skip asks for it.
    """
    import tortoise.extractor_v2 as ev2

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    calls: list[int] = []
    real_extract = ev2.extract_session_v2

    def _counting_extract(*args, **kwargs):
        calls.append(1)
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(ev2, "extract_session_v2", _counting_extract)

    sdk = sdk_factory()
    try:
        conversation = [{"role": "user", "content": "we reconcile nightly"}]
        first = sdk._capture_session(conversation, document_fingerprint=True)
        assert first["ok"] is True, first
        # CLAIM count only: the capture also mints a per-session TURN point
        # (`session_<id>_t<n>`) for the new session, which is the session's
        # memory layer and not a claim — counting it would read "one new Point"
        # on a run that minted no claim at all.
        _claim_count = ("MATCH (n:Point) WHERE n.id STARTS WITH 'pt_' "
                        "RETURN count(n)")
        points_after_first = sdk._get_proj().g.ro_query(
            _claim_count).result_set[0][0]

        second = sdk._capture_session(conversation, document_fingerprint=True)
        assert second["ok"] is True, second
        points_after_second = sdk._get_proj().g.ro_query(
            _claim_count).result_set[0][0]

        assert len(calls) == 1, (
            f"the second identical capture re-ran the extractor ({len(calls)} "
            "calls) — Rung 0 must not call it at all")
        assert points_after_second == points_after_first > 0, (
            "an identical re-ingest must mint no Point: "
            f"{points_after_first} -> {points_after_second}")
        # …and the new location's provenance is ATTACHED to the surviving claim.
        urls = {str(row[0]) for row in sdk._get_proj().g.ro_query(
            "MATCH (:Point)-[:extractedFrom]->(s:Source) RETURN s.url"
        ).result_set}
        assert len(urls) >= 2, (
            f"the re-ingest's Source was not attached to the surviving claim: {urls}")
        assert second["points"], second
        assert second["points"][0]["dedup"] == "content_hash_hit", second["points"]
    finally:
        sdk.close()


# ── Rung 1 concurrency: the check-then-create window is serialized ─────────

def test_the_capture_paths_fingerprint_is_invalidated_by_a_prompt_or_pack_change(
        sdk_factory, monkeypatch):
    """⛔ #15700 review P2 — the Rung 0 version inputs must be COMPUTED.

    The capture lane passed `extractor_version=os.environ.get(
    "TORTOISE_EXTRACT_MODEL") or "v2"` (a model-SELECTION var, unset by default)
    and `packs_hash=_v2_fingerprint_packs_hash(master)` with `master=None`, so its
    fingerprint degenerated to `sha256("1" ␀ "v2" ␀ "" ␀ bytes)`: bytes-only, the
    stale-cache defect the design warns about.

    Pitched at BEHAVIOUR, not arithmetic: the capture lane runs, then an identical
    re-capture must skip the extractor; a pack change and a prompt/contract change
    must each invalidate that fingerprint and re-extract. Each leg changes exactly
    one version input, so no leg can pass by changing the bytes.
    """
    import tortoise.extractor_v2 as ev2
    from tortoise import sdk as sdk_module

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    real_master = ev2.build_master_list()
    state = {"master": real_master}
    monkeypatch.setattr(ev2, "build_master_list",
                        lambda _sdk=None: state["master"])

    calls: list[int] = []

    def _counting_extract(*args, **kwargs):
        calls.append(1)
        return {
            "payload": {"points": [{
                "id": "pt_fp_probe",
                "content": "we reconcile against the reporting replica",
                "pointKind": "statement", "about_entities": [],
                "search_keys": [], "quote": ""}],
                "entities": [], "events": [], "operators": [],
                "supersessions": []},
            "noops": [], "errors": [], "warnings": [],
            "minted_kinds": [], "chain_notes": [], "link_before_create": [],
            "supersessions": [], "story_arc": "", "search": {}, "stats": {},
        }

    monkeypatch.setattr(ev2, "extract_session_v2", _counting_extract)
    sdk = sdk_factory()
    try:
        conversation = [{"role": "user", "content": "we reconcile nightly"}]
        sdk._capture_session(conversation, document_fingerprint=True)
        assert len(calls) == 1, calls

        # Unchanged bytes + unchanged prompt + unchanged packs → Rung 0 hit.
        sdk._capture_session(conversation, document_fingerprint=True)
        assert len(calls) == 1, (
            "an identical re-capture re-ran the extractor — the fingerprint is "
            f"not being stamped/read ({len(calls)} calls)")

        # A PACK change invalidates the fingerprint.
        mutated = dict(real_master)
        mutated["__fingerprint_probe__"] = "pack-set-b"
        state["master"] = mutated
        sdk._capture_session(conversation, document_fingerprint=True)
        assert len(calls) == 2, (
            "a changed pack set kept the fingerprint — packs_hash is empty: "
            f"{len(calls)} calls")

        # A PROMPT/CONTRACT change invalidates it too (the packs are restored, so
        # the prompt is the only changed input).
        state["master"] = real_master
        monkeypatch.setattr(ev2, "S1_TMPL", ev2.S1_TMPL + "\n# prompt bump")
        sdk_module._v2_extractor_prompt_digest.cache_clear()
        sdk._capture_session(conversation, document_fingerprint=True)
        assert len(calls) == 3, (
            "an extractor prompt change kept the fingerprint — the version "
            f"token is constant: {len(calls)} calls")
    finally:
        sdk.close()
        sdk_module._v2_extractor_prompt_digest.cache_clear()


def test_create_point_enters_the_claim_write_lock(sdk_factory, monkeypatch):
    """⛔ #15700 review P3 — the lock must be WIRED, not merely exported.

    `claim_write_lock` closed #9879's check-then-create window, but a lock that
    `_create_point` never enters is an inert enforcer: the unit test above pins
    the lock's own semantics and would stay green if the `with` block in
    `sdk._create_point` were deleted. So this spies on the service's lock and
    asserts the PUBLIC create door actually acquires it, on the claim's identity.
    """
    seen: list[tuple[str, tuple[tuple[str, tuple[str, ...]], ...]]] = []
    real = svc.claim_write_locks_scoped

    def _spy(graph_key: str = "", scopes=()):
        seen.append((graph_key, tuple(
            (kind, tuple(ids)) for kind, ids in scopes)))
        return real(graph_key, scopes)

    monkeypatch.setattr(svc, "claim_write_locks_scoped", _spy)
    sdk = sdk_factory()
    try:
        content = "the claim write lock is wired into the create door"
        sdk.create_entity(type="point", name=content)
        assert seen, (
            "the create door never entered dedup_service.claim_write_locks_scoped "
            "— the #9879 check-then-create window is open")
        identity_calls = [
            scope for _graph, scopes in seen for scope in scopes
            if scope[0] == "statement"]
        assert identity_calls, seen
        assert all(scope[1] for scope in identity_calls), (
            f"the lock was acquired with no claim identity: {seen}")
    finally:
        sdk.close()
def test_the_claim_write_lock_serializes_one_identity_without_blocking_others():
    """#9879: two writers on one claim must not both create.

    The lock is process-local and striped; what is pinned here is that the SAME
    identity serializes and DIFFERENT identities do not, which is the property
    the write door relies on (a global lock would serialize the whole capture).

    ⛔ THE KEYS ARE CHOSEN SO NO TWO SHARE A STRIPE (#15700 review P3).
    `claim_write_lock` maps the key to `hash(key) % 1024`, so eight arbitrary
    keys collide with probability ~3% per run — and on a collision one worker
    blocks forever on the held stripe while the holder waits on `join(2.0)`, so
    the row flaked on a property the striped implementation does not provide.
    Searching for keys with DISTINCT stripes makes the "different identities are
    not blocked" probe test exactly that, deterministically.
    """
    import threading

    order: list[str] = []
    entered = threading.Event()

    def hold_same() -> None:
        with svc.claim_write_lock("g", "statement", "h1"):
            order.append("first-in")
            entered.set()
            threading.Event().wait(0.15)
            order.append("first-out")

    worker = threading.Thread(target=hold_same)
    worker.start()
    assert entered.wait(2.0)
    with svc.claim_write_lock("g", "statement", "h1"):
        order.append("second-in")
    worker.join(2.0)

    assert order == ["first-in", "first-out", "second-in"], order

    # A DIFFERENT identity on a DIFFERENT stripe is never blocked by a held
    # stripe: acquire many while one is held, which would deadlock or time out
    # under a single global lock.
    held = svc.claim_write_lock("g", "statement", "held")
    held_stripe = hash("g\x00statement\x00held") % 1024

    def _stripe(key: str) -> int:
        return hash(f"g\x00statement\x00{key}") % 1024

    keys: list[str] = []
    used: set[int] = {held_stripe}
    n = 0
    while len(keys) < 8 and n < 100_000:
        cand = f"k{n}"
        stripe = _stripe(cand)
        if stripe not in used:
            used.add(stripe)
            keys.append(cand)
        n += 1
    assert len(keys) == 8, (
        "could not find 8 distinct stripes — the mod-1024 mapping changed; "
        "re-read claim_write_lock before weakening this probe")

    acquired: list[str] = []

    def other(key: str) -> None:
        with svc.claim_write_lock("g", "statement", key):
            acquired.append(key)

    with held:
        threads = [threading.Thread(target=other, args=(k,)) for k in keys]
        for t in threads:
            t.start()
        for t in threads:
            t.join(2.0)
    assert len(acquired) == 8, acquired




def test_rung0_second_fingerprint_hit_preserves_all_prior_sources_across_rebuild(
    tmp_path, monkeypatch
):
    """P2 regression (#15934 review): a second Rung-0 hit (A -> B -> C) must read
    each surviving point's own extractedFrom edges rather than the fingerprint's
    source set, so B is never dropped from extractedFromAll or lost on rebuild_all."""
    import os

    import tortoise.extractor_v2 as ev2
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    calls: list[int] = []

    def _counting_extract(*args, **kwargs):
        calls.append(1)
        return {
            "payload": {
                "points": [{
                    "id": "pt_fp_3doc",
                    "content": "our Q4 target is 40 restaurant accounts by December",
                    "pointKind": "statement",
                    "about_entities": [],
                    "search_keys": [],
                    "quote": "",
                }],
                "entities": [],
                "events": [],
                "operators": [],
                "supersessions": [],
            },
            "noops": [],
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

    monkeypatch.setattr(ev2, "extract_session_v2", _counting_extract)
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "t.db"),
        event_log_path=str(events / "events.jsonl"),
        namespace=f"test_suite_{os.urandom(4).hex()}")
    try:
        conversation = [{"role": "user", "content": "Q4 target is 40 restaurant accounts"}]
        r1 = sdk._capture_session(conversation, document_fingerprint=True)
        r2 = sdk._capture_session(conversation, document_fingerprint=True)
        r3 = sdk._capture_session(conversation, document_fingerprint=True)
        assert len(calls) == 1, f"expected 1 extraction + 2 Rung-0 hits, got {len(calls)}"

        expected_sources = {
            f"session:{r1['session_id']}",
            f"session:{r2['session_id']}",
            f"session:{r3['session_id']}",
        }
        pid = r1["points"][0]["id"]

        live_edges = {
            r[0]
            for r in sdk._get_proj().g.ro_query(
                "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source) RETURN s.url",
                params={"pid": pid},
            ).result_set
        }
        assert expected_sources.issubset(live_edges), (expected_sources, live_edges)

        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        rebuilt_edges = {
            r[0]
            for r in sdk._get_proj().g.ro_query(
                "MATCH (p:Point {id:$pid})-[:extractedFrom]->(s:Source) RETURN s.url",
                params={"pid": pid},
            ).result_set
        }
        assert expected_sources.issubset(rebuilt_edges), (expected_sources, rebuilt_edges)
    finally:
        sdk.close()


def test_authored_write_folds_onto_existing_point_via_stored_alias(sdk_factory):
    """P2 regression (#15934 review): _claim_candidate_rows reads n.aliases and passes
    prior_aliases into retrieve_claim_candidates + resolve_claim so re-writing a wording
    a user previously merged away folds onto the survivor instead of re-minting."""
    sdk = sdk_factory()
    try:
        p = sdk.create_entity(
            type="point",
            name="We cap API retry backoff at 30 seconds",
            pointKind="statement",
        )
        pid = p["node"]["id"]
        merged_away = "Retry ceiling for external requests stays under half a minute"
        sdk.update_knowledge(pid, aliases=[merged_away])

        res = sdk.create_entity(
            type="point",
            name=merged_away,
            pointKind="statement",
        )
        assert res["node"]["id"] == pid, f"expected alias fold onto {pid}, got {res}"
        assert res.get("folded_into") == pid, res
    finally:
        sdk.close()


@pytest.mark.parametrize("spelling", ["1", "on", "true", "yes"])
def test_env_flag_enables_rung0_document_fingerprint_when_arg_omitted(
        sdk_factory, monkeypatch, spelling):
    """P2 regression (#15934 review): TORTOISE_DOCUMENT_FINGERPRINT arms Rung 0 on
    _extract_session_v2 when callers (like hosted_api) do not pass document_fingerprint.

    Parameterised over the DECLARED truthy vocabulary (#4097), not just `1`: the
    read was an ad-hoc `in ("1", "true", "yes")` — a third vocabulary (V3: no `on`),
    which reddened `tests/test_env_truthy.py` on main and made the
    operator-documented `=on` silently inert on this one knob. It now goes through
    `tortoise.env_truthy.is_truthy`, so every documented spelling must arm it.
    """
    import tortoise.extractor_v2 as ev2

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_DOCUMENT_FINGERPRINT", spelling)
    calls: list[int] = []

    def _counting_extract(*args, **kwargs):
        calls.append(1)
        return {
            "payload": {
                "points": [{
                    "id": "pt_fp_env",
                    "content": "env opt-in document fingerprint test claim",
                    "pointKind": "statement",
                    "about_entities": [],
                    "search_keys": [],
                    "quote": "",
                }],
                "entities": [],
                "events": [],
                "operators": [],
                "supersessions": [],
            },
            "noops": [], "errors": [], "warnings": [],
            "minted_kinds": [], "chain_notes": [], "link_before_create": [],
            "supersessions": [], "story_arc": "", "search": {}, "stats": {},
        }

    monkeypatch.setattr(ev2, "extract_session_v2", _counting_extract)
    sdk = sdk_factory()
    try:
        conv = [{"role": "user", "content": "env opt-in document fingerprint test claim"}]
        # Pass document_fingerprint=None (default hosted path)
        sdk._capture_session(conv, document_fingerprint=None)
        sdk._capture_session(conv, document_fingerprint=None)
        assert len(calls) == 1, f"expected env opt-in Rung-0 hit (1 call), got {len(calls)}"
    finally:
        sdk.close()
