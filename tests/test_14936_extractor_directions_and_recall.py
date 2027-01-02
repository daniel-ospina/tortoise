"""Coarse behavioural tests for #14936/#14910 direction fixes, document recall, and NLI seams."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import domain_loader, llm_choice, s2_decision_seam
from tortoise import extractor_v2 as v2
from tortoise.pack_registry import PackRegistry, default_packs_dir
from tortoise.relation_guards import (
    ABSTAIN,
    ORIENTATION_REVERSED,
    RULE_ORIENTATION,
    orient_declared_pair,
)
from tortoise.relation_write import (
    _managed_by_orientation,
    apply_relation_edges,
    plan_relation_edges,
)


class _RecordingWriter:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def link_entities(self, predicate, src, dst, **kw):
        self.calls.append((predicate, src, dst, kw))
        return {"ok": True}

    def _create_edge(self, predicate, src, dst, **kw):
        self.calls.append((predicate, src, dst, kw))
        return {"created": True}


class _CapturingExtractorModel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str, *, max_tokens: int | None = None, **kwargs) -> str:
        self.calls.append((system, user))
        return json.dumps({
            "entities": [{"name": "Beacon Logistics", "kind": "product-strategy:customer",
                          "lifecycle": "created", "note": "two-year service contract"}],
            "events": [],
            "points": [],
            "operators": [],
            "relations": [],
            "chain_notes": [],
            "link_before_create": [],
        })


class _ScriptedConfirmModel:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.prompts: list[tuple[str, str]] = []

    def complete(self, system: str, user: str, **kwargs) -> str:
        self.prompts.append((system, user))
        return self.reply


def test_managed_by_orientation_in_write_path_preserves_relation_guards_abstain():
    """Write path enforces ONTOLOGY §3.6 (`Entity -> Subject`) for `managedBy` (case-
    insensitively across subject/predicate spellings) while keeping `relation_guards`
    abstaining (#14304), leaving Subject<->Subject and catch-all/unresolved ends unflipped.
    """
    # Shipped packs now declare `managedBy` with `Subject` on the target side
    # (`#17858` / `test_relation_orientation_14304.py`), so `orient_declared_pair`
    # reverses `Subject -> Object` while `authoredBy` still abstains.
    assert (
        orient_declared_pair("managedBy", "core:naturalPerson", "object").outcome
        == ORIENTATION_REVERSED
    )
    assert orient_declared_pair("authoredBy", "core:naturalPerson", "object").outcome == ABSTAIN

    writer = _RecordingWriter()
    warnings: list[str] = []
    index = {
        "Priya": [("subj-priya", "core:naturalPerson")],
        "Sam": [("subj-sam", "core:NaturalPerson")],
        "Lead": [("subj-lead", "core:role")],
        "Northwind account": [("obj-northwind", "product-strategy:product")],
        "Platform team": [("subj-team", "core:Team")],
        "Catchall node": [("obj-other", "core:other")],
        "Unclassified node": [("obj-unclass", "unclassified")],
    }
    res = apply_relation_edges(
        writer,
        [
            {"src": "Priya", "dst": "Northwind account", "predicate": "managedBy"},
            {"src": "Sam", "dst": "Northwind account", "predicate": "managedBy"},
            {"src": "Sam", "dst": "Northwind account", "predicate": "ownedBy"},
            {"src": "Lead", "dst": "Platform team", "predicate": "managedBy"},
            {"src": "Priya", "dst": "Platform team", "predicate": "ownedBy"},
            {"src": "Priya", "dst": "Catchall node", "predicate": "managedBy"},
            {"src": "Priya", "dst": "Catchall node", "predicate": "ownedBy"},
            {"src": "Priya", "dst": "Unclassified node", "predicate": "managedBy"},
            {"src": "Priya", "dst": "Unclassified node", "predicate": "ownedBy"},
        ],
        index,
        warn=warnings.append,
    )
    assert [c[:3] for c in writer.calls] == [
        ("managedBy", "obj-northwind", "subj-priya"),
        ("managedBy", "obj-northwind", "subj-sam"),
        ("ownedBy", "obj-northwind", "subj-sam"),
        ("managedBy", "subj-lead", "subj-team"),
        ("ownedBy", "subj-priya", "subj-team"),
        ("managedBy", "subj-priya", "obj-other"),
        ("ownedBy", "subj-priya", "obj-other"),
        ("managedBy", "subj-priya", "obj-unclass"),
        ("ownedBy", "subj-priya", "obj-unclass"),
    ]
    assert res["reoriented"] == 3
    assert len(warnings) == 3
    assert res["edges"][0]["orientation"]["rule"] == RULE_ORIENTATION
    # Canonical `core:naturalPerson` matches the shipped-pack declaration;
    # mixed-case `core:NaturalPerson` falls through to the ONTOLOGY §3.6 leg.
    assert res["edges"][0]["orientation"]["evidence"] == "declared-endpoint-label"
    assert res["edges"][1]["orientation"]["evidence"] == "ontology-3.6-managedBy"
    assert res["edges"][2]["orientation"]["evidence"] == "ontology-3.6-ownedBy"
    for idx_edge in (3, 4, 5, 6, 7, 8):
        assert res["edges"][idx_edge]["orientation"] is None

    # Already-correct Entity -> Subject stays untouched
    edges, drops = plan_relation_edges(
        [{"src": "Northwind account", "dst": "Priya", "predicate": "managedBy"}],
        index,
    )
    assert drops == []
    assert [(e.src_id, e.dst_id, e.orientation) for e in edges] == [
        ("obj-northwind", "subj-priya", None)
    ]

    # Snake/casefold predicate variants abstain on Subject<->Subject and catch-all ends too
    var_warnings: list[str] = []
    var_res = apply_relation_edges(
        writer,
        [
            {"src": "Priya", "dst": "Platform team", "predicate": "owned_by"},
            {"src": "Priya", "dst": "Catchall node", "predicate": "ownedby"},
            {"src": "Priya", "dst": "Platform team", "predicate": "managed_by"},
        ],
        index,
        warn=var_warnings.append,
    )
    assert var_res["edges"] == [] and len(var_res["drops"]) == 3
    assert var_res["reoriented"] == 0
    assert not any("re-oriented" in w for w in var_warnings)
    assert _managed_by_orientation("managed_by", "core:NaturalPerson", "product-strategy:customer")["evidence"] == "ontology-3.6-managedBy"
    assert _managed_by_orientation("owned_by", "core:NaturalPerson", "core:Team", allow_owned=True) is None
    assert _managed_by_orientation("ownedby", "core:NaturalPerson", "core:other", allow_owned=True) is None


def test_assemble_and_write_path_orient_ownership_and_preserve_access_over_containment_dedup():
    """`_assemble_relations` -> `plan_relation_edges` enforces
    Entity->Subject on `ownedBy`/`managedBy`, collapses reversed generic `hasPart` onto a
    single pack containment verb (`partOfSprint`) preserving semantics in either order, and
    never inverts or folds non-containment `hasPart(semantics='access', qualifier='read')`.
    """
    entities = [
        {"name": "Priya", "kind": "core:NaturalPerson"},
        {"name": "Northwind account", "kind": "product-strategy:product"},
        {"name": "On-call rotation", "kind": "core:workflow"},
        {"name": "Platform team", "kind": "core:Team"},
        {"name": "Engineering Lead", "kind": "core:role"},
        {"name": "Iteration 7", "kind": "pm:sprint"},
        {"name": "billing-sync task", "kind": "pm:card"},
        {"name": "Duplicate Node", "kind": "core:organization"},
        {"name": "Duplicate Node", "kind": "product-strategy:product"},
    ]
    index = {
        "Priya": [("subj-priya", "core:NaturalPerson")],
        "Northwind account": [("obj-northwind", "product-strategy:product")],
        "On-call rotation": [("obj-oncall", "core:workflow")],
        "Platform team": [("subj-team", "core:Team")],
        "Engineering Lead": [("subj-lead", "core:role")],
        "Iteration 7": [("iter-7", "pm:sprint")],
        "billing-sync task": [("task-billing", "pm:card")],
        "Duplicate Node": [("org-dup", "core:organization"), ("prod-dup", "product-strategy:product")],
    }

    for rels in (
        [
            {"src": "Priya", "dst": "Northwind account", "predicate": "ownedBy"},
            {"src": "Priya", "dst": "On-call rotation", "predicate": "managedBy"},
            {"src": "Engineering Lead", "dst": "Platform team", "predicate": "managedBy"},
            {"src": "billing-sync task", "dst": "Iteration 7", "predicate": "hasPart"},
            {"src": "Iteration 7", "dst": "billing-sync task", "predicate": "partOfSprint", "semantics": "hasPart"},
            {"src": "Duplicate Node", "dst": "Northwind account", "predicate": "ownedBy"},
            {"src": "billing-sync task", "dst": "Iteration 7", "predicate": "hasPart",
             "semantics": "access", "qualifier": "read"},
        ],
        [
            {"src": "Priya", "dst": "Northwind account", "predicate": "ownedBy"},
            {"src": "Priya", "dst": "On-call rotation", "predicate": "managedBy"},
            {"src": "Engineering Lead", "dst": "Platform team", "predicate": "managedBy"},
            {"src": "Iteration 7", "dst": "billing-sync task", "predicate": "partOfSprint", "semantics": "hasPart"},
            {"src": "billing-sync task", "dst": "Iteration 7", "predicate": "hasPart", "semantics": "hasPart"},
            {"src": "Duplicate Node", "dst": "Northwind account", "predicate": "ownedBy"},
            {"src": "billing-sync task", "dst": "Iteration 7", "predicate": "hasPart",
             "semantics": "access", "qualifier": "read"},
        ],
    ):
        warnings: list[str] = []
        kept, dropped = v2._assemble_relations({"relations": rels}, entities, warnings)
        assert dropped == 0, warnings
        assert warnings, "expected orientation warnings for flipped relations"
        simplified = [
            (r["src"], r["predicate"], r["dst"], r.get("qualifier"), r.get("semantics"))
            for r in kept
        ]
        assert ("Northwind account", "ownedBy", "Priya", None, None) in simplified
        assert ("On-call rotation", "managedBy", "Priya", None, None) in simplified
        assert ("Engineering Lead", "managedBy", "Platform team", None, None) in simplified
        assert ("Duplicate Node", "ownedBy", "Northwind account", None, None) in simplified
        assert ("billing-sync task", "hasPart", "Iteration 7", "read", "access") in simplified
        assert simplified.count(("Iteration 7", "partOfSprint", "billing-sync task", None, "hasPart")) == 1
        assert not any(
            r["src"] == "billing-sync task" and r["predicate"] == "hasPart" and "qualifier" not in r
            for r in kept
        )

        edges, plan_drops = plan_relation_edges(kept, index)
        access_edges = [e for e in edges if e.qualifier == "read"]
        assert len(access_edges) == 1, (edges, plan_drops)
        assert access_edges[0].src_id == "task-billing"
        assert access_edges[0].dst_id == "iter-7"
        assert access_edges[0].orientation is None
        assert access_edges[0].predicate != "partOfSprint"
        sprint_edges = [e for e in edges if e.stated_predicate == "partOfSprint"]
        assert [(e.src_id, e.dst_id) for e in sprint_edges] == [("iter-7", "task-billing")]

    # Whitespace-only semantics matches _assemble_relations: re-orients generic hasPart to partOfSprint
    ws_edges, ws_drops = plan_relation_edges(
        [{"src": "billing-sync task", "dst": "Iteration 7", "predicate": "hasPart", "semantics": "   "}],
        index,
    )
    assert ws_drops == [] and len(ws_edges) == 1
    assert (ws_edges[0].label, ws_edges[0].predicate, ws_edges[0].src_id, ws_edges[0].dst_id) == (
        "partOfSprint", "coherence", "iter-7", "task-billing",
    )
    assert ws_edges[0].orientation["evidence"] == "declared-containment-reversed"


def test_document_mode_uses_document_policy_gates_pack_relations_and_preserves_session_prompt(
    tmp_path, monkeypatch,
):
    """Document extraction swaps S1/anti-routine framing for DOCUMENT EXTRACTION POLICY,
    exposes pack-declared relation signatures cleanly respecting `_installed_namespaces`,
    `_PACKS_DIR`, and `documentKinds` exclusion, keeps `core_only` pack-free, and leaves
    `session` prompts unchanged.
    """
    model = _CapturingExtractorModel()
    out = v2.extract_session_v2(
        model,
        [{"role": "user", "content": "Beacon Logistics signed a two-year service contract."}],
        extract_mode="document",
    )
    assert out["errors"] == []
    assert len(model.calls) == 1
    doc_sys, doc_user = model.calls[0]
    assert "DOCUMENT EXCERPT" in doc_sys and "DOCUMENT EXCERPT" in doc_user
    for absent_in_doc in ("ANTI-ROUTINE EXCLUSION", "ANTI-ROUTINE gate", "S1 story", "SOURCE TRANSCRIPT"):
        assert absent_in_doc not in doc_sys, absent_in_doc
    for core_only in (False, True):
        policy = v2._document_extraction_policy(core_only=core_only)
        prompt = v2.render_s2_prompt(
            v2.build_master_list(), core_only=core_only, extract_mode="document"
        )
        policy_in_prompt = prompt.split("DOCUMENT EXTRACTION POLICY", 1)[1].split("\n\n", 1)[0]
        for block in (policy, policy_in_prompt):
            assert ("PACK KINDS" in block) is not core_only
            assert ('"unclassified"' in block) is core_only
            for example in ("programmes", "tranches", "investments", "mandates",
                            "allocation targets", "technical incidents", "buyer segments"):
                assert example not in block.lower()
    assert "DOCUMENT EXTRACTION POLICY" in doc_sys
    assert "PACK RELATIONS" in doc_sys
    for expected_pred in ("partOfSprint", "assignedTo", "funds", "boundedBy", "constrainedBy", "decomposesInto"):
        assert expected_pred in doc_sys

    # Zero documentKinds bare tokens leaked into pack-relation text or master PACK KINDS
    reg = PackRegistry(default_packs_dir())
    reg.load_all()
    doc_bare = {
        k.rsplit(":", 1)[-1].lower()
        for pack in reg.packs.values()
        for k in (pack.document_kinds or [])
    }
    doc_prompt_lower = doc_sys.lower()
    pack_rels_block = v2._pack_relations_text().lower()
    master_part = (
        doc_prompt_lower.split("\nmaster list", 1)[1]
        .split("\npack kinds (", 1)[1]
        .split("\nchains (", 1)[0]
    )
    for bare in sorted(doc_bare):
        assert bare not in pack_rels_block, bare
        assert bare not in master_part, bare

    # Tenant gating via _installed_namespaces restricts PACK RELATIONS (incl. cross-pack endpoints)
    pm_master = v2.build_master_list()
    pm_master["_installed_namespaces"] = ("pm",)
    pm_doc_prompt = v2.render_s2_prompt(pm_master, extract_mode="document")
    pm_rels_section = pm_doc_prompt.split("PACK RELATIONS", 1)[1].split("\n\n", 1)[0]
    assert "partOfSprint" in pm_rels_section
    assert "funds(" not in pm_rels_section

    dev_master = v2.build_master_list()
    dev_master["_installed_namespaces"] = ("dev",)
    dev_doc_prompt = v2.render_s2_prompt(dev_master, extract_mode="document")
    dev_rels_section = dev_doc_prompt.split("PACK RELATIONS", 1)[1].split("\n\n", 1)[0]
    assert "decomposesInto(dev:epic->dev:issue)" in dev_rels_section
    assert "deploysTo(dev:code->core:deployment)" in dev_rels_section
    assert "implements(dev:issue->product-strategy:feature)" not in dev_rels_section

    # Custom pack documentKinds relations are filtered out and _PACKS_DIR override is honored
    custom_dir = tmp_path / "custom_packs" / "acme"
    custom_dir.mkdir(parents=True)
    (custom_dir / "manifest.yaml").write_text(
        "namespace: acme\n"
        "name: Acme\n"
        "version: 0.1.0\n"
        "tier: free\n"
        "description: Test pack\n"
        "ontology:\n"
        "  extends: core\n"
        "  objectKinds:\n"
        "    - widget\n"
        "  documentKinds:\n"
        "    - blueprint\n"
        "  subclassOf:\n"
        "    widget: Object\n"
        "    blueprint: Document\n"
        "  relations:\n"
        "    - predicate: sketchesDoc\n"
        "      fromKind: acme:widget\n"
        "      toKind: acme:blueprint\n"
        "      mechanism: IMPL\n"
        "      extractable: true\n"
        "    - predicate: wiresInto\n"
        "      fromKind: acme:widget\n"
        "      toKind: acme:widget\n"
        "      mechanism: IMPL\n"
        "      extractable: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(domain_loader, "_PACKS_DIR", custom_dir.parent)
    custom_rels = v2._pack_relations_text()
    assert "wiresInto(acme:widget->acme:widget)" in custom_rels
    assert "sketchesDoc" not in custom_rels
    assert "blueprint" not in custom_rels

    # core_only document mode excludes PACK KINDS & PACK RELATIONS while preserving policy
    core_prompt = v2.render_s2_prompt(core_only=True, extract_mode="document")
    assert "PACK RELATIONS" not in core_prompt
    assert "PACK KINDS" not in core_prompt
    assert '"unclassified"' in core_prompt
    assert "DOCUMENT EXTRACTION POLICY" in core_prompt

    # session mode stays cleanly free of document policy & PACK RELATIONS
    session_prompt = v2.render_s2_prompt(extract_mode="session")
    assert "ANTI-ROUTINE EXCLUSION" in session_prompt
    assert "DOCUMENT EXTRACTION POLICY" not in session_prompt
    assert "PACK RELATIONS" not in session_prompt


def test_nli_confirm_enforces_time_update_veto_and_syncs_neutral_criteria():
    """`llm_choice.confirm` vetoes reversed-order replacement (`NEWER: A -> neutral`)
    while honoring legitimate `neutral` / `contradiction` confirm verdicts and keeping
    `s2_decision_seam` criteria and `NLI_PROMPT` version synchronized.
    """
    veto_model = _ScriptedConfirmModel(
        "REASON: Statement A carries the newer state marker.\nNEWER: A\nLABEL: replacement"
    )
    veto_verdict = llm_choice.confirm(
        "A: The target allocation is now 65 percent.\n"
        "B: The target allocation is 55 percent.",
        ["contradiction", "replacement", "entailment", "neutral"],
        "replacement",
        model=veto_model,
    )
    assert veto_verdict == "neutral"

    neutral_model = _ScriptedConfirmModel(
        "REASON: Different currencies/partial tranches are compatible within a total.\n"
        "NEWER: NONE\nLABEL: neutral"
    )
    compat_verdict = llm_choice.confirm(
        "A: The regional operating budget is 800,000 USD.\n"
        "B: Security tooling uses 150,000 EUR from the regional operating budget.",
        ["contradiction", "replacement", "entailment", "neutral"],
        "contradiction",
        model=neutral_model,
    )
    assert compat_verdict == "neutral"
    seen_nli: list[dict] = []

    def _capture_nli_transport(payload: dict) -> dict:
        seen_nli.append(payload)
        qname = next(iter(payload["questions"]))
        return {"answers": {qname: {"type": "choice", "choice": "neutral"}}, "usage": {}}

    chosen, nli_stats = s2_decision_seam.nli_choose(
        [(
            "nli:0",
            "A: The regional operating budget is 800,000 USD.\n"
            "B: Security tooling uses 150,000 EUR from the regional operating budget.",
            ["contradiction", "replacement", "entailment", "neutral"],
        )],
        transport=_capture_nli_transport,
    )
    assert chosen == {"nli:0": "neutral"}
    assert nli_stats["prompt"] == s2_decision_seam.NLI_PROMPT == "nli-v4"
    assert len(seen_nli) == 1
    q_criteria = next(iter(seen_nli[0]["questions"].values()))["criteria"]
    assert q_criteria["contradiction"] and q_criteria["neutral"]


class _TwoStepNliModel:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.systems: list[str] = []

    def complete(self, system: str, user: str, **kwargs) -> str:
        self.systems.append(system)
        return self.replies.pop(0)


def test_rule1_keeps_separate_periods_neutral_but_dated_records_contradict():
    """#17026: Rule 1 keeps independent period-scoped facts neutral (#16427) while
    differently dated editions of a standing record stay `contradiction`.
    """
    for prompt in (llm_choice._SYSTEM_NLI_FAST, llm_choice._SYSTEM_NLI_CONFIRM_REASONED,
                   s2_decision_seam._NLI_CRITERIA["contradiction"],
                   s2_decision_seam._NLI_CRITERIA["neutral"]):
        low = prompt.lower()
        assert "period-scoped facts from separate time periods" in low
        assert "fy2024 vs fy2025 revenue" in low and "q1 vs q2 churn" in low
        assert "dated editions of the same standing record" in low
        assert "not separate" in low and "contradiction" in low
    for replacement in (llm_choice._SYSTEM_NLI_FAST.lower(),
                        s2_decision_seam._NLI_CRITERIA["replacement"].lower()):
        assert "dated editions" in replacement
        assert "distinct impersonal records" in replacement
        assert "never" in replacement
    assert "same-source rule does not apply to differently dated editions" in (
        llm_choice._SYSTEM_NLI_CONFIRM_REASONED.lower())
    assert "differently dated editions of the same standing record are distinct" in (
        s2_decision_seam._NLI_CRITERIA["neutral"].lower())
    cases = [
        ("The 2024 lease says the licence limit is 20.",
         "The 2026 lease says the licence limit is 25."),
        ("The 2024 lease says the office is in Lisbon.",
         "The 2026 lease now says the office is in Porto."),
        ("The 2026 lease now says the office is in Porto.",
         "The 2024 lease says the office is in Lisbon."),
    ]
    for statement_a, statement_b in cases:
        model = _TwoStepNliModel([
            "contradiction",
            "REASON: Two impersonal lease records disagree on one ongoing slot.\n"
            "NEWER: NONE\nKIND: implicit_contradiction\nLABEL: contradiction",
        ])
        got = llm_choice.ask(
            f"A: {statement_a}\nB: {statement_b}",
            list(llm_choice.NLI_OFFERED),
            model=model,
            item_id="nli:0",
        )
        assert got == "contradiction"
        assert model.systems == [
            llm_choice._SYSTEM_NLI_FAST,
            llm_choice._SYSTEM_NLI_CONFIRM_REASONED,
        ]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
