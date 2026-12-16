"""#14936 — a pack's DOCUMENT kinds are not offered as claim labels.

Owner ruling (recorded on #14936, learnings §5.2): ``documentKinds`` label a
WHOLE document (a ``:Source``); the item kinds label a single remembered thing.
A document kind and a claim kind in ONE chooser is a category error the model
cannot resolve — measured on a 45-row gold, it labelled **5 CLAIMS** with
``dev:architectureDoc``, a document kind that competes with
``product-strategy:architecture`` (whose own description calls itself "the
architecture artifact kind").

The distinction already exists in the registry (``pack_registry.KIND_FIELDS`` /
``CANONICAL_DOCUMENT_KINDS`` / ``PackManifest.document_kinds``); what was
missing was the seam that carries it to the extractor, where every non-core,
non-reserved brief key was folded into ``pack_kinds`` — the one section the S2
prompt renders as "PACK KINDS (from the pack manifests)" and the classifier's
widened tail menu reads.

So this pins BOTH halves of the behaviour, at the chooser:
  * the master's claim/entity bucket and the rendered S2 prompt do not offer a
    document kind;
  * the same kinds are still REGISTERED — the minted-kind write gate (S5) still
    admits them, because a document ingest writes ``create_source(documentKind=…)``
    and must be able to name its own kind.

It asserts on the chooser and the write gate, never on which section a master
carries: the section is the implementation, "what the model is offered" is the
behaviour.
"""

from __future__ import annotations

import pytest

from tortoise import extractor_v2 as v2
from tortoise.pack_registry import PackRegistry, default_packs_dir
from tortoise.value_extractor import compile_value_brief


def _declared_document_kinds() -> set[str]:
    """Every namespaced kind an installed pack declares on the ``documentKinds``
    axis — the registry's own answer, not the extractor's."""
    reg = PackRegistry(default_packs_dir())
    reg.load_all()
    return {
        f"{ns}:{k}"
        for ns, pack in reg.packs.items()
        for k in (pack.document_kinds or [])
    }


def _pack_kinds_section(prompt: str) -> str:
    """The rendered PACK KINDS list — the claim/entity chooser — verbatim."""
    assert "PACK KINDS" in prompt, "the S2 prompt no longer renders a kind menu"
    tail = prompt.split("PACK KINDS", 1)[1]
    return tail.split("\nCHAINS", 1)[0]


def test_a_document_kind_is_not_offered_as_a_claim_label(monkeypatch):
    declared = _declared_document_kinds()
    assert declared, "the installed catalog declares no documentKinds — vacuous"

    master = v2.build_master_list()
    brief = compile_value_brief()
    # The document kinds that reach the extractor at all (a kindDef); these are
    # the ones the chooser can actually offer.
    offered_before_fix = {k for k in declared if k in brief}
    assert offered_before_fix, \
        "no declared document kind carries a kindDef — the chooser is untested"
    assert "dev:architectureDoc" in offered_before_fix  # the measured defect

    # ── 1. the chooser does not carry them ────────────────────────────────
    assert not (offered_before_fix & set(master["pack_kinds"]))
    section = _pack_kinds_section(v2.render_s2_prompt(master))
    assert "dev:epic" in section, \
        "the ordinary pack object kinds must still be offered"
    for kind in sorted(offered_before_fix):
        assert kind.rsplit(":", 1)[-1] not in section, kind

    # …and the same under the compact render (same bucket, other presentation).
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROMPT", "compact")
    compact = v2.render_s2_prompt(master)
    for kind in sorted(offered_before_fix):
        assert kind.rsplit(":", 1)[-1] not in compact, kind

    # ── 2. they are still REGISTERED, and still writable ──────────────────
    # The minted-kind gate (S5) admits every declared document kind: the ones
    # that left the chooser (kindDefs) via master_kind_forms, and the
    # kindDefs-less ones via the pack-declared write gate. A document ingest
    # naming its own genre must not be refused as a minted kind.
    assert offered_before_fix <= v2.master_kind_forms(master)
    # ``_object_kind_forms`` is CASE-FOLDED by construction (the write gate
    # compares ``kind.lower()``), so compare on that axis.
    object_gate = {f.lower() for f in v2._object_kind_forms(master)}
    assert {k.lower() for k in declared} <= object_gate, \
        sorted(k for k in declared if k.lower() not in object_gate)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
