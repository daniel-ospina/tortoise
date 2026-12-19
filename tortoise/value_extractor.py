"""Value extractor — the two-process production pipeline (epic #909, 2026-08-13).

Process 1: conversation → summary (session metadata + state/decisions/logic/
issues). Process 2: summary → graph delta (NEW / CHANGED / EXISTS + connections)
against the existing graph, with a DETERMINISTIC pre-match for scale.

The deterministic enforcer (validate_summary) applies the criteria rules to
the summary stream before it is committed. This module is the production home
of the calibration loop's measured design (tools/summary_extractor.py +
tools/calibration_harness.py are its dev-tool lineage).
"""
from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from pathlib import Path

from tortoise._gate_memo import GateMemo
from tortoise.commit_schema import EVENT_KINDS as _GATE_EVENT_KINDS
from tortoise.pack_registry import CORE_KINDS as _CORE_KINDS

# ── The value brief: compiled vocab + semantics (the #954 contract) ─────────

#: The brief's RESERVED, NON-KIND sections. ``compile_value_brief`` is the only
#: seam through which a pack's domain reaches the extractor, so a pack-authored
#: section has to ride the brief — but every key in the brief is ALSO read as an
#: objectKind form by ``_object_kind_vocab`` (it adds each key, its bare tail and
#: their case-folds). A non-kind section therefore has to be reserved explicitly
#: here, in the brief's own module, or it silently WIDENS the closed objectKind
#: vocabulary. ``memory_granularity`` is the pre-existing member of this set
#: (``pack_manifest_store`` already reserves it as a NAMESPACE for the same
#: reason); ``pack_hints`` is the #1026 value-brief slots below. The skip in
#: ``_object_kind_vocab`` reads THIS set, so the reservation and the emit cannot
#: drift, and ``tests/test_pack_brief_hints_4894.py`` fails if a new non-kind
#: section is added without landing here.
#: ``pack_refs`` (#9733) is the kind references the packs' own relation
#: declarations name — foreign AND same-namespace partners, since a namespace
#: can be selected partially — pack-authored data, so it rides the brief too,
#: and it must never read as a pack namespace either.
RESERVED_BRIEF_KEYS = frozenset({"memory_granularity", "pack_hints", "pack_refs",
                                "pack_document_kinds"})

#: #14936 — the near-miss partners of CORE kinds.
#:
#: A near-miss rubric used to be declarable only on a PACK `kindDef`, so when a kind is
#: promoted to core the pack may no longer restate it (#2786 refuses a pack that declares a
#: core-owned name) and the pair would vanish. That is not cosmetic: `KindClassifier`'s
#: rerank fires only on a DECLARED pair (`kind_index.near_misses`) and the `near_miss_retries`
#: enforcement signal fires only on a rerank, so dropping the pair makes a pack's
#: `extraction.enforcement.kinds.<kind>: retry` **declared-but-inert**.
#:
#: `core:rule` ← `core:standard` is the pair `packs/agent-ops` declared before the promotion
#: (its `kindDefs.rule.nearMisses: [standard]`) — the exact confusion the promotion exists to
#: settle. Keys and values are the INDEX spellings (`core:` prefixed); `near_misses()` resolves
#: either form. Add a row here when promoting a kind whose pack carried a near-miss rubric.
CORE_KIND_NEAR_MISSES: dict[str, tuple[str, ...]] = {
    "core:rule": ("core:standard",),
    # #16871: `risk` was a dev pack kind (`dev:risk`, nearMisses bug/standard)
    # before promotion; the pair lives here now that the pack may not restate it.
    "core:risk": ("core:standard", "dev:bug"),
}


def _relation_endpoint_refs(raw: object, namespace: str | None = None) \
        -> dict[str, list[str]]:
    """``{kind: [every kind its own declared relations pair it with]}`` (#9733).

    Compact-mode story selection (``extractor_v2._select_pack_kinds``) narrows
    the PACK KINDS list to the namespaces whose trigger words matched the story,
    and that list is rendered under "EVERY kind you emit MUST come from this
    list". A selecting pack whose relations name ANOTHER namespace's kind thus
    offers a vocabulary its own declarations cannot be spelled in: the portfolio
    overlay's ``marks``/``constrainedBy`` endpoints are ``venture:investment``,
    and three of the four ``portfolio:`` trigger words are not also ``venture:``
    triggers (only the bare ``portfolio`` one is, and it is also a ``pm:``
    trigger) — so a
    portfolio story lost the very position kind the mark values.

    ⛔ **Keyed by KIND and UNDIRECTED, including same-namespace partners.** The
    first cut of this fix keyed by declaring NAMESPACE and kept only foreign
    refs, on the premise "a same-namespace partner is already selected with it".
    That premise is false the moment a namespace can be selected PARTIALLY —
    which is exactly what co-selecting one foreign kind produces: a `dev` story
    gained `product-strategy:feature` but no other `product-strategy` kind, so
    five of that namespace's own declared edges became half-offered (measured:
    2 → 6, i.e. the fix made the metric it exists for WORSE for `dev`). A
    relation is emittable only when BOTH endpoints are offered, so the closure
    is over the pairing itself: whichever endpoint is selected pulls the other.

    Collected from the two declaration sites that name an ENDPOINT on both sides
    of a typed edge: ``ontology.relations[].fromKind/toKind`` and
    ``extraction.relationTemplates[].fromKind/toKind``. Kind-to-kind prose
    (``nearMisses``, descriptions) is deliberately NOT collected: prose mentions
    a kind, an endpoint IS one — only the latter needs vocabulary to be
    emittable. The legacy ``from``/``to`` relation spelling is likewise not
    read: it carries ENTITY TYPES (``Object``/``Subject``), never a namespaced
    kind (``pack_registry`` dataclass comment). Note that ``fromKind``/``toKind``
    CAN also carry an entity type — ``packs/venture`` declares
    ``assignedTo … toKind: Subject`` and ``holds … toKind: Subject`` — so the
    value is classified by shape, not by which key it arrived under.

    ⚠️ ``extraction.relationTemplates[].fromKind/toKind`` is read for the same
    reason as ``ontology.relations[]``: it is the second declaration site that
    names a KIND on both sides of a typed edge. No SHIPPED manifest uses it
    today (only ``packs/_template`` shows it, commented out), so it is pinned by
    its own hermetic unit test rather than by the catalog sweep — otherwise
    deleting the site would leave every test green.

    ``core:`` refs are dropped: core is rendered on every path, so a pairing
    with it needs no closure. A BARE value means something different on the two
    sites, because the validator treats the two sites differently (primary
    source: ``pack_registry``):

    * ``ontology.relations`` — ``_validate`` accepts only a known core
      PascalCase kind or a ``namespace:kind`` here and REJECTS an unprefixed
      camelCase value ("must be a core PascalCase kind or 'namespace:kind'"),
      so a bare value is a CORE kind: dropped, like ``core:``.
    * ``extraction.relationTemplates`` — ``_validate_cross_pack_refs`` resolves
      a bare value FIRST against the declaring pack's OWN kinds
      (``_resolve_kind_ref``: ``ref in pack_kinds`` → ok), so here a bare value
      is a same-namespace kind spelled short, and ``namespace`` (the declaring
      pack's) resolves it to ``namespace:kind``. The selector's own membership
      test confirms it: a bare core kind or a bare cross-pack name stays inert,
      because it is never a kindDef of this namespace. With no ``namespace``
      known the bare value is dropped, not guessed.

    Each side of a pair is normalized INDEPENDENTLY, and a side that RESOLVES
    (a ``namespace:kind``, or a BARE ``relationTemplates`` value, which ``_norm``
    resolves to the declaring namespace's own kind) no longer discards its
    partner: before the template-site fix, ``{fromKind: "valuationMark",
    toKind: "venture:investment"}`` contributed nothing there either, which is
    the very defect #9733 removes surviving on the second declaration site.
    ⚠️ A side that closes NOTHING — core, an entity type, a malformed value, or a
    bare value at the ``ontology.relations`` site — still drops the PAIR, and the
    partner with it: such an edge is never emittable from this pack, so offering
    the partner alone would be half an edge.
    First-seen order, de-duplicated; shape is NOT trusted — this reads raw YAML,
    so a malformed section degrades to nothing rather than raising (the manifest
    validator reports it). ``tests/test_extractor_v2.py
    ::TestCompactReferenceClosure`` (`test_the_refs_are_undirected_and_drop_core
    _and_bare`, `test_a_bare_template_endpoint_resolves_against_the_declaring
    _pack`) is the direct pin on this function's contract.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}

    def _norm(ref: object, site: str) -> str | None:
        """A usable ``namespace:kind``, or None when this side closes nothing.

        ``_CORE_KINDS`` is READ from ``pack_registry``, not re-spelled: it is the
        same set ``_resolve_kind_ref`` tests (``ref in pack_kinds or ref in
        CORE_KINDS``), and the #1026 residual forbids a second engine-side
        enumeration of the vocabulary.
        """
        if not isinstance(ref, str):
            return None
        ref = ref.strip()
        if not ref:
            return None
        if ":" in ref:
            ns_part = ref.split(":", 1)[0]
            if not ns_part or ns_part == "core":
                return None  # core is rendered on every path, always spellable
            return ref
        if ref in _CORE_KINDS or site != "template" or not namespace:
            # `ontology.relations`: a bare value is a CORE PascalCase kind (the
            # validator REJECTS an unprefixed camelCase here), and core needs no
            # closure. A template bare value that IS a core kind is core on that
            # site too (`_resolve_kind_ref`: own kinds, then `CORE_KINDS`). A
            # template bare value with no namespace to resolve it against is
            # dropped rather than guessed.
            return None
        # `extraction.relationTemplates`: the validator resolves a bare value
        # against the declaring pack's OWN kinds first (`_resolve_kind_ref`), so
        # this is a same-namespace kind spelled short.
        return f"{namespace}:{ref}"

    def _pair(a: object, b: object, site: str) -> None:
        # Both sides, so the map is undirected. A side that closes nothing drops
        # the PAIR (see the docstring): an edge is emittable only when BOTH
        # endpoints are, so keeping the half that DID resolve would offer a
        # relation whose other end this pack never names.
        a_ref, b_ref = _norm(a, site), _norm(b, site)
        if a_ref is None or b_ref is None or a_ref == b_ref:
            return
        row = out.setdefault(a_ref, [])
        if b_ref not in row:
            row.append(b_ref)
        row = out.setdefault(b_ref, [])
        if a_ref not in row:
            row.append(a_ref)

    onto = raw.get("ontology")
    onto = onto if isinstance(onto, dict) else {}
    relations = onto.get("relations")
    for rel in (relations if isinstance(relations, list) else []):
        if not isinstance(rel, dict):
            continue
        _pair(rel.get("fromKind"), rel.get("toKind"), "relation")
    ext = raw.get("extraction")
    templates = (ext.get("relationTemplates")
                 if isinstance(ext, dict) else None)
    for tpl in (templates if isinstance(templates, list) else []):
        if not isinstance(tpl, dict):
            continue
        _pair(tpl.get("fromKind"), tpl.get("toKind"), "template")
    return out


def _extraction_hints(extraction: object) -> dict:
    """A pack's ``extraction`` VALUE-BRIEF slots (#1026), normalized.

    ``ontology.memory_granularity`` is a PROSE declaration and reaches the S1
    prompt; ``extraction.valueGate`` is the same policy in STRUCTURED form
    (*keep* / *drop*) and ``extraction.promptFragments`` are pack-authored
    instruction snippets. Both are declared *for the value brief* (see
    ``packs/_template/manifest.yaml`` and ``pack_registry``'s slot notes) and
    neither had a consumer — a pack could declare them and see nothing happen,
    which is the "declared reads exactly like shipped" gap (#4894, #1026).

    Returns ``{}`` when a pack declares neither slot, so the brief key is only
    ever populated by a pack that actually asked for something — and the
    default render stays byte-identical. SHAPE is validated per-manifest by
    ``pack_registry``; this normalizes WITHOUT trusting it (a non-dict
    ``valueGate``/``promptFragments`` degrades to absent rather than raising),
    matching the manifest-load contract that one malformed section degrades
    itself and nothing else.
    """
    ex = extraction if isinstance(extraction, dict) else {}
    out: dict = {}
    gate = ex.get("valueGate")
    if isinstance(gate, dict):
        for key in ("keep", "drop"):
            vals = [v for v in (gate.get(key) or [])
                    if isinstance(v, str) and v.strip()]
            if vals:
                out[key] = vals
    fragments = ex.get("promptFragments")
    if isinstance(fragments, list):
        vals = [f for f in fragments if isinstance(f, str) and f.strip()]
        if vals:
            out["fragments"] = vals
    return out


def _value_fields_entry(
    spec: object,
    *,
    kind: str | None = None,
    onto: dict | None = None,
    concept_cache=None,
) -> dict:
    """The brief's per-kind ``values`` key — present ONLY when declared (#2818).

    A props-less kind contributes ``{}``, so its brief dict and every rendered
    prompt stay byte-identical to pre-#2818 (the master gains one EMPTY
    ``pack_values`` section, the same always-present shape as ``pack_hints``).
    Resolves ``BROADER`` inheritance through ``pack_values.effective_value_fields``
    when ``concept_cache`` is available, preserving local ``declared_value_fields``
    overrides (including tenant overlay manifests).
    """
    from tortoise.pack_values import declared_value_fields, effective_value_fields

    local_values = declared_value_fields(spec)
    eff_values: list[dict] = []
    if concept_cache is not None and isinstance(kind, str) and kind.strip():
        eff_values = effective_value_fields(kind, concept_cache=concept_cache)
        if not eff_values and isinstance(onto, dict):
            short = kind.split(":", 1)[-1]
            parent: str | None = None
            sub = onto.get("subclassOf")
            if isinstance(sub, dict):
                parent_raw = sub.get(short) or sub.get(kind)
                if isinstance(parent_raw, str) and parent_raw.strip():
                    parent = parent_raw.strip()
            if not parent:
                concepts = onto.get("concepts")
                if isinstance(concepts, dict):
                    cdef = concepts.get(short) or concepts.get(kind)
                    if isinstance(cdef, dict):
                        broader = cdef.get("broader")
                        if isinstance(broader, str) and broader.strip():
                            parent = broader.strip()
                        elif isinstance(broader, list) and broader and isinstance(broader[0], str):
                            parent = broader[0].strip()
                elif isinstance(concepts, list):
                    for cdef in concepts:
                        if not isinstance(cdef, dict):
                            continue
                        slug = str(cdef.get("slug") or "").strip()
                        if slug in (short, kind):
                            broader = cdef.get("broader")
                            if isinstance(broader, str) and broader.strip():
                                parent = broader.strip()
                            elif isinstance(broader, list) and broader and isinstance(broader[0], str):
                                parent = broader[0].strip()
                            break
            if parent:
                eff_values = effective_value_fields(parent, concept_cache=concept_cache)
    if eff_values and local_values:
        by_name: dict[str, dict] = {f["name"]: f for f in eff_values}
        order: list[str] = [f["name"] for f in eff_values]
        for lf in local_values:
            name = lf["name"]
            if name not in by_name:
                order.append(name)
            by_name[name] = lf
        values = [by_name[n] for n in order]
    else:
        values = eff_values or local_values
    return {"values": values} if values else {}


def _collect_deprecated_concept_slugs(raw_concepts: object) -> set[str]:
    """Extract bare slugs of deprecated concepts across list, dict, or dict-of-lists shapes."""
    deprecated: set[str] = set()
    if isinstance(raw_concepts, list):
        for entry in raw_concepts:
            if isinstance(entry, dict) and entry.get("status") == "deprecated":
                cs = str(entry.get("slug") or "").strip()
                if cs:
                    deprecated.add(cs.split(":", 1)[-1])
    elif isinstance(raw_concepts, dict):
        for key, entry in raw_concepts.items():
            if isinstance(entry, dict):
                if entry.get("status") == "deprecated":
                    cs = str(entry.get("slug") or key or "").strip()
                    if cs:
                        deprecated.add(cs.split(":", 1)[-1])
            elif isinstance(entry, list):
                for item in entry:
                    if isinstance(item, dict) and item.get("status") == "deprecated":
                        cs = str(item.get("slug") or "").strip()
                        if cs:
                            deprecated.add(cs.split(":", 1)[-1])
    return deprecated


def compile_value_brief(packs_dir: Path | str | None = None,
                        tenant_manifests: dict[str, str] | None = None,
                        installed_namespaces: Collection[str] | None = None) -> dict:
    """The closed vocabulary + kind semantics from the installed packs.

    **This compile is the only seam through which a pack's domain reaches the
    extractor.** The kinds, their semantics, and each pack's memory granularity
    all arrive here; the pipeline stages read them from the compiled
    brief/master — S1 reads ``memory_granularity`` (``extractor_v2.
    _granularity_text``), S2/S4 read the pack kinds (derived BY NAMESPACE in
    ``extractor_v2._build_master_from_brief``, with no engine allowlist —
    #5165), and S3 reads nothing pack-authored. The engine holds the pipeline
    mechanics and the core ontology, never a pack's domain. The two engine-side
    enumerations that are still exceptions to that rule, and the render modes
    that change what the prompt carries, are stated in
    ``docs/EXPANSION_PACKS.md`` §"The extractor contract".

    The brief the PROMPTS are compiled from. It is graph-gated when a caller
    passes ``installed_namespaces``. The callers that RESOLVE a graph gate now
    pass it (#5163): the classify-later kind index
    (``compile_kind_index_spec``), the deterministic enforcer
    (``validate_summary`` → ``_object_kind_vocab``, via the SDK v1 path and
    its client-side Layer-1 pre-check) and the hosted commit door (which
    compiles a graph-scoped ``commit_schema`` vocab and passes it to
    ``validate_payload_dict``). The seams keep ``None`` = no gate (the
    catalog union) for a caller with no graph handle — the documented
    back-compat value — and a resolver that is handed a graph it cannot
    reach RAISES rather than returning ``None``, so an outage never reads as
    "no packs" and silently widens a gate.

    **Scope of that claim — do NOT read it as "every graph-observing caller
    is gated" (#5339 review).** Reachable paths still fall back to the
    UNGATED union, deliberately:

    * the SDK v2 extraction master: ``TortoiseSDK._commit_session_v2`` calls
      ``extract_session_v2`` without a ``master``, so S1/S2/S4 and the S5
      write gate fall through to ``build_master_list()`` (the union) while
      the classify-later index in the same call IS gated (#5202);
    * ``extract_session_v2``'s classifier-construction ``except`` sets
      ``classify_later = False`` and continues on the master it was HANDED —
      the ungated union when the caller passed none (the SDK v2 path), the
      caller's gated tenant master otherwise — so the FAIL-OPEN belongs to
      the no-master caller, not to the ``except``;
    * ``hosted_api._capture_session_impl`` catches a ``build_master_list``
      failure and proceeds with the default vocabulary.

    The claim this docstring makes is narrower: every seam that RESOLVES the
    gate wires the result through, and none of them converts a resolver
    failure into a SILENT union. The classifier seam in bullet 2 is the one
    documented exception — it records the error and continues.

    ``tenant_manifests`` (#2031 — hosted per-tenant custom packs) is an
    ADDITIVE overlay: ``{namespace: full manifest yaml}`` compiled through
    the SAME loop as the filesystem catalog (the epic #1891 plan §4
    mandate: the tenant-view compile reuses this function — no parallel
    compile path). ``None`` → the default (shared-catalog-only) path,
    byte-identical to before. The overlay contributes the tenant manifest's
    kindDefs (with nearMisses, same extraction discipline), its
    memory_granularity, its ``extraction`` value-brief hints (``valueGate`` /
    ``promptFragments`` → the reserved ``pack_hints`` section), its relation
    endpoints (→ the reserved ``pack_refs`` section, #9733, like the filesystem
    loop) and
    declared-but-kindDefs-less object/document/
    event kinds (empty semantics — the parity surface for the default
    path's FIX M declared-kind acceptance, which is served by the
    process-global ``_PACK_*_FORMS`` sets that tenant packs never reach).

    ``installed_namespaces`` (#2714 layer 1 — APPROVAL) gates the brief to
    one GRAPH's installed pack set. ``None`` = **no gate**: the catalog
    union (all packs in ``packs_dir``), which is today's behaviour and the
    mandatory back-compat path for a graph with no ``:PackInstall`` records
    (indicator 3). A collection = only those namespaces contribute kinds /
    granularity; a namespace NOT in the collection contributes nothing,
    from the filesystem catalog OR from ``tenant_manifests`` alike. The
    core vocabulary is never gated — it is always emitted. The gate is a
    pure filter over an unchanged compile: same loop, same order, same
    per-kind payload.

    **#2818 — per-kind value fields.** A kindDef that declares ``values``
    (the per-kind value-field declaration; vocabulary in
    ``tortoise/pack_values.py``) carries them on its brief entry as
    ``values``. The key is present ONLY when the kind declares it, so a
    props-less kind's brief entry is EXACTLY ``{description, nearMisses}``
    as before and every rendered prompt stays byte-identical for the shipped
    catalog. The declaration is carried, never validated here: the compile
    reads raw YAML, so ``pack_values.declared_value_fields`` normalizes
    without trusting and a malformed section degrades to absent (the pack
    validator reports it). It is deliberately absent from
    ``compile_kind_index_spec`` — see that function's docstring for the npz
    cache-key constraint.
    """
    from tortoise.pack_registry import (  # noqa: I001
        PackRegistry,
        default_packs_dir,
        load_pack_yaml,
        normalize_concepts_ontology,
    )
    import yaml
    packs_dir = Path(packs_dir) if packs_dir else default_packs_dir()
    # #2714: graph-scoped APPROVAL gate. None ⇒ ungated (catalog union).
    _gate = None if installed_namespaces is None else set(installed_namespaces)
    reg = PackRegistry(packs_dir)
    reg.load_all()
    ns_files = {}
    # #10354: ONE parse per catalog manifest per compile. The loops below used
    # to re-read and re-parse the SAME file three more times (and the fast
    # SAFE loader replaces the pure-Python one) — the cold compile was 2.18 s
    # of a 3.64 s first point write on a fresh process, inside the 10 s
    # transport wait bound. Parsed bodies are read-only here: every loop below
    # only reads keys off them.
    ns_raw: dict[str, dict] = {}
    # NOTE: glob order intentionally NOT sorted — the flag-off S2 prompt and
    # verbose master render must stay byte-identical to main on the same
    # platform, and the pack-manifest glob order (readdir-dependent) is the
    # pre-existing behavior. Deterministic order is guaranteed only
    # downstream: KindIndex.build sorts the kind names, render_s2_prompt
    # sorts the pack-namespace set.
    for mf in packs_dir.glob("*/manifest.yaml"):
        d = load_pack_yaml(mf.read_text()) or {}
        if d.get("namespace"):
            ns_files[d["namespace"]] = mf
            ns_raw[d["namespace"]] = d
    kinds = {}
    #: #14936: the pack-DECLARED ``documentKinds`` axis, per namespace — the ONE
    #: declaration that says a kind labels a whole DOCUMENT (:Source) rather than a
    #: single remembered item. It is carried on the brief (as a RESERVED section,
    #: like ``pack_hints``/``pack_refs``) because the brief is the single
    #: pack→extractor seam and the master must not re-read the manifests to learn
    #: it: ``_build_master_from_brief`` routes these kinds OUT of ``pack_kinds``
    #: (the claim/entity chooser) into their own master section, which keeps them
    #: REGISTERED (``master_kind_forms`` still admits them at the minted-kind gate)
    #: and out of the menu the model labels an item from. `pack_registry.KIND_FIELDS`
    #: owns the axis; this carries it, it does not invent one.
    document_axis: dict[str, set[str]] = {}
    for ns, _ in reg.packs.items():
        if _gate is not None and ns not in _gate:
            continue
        raw = ns_raw[ns]
        raw_onto = raw.get("ontology") or {}
        onto = normalize_concepts_ontology(raw_onto, ns) if isinstance(raw_onto, dict) else {}
        # A kind declared on BOTH axes is not document-only (no shipped pack does
        # it) — it keeps today's behaviour and stays in ``pack_kinds``; the
        # subtraction is the fail-safe direction for a future manifest.
        _obj = {str(k) for k in (onto.get("objectKinds") or [])}
        document_axis[ns] = {str(k) for k in (onto.get("documentKinds") or [])} - _obj
        kd = onto.get("kindDefs") or {}
        _deprecated_slugs = _collect_deprecated_concept_slugs(
            raw_onto.get("concepts") if isinstance(raw_onto, dict) else None
        )
        for k, spec in kd.items():
            if k in _deprecated_slugs:
                continue
            kinds[f"{ns}:{k}"] = {
                "description": spec.get("description", ""),
                "nearMisses": spec.get("nearMisses", []),
                # #2818: the kind's declared value fields ride the SAME brief
                # (the one pack→extractor seam), and only when declared — the
                # key is ABSENT for every props-less kind, so the brief and
                # every render of it stay byte-identical for the shipped
                # catalog.
                **_value_fields_entry(
                    spec,
                    kind=f"{ns}:{k}",
                    onto=onto,
                    concept_cache=reg.concept_cache,
                ),
            }
    # T12 (#1272): the core objectKind set is aligned to ONTOLOGY §5 Object
    # Kind Vocabulary (18 kinds — Problem added by the #2238 problem-family
    # salvage landing, 2026-09-05; `indicator` added by #7860 step 1,
    # 2026-12-03; `outcome` added by #15642, owner ruling 2026-12-09; `rule`
    # added by #14936, owner ruling 2026-12-12; `agent`
    # REMOVED by #15707, owner ruling 2026-12-09 — it is a §5 SUBJECT kind now,
    # an actor identity rather than an Object) — the prior brief
    # (concept/standard/document/tool/workflow/WorkItem/other)
    # missed project/tag/user/skill/agreement (and `agent`, an Object kind until
    # #15707 moved it to the Subject axis) + strategy/plan/goal/
    # target and added concept (not in §5). `concept` is mapped to core:other.
    granularity = {}
    #: #1026 / #4894: the SAME namespace gate and the SAME loop as the kinds and
    #: the granularity — a hint is pack-authored domain data, so an uninstalled
    #: pack's hints must not reach the prompt any more than its kinds may.
    pack_hints: dict = {}
    #: #9733: the SAME gate and the SAME loop — a relation endpoint is
    #: pack-authored domain data like the kinds it belongs with, so an
    #: uninstalled pack's references must not reach the prompt either. Keyed by
    #: KIND (not by declaring namespace) and merged across packs, because the
    #: closure that consumes it walks kinds: see ``_relation_endpoint_refs``.
    pack_refs: dict = {}
    for ns in ns_files:
        if _gate is not None and ns not in _gate:
            continue
        raw = ns_raw[ns]
        g = (raw.get("ontology") or {}).get("memory_granularity")
        if g:
            granularity[ns] = g
        hints = _extraction_hints(raw.get("extraction"))
        if hints:
            pack_hints[ns] = hints
        for kind, partners in _relation_endpoint_refs(raw, ns).items():
            row = pack_refs.setdefault(kind, [])
            row.extend(p for p in partners if p not in row)

    # #2031: per-tenant custom packs (hosted) — the SAME compile loop over
    # the tenant's :PackManifest YAMLs (graph-native, not filesystem).
    # Reserved-namespace validation (pack_manifest_store.validate_manifest)
    # rejects starter + ``core`` + ``memory_granularity`` namespaces, so
    # overlay keys can never shadow the shared catalog or the brief's
    # reserved ``memory_granularity`` key.
    if tenant_manifests:
        _DECLARED_KIND_ATTRS = ("objectKinds", "documentKinds", "eventKinds")
        for ns, manifest_yaml in tenant_manifests.items():
            # #2714: a tenant manifest whose namespace is not in the graph's
            # installed set contributes NOTHING — the same gate as the
            # filesystem catalog above (a stored-but-uninstalled tenant pack
            # must not leak kinds into the prompt or the write gate).
            if _gate is not None and ns not in _gate:
                continue
            # #2031 review: per-namespace isolation — one malformed/legacy
            # node (hand-inserted, backfilled, corrupt) must degrade only its
            # own namespace, never the whole tenant's vocabulary compile
            # (mirrors the missing-yaml skip in _get_tenant_manifest_yamls).
            try:
                raw = yaml.safe_load(manifest_yaml) or {}
                if not isinstance(raw, dict):
                    continue
                raw_onto = raw.get("ontology") or {}
                if not isinstance(raw_onto, dict):
                    continue
                onto = normalize_concepts_ontology(raw_onto, ns)
                kd = onto.get("kindDefs") or {}
                if not isinstance(kd, dict):
                    kd = {}
                _t_deprecated = _collect_deprecated_concept_slugs(raw_onto.get("concepts"))
                declared: set[str] = set()
                for attr in _DECLARED_KIND_ATTRS:
                    for k in (onto.get(attr) or []):
                        if isinstance(k, str) and k not in _t_deprecated:
                            declared.add(k)
                # #14936: the tenant overlay carries the same axis, gated and
                # subtracted exactly like the catalog loop above.
                _tobjs = {str(k) for k in (onto.get("objectKinds") or [])}
                _tdocs = {str(k) for k in (onto.get("documentKinds") or [])}
                document_axis[ns] = {k for k in _tdocs if isinstance(k, str)} - _tobjs
                for k, spec in kd.items():
                    if k in _t_deprecated:
                        continue
                    spec = spec if isinstance(spec, dict) else {}
                    kinds[f"{ns}:{k}"] = {
                        "description": spec.get("description", ""),
                        "nearMisses": spec.get("nearMisses", []),
                        # #2818: the hosted overlay carries the declaration
                        # too — this loop IS the tenant-view compile, so a
                        # tenant pack's value fields reach its prompt the same
                        # way its kinds do (absent when undeclared).
                        **_value_fields_entry(
                    spec,
                    kind=f"{ns}:{k}",
                    onto=onto,
                    concept_cache=reg.concept_cache,
                ),
                    }
                    declared.discard(k)
                # Declared-but-kindDefs-less kinds (the #1935 fixture shape:
                # objectKinds: [contract] with no kindDef) — empty semantics so
                # they ride the master's pack_kinds and the write gates accept
                # them (FIX M parity; _PACK_*_FORMS only serve the shared
                # catalog, never tenant packs).
                for k in sorted(declared):
                    kinds.setdefault(
                        f"{ns}:{k}",
                        {
                            "description": "",
                            "nearMisses": [],
                            **_value_fields_entry(
                                {},
                                kind=f"{ns}:{k}",
                                onto=onto,
                                concept_cache=reg.concept_cache,
                            ),
                        },
                    )
                g = onto.get("memory_granularity")
                if g:
                    granularity[ns] = g
                hints = _extraction_hints(raw.get("extraction"))
                if hints:
                    pack_hints[ns] = hints
                for kind, partners in _relation_endpoint_refs(raw, ns).items():
                    row = pack_refs.setdefault(kind, [])
                    row.extend(p for p in partners if p not in row)
            except Exception:  # noqa: BLE001, RUF100 — never let one node
                continue  # take down the whole tenant's vocabulary

    core = {
        "core:Project": "A project",
        "core:WorkItem": "A unit of work",
        "core:Problem": "A deviation between actual and desired state — "
                        "problem-family parent (2026-08-31)",
        "core:tag": "A tag",
        "core:user": "A user",
        "core:skill": "A skill",
        "core:tool": "A tool, CLI, or utility",
        "core:workflow": "A reusable procedural sequence",
        "core:agreement": "An agreement",
        "core:standard": "A standard, spec, or canonical reference",
        "core:other": "No fitting kind - the explicit uncertain bucket",
        "core:strategy": "A strategy state (commitment-state family)",
        "core:plan": "A plan state (commitment-state family)",
        "core:goal": "A goal state (commitment-state family)",
        "core:target": "A target state (commitment-state family)",
        # #7860 step 1. A kind that reaches the master list with NO description
        # is a prompt instruction with no instruction, so the core kind cannot
        # be added without this row — the same reason every other §5 object kind
        # has one. The definition/reading split is what the text carries: this
        # kind names WHAT is measured, never a number and never a verdict.
        "core:indicator": "An indicator definition — what is measured (unit, "
                          "source, cadence, owner); carries no pass/fail",
        # #15642 (owner ruling 2026-12-09). The REALISED end state — what
        # actually changed and why — which is what separates it from
        # `core:goal` (the INTENDED end) and `core:indicator` (the MEASURE).
        "core:outcome": "An outcome — the REALISED end state: what actually "
                        "changed and why, as distinct from the goal it was "
                        "intended to reach and the indicator that measures it. "
                        "An outcome may match a goal or diverge widely from it "
                        "(it can be positive or negative). When a pre-stated "
                        "goal is reached, update its status (goalState: met) "
                        "AND record the outcome as the realised result, linked "
                        "to the goal or Event that brought it about when "
                        "applicable — a goal's status alone is not a substitute "
                        "for an outcome. Output is the direct thing produced "
                        "(carried by the `produces` edge), distinct from the "
                        "realised outcome",
        # #14936 (owner ruling 2026-12-12): the operational directive/invariant.
        # The gloss names the contrast with `core:standard` because that is the
        # confusion the kind was promoted to settle (a standard is a formalized
        # specification/benchmark; a rule governs how actors act).
        "core:rule": "An atomic, durable operational directive or invariant "
                     "governing how people, teams, or systems act (distinct from "
                     "core:standard)",
        # #16871: `risk` was promoted out of the dev pack into core:objectTypes
        # (with dev:risk as a read alias). Without this row the promotion removed
        # the only risk kind the flag-off S2 prompt offered — the classifier
        # index carried core:risk but the extraction master carried no risk kind
        # at all. The gloss keeps the contrast with core:Problem (a REALISED
        # deviation) that the retired dev:risk nearMisses carried.
        "core:risk": "An identified hazard or exposure that has not yet become "
                     "an incident (distinct from core:Problem, a realised "
                     "deviation)",
    }
    # #10519 CI flake, root cause: ``pack_refs`` rows were built by extending a
    # list per contributing pack in ``packs_dir.glob("*/manifest.yaml")`` order
    # — i.e. in *filesystem readdir* order, which POSIX does not specify and
    # which differs between two directories holding the same manifests. That is
    # invisible to a dict comparison (dicts are order-insensitive) but NOT to a
    # list comparison, so two compiles of the same catalog read from different
    # paths produced unequal briefs. ``tests/
    # test_investment_portfolio_manager_pack.py::TestExtractionWithThePackOff::
    # test_gated_off_equals_a_catalog_without_the_pack`` compares exactly that
    # pair (the repo catalog vs a `shutil.copytree` copy) and reddened on the
    # ARM64 runner for this reason alone. Sorting each row makes the section a
    # function of the manifests, not of the directory they live in.
    #
    # NOT covered by the glob-order note above (``:340-346``): that note pins
    # byte-identity for the FLAG-OFF S2 prompt and the VERBOSE master render,
    # and neither reads ``pack_refs`` — it reaches only compact mode's
    # ``_select_pack_kinds``, which is documented as deliberately NOT
    # main-identical since #9733 (``extractor_v2`` §byte-identity guarantee,
    # non-regression (b)). So this ordering change cannot move a pinned render.
    for _row in pack_refs.values():
        _row.sort()
    # The core vocabulary is merged FIRST and kinds keys that would collide
    # with it are filtered out, so canonical core kinds can never be shadowed
    # by a kind key (a legacy/bypass :PackManifest node with namespace `core`
    # would otherwise override them — the write gate rejects that namespace,
    # this is defense-in-depth). This also preserves the pre-#2031 brief key
    # ORDER (core kinds first — the default path's brief is byte-identical,
    # key order included).
    # #14936: only the document kinds that are IN the brief (i.e. carry a kindDef)
    # need naming here — they are exactly the ones that would otherwise be folded
    # into ``pack_kinds`` and offered as a claim label. A declared-but-kindDefs-less
    # document kind is already absent from ``pack_kinds`` and reaches the write gate
    # through ``_PACK_OBJECT_FORMS``. Intersecting keeps ``master_kind_forms`` (the
    # minted-kind gate) EXACTLY as wide as before: each kind moves section, it does
    # not leave the closed vocabulary.
    pack_document_kinds = sorted(
        k for ns, dk in document_axis.items() for k in
        (f"{ns}:{d}" for d in dk) if k in kinds)
    return {**core, **{k: v for k, v in kinds.items() if k not in core},
            "pack_document_kinds": pack_document_kinds,
            "memory_granularity": granularity,
            # #1026/#4894: the pack's value-brief slots, carried by the brief so
            # the SINGLE documented pack→extractor seam stays single. RESERVED —
            # ``_object_kind_vocab`` skips it, so it never reads as an objectKind.
            "pack_hints": pack_hints,
            # #9733: ``{kind: [every kind its own declared relations pair it
            # with]}`` — the SAME shape the closure walks, so compact-mode
            # story selection can co-select exactly the kinds a SELECTED
            # pack's declarations reference, to a fixpoint.
            # RESERVED for the same reason ``pack_hints`` is — it names the
            # vocabulary, it is not in it. Absent-equivalent (``{}``) for a
            # catalog where no pack declares a relation endpoint.
            "pack_refs": pack_refs}


def compile_kind_index_spec(packs_dir: Path | str | None = None,
                            installed_namespaces: Collection[str] | None = None
                            ) -> dict:
    """The FULL kind-classification candidate set (issue #1695, Task 3):
    ``{kind: {"text", "section", "description", "synonyms", "examples",
    "nearMisses"}}`` for every classifiable kind — core §5 objects, the
    subject kinds, the point kind, the event kinds, and the pack kindDefs
    WITH their full key set (description/synonyms/examples/nearMisses).

    Unlike ``compile_value_brief`` (which drops synonyms/examples — only
    description + nearMisses ride through), this accessor reads
    ``PackManifest.kind_defs`` in full so the kind INDEX can embed a
    re-weighted classification surface (the D0-2 probe refinement path:
    description + synonyms + examples — the plan's mandated re-weight
    before the build commits). The ``text`` field is the surface the index
    embeds; the metadata fields feed the classifier's nearMiss rerank and
    the eval's confusability analysis.

    Candidate/write-gate alignment (review cycle 3): pack pointKinds are
    NOT classifiable (point classification is trivial — "statement" only),
    so point-only kinds are excluded from the spec and the "points"
    section holds ONLY "statement"; and declared-but-kindDefs-less pack
    kinds (eventKinds/objectKinds/documentKinds without a kindDef — e.g.
    ALL 8 pm eventKinds, dev:apiSpec, marketing:keyword) get synthesized
    name-only entries so the classifier can assign them and nearMisses refs
    to them resolve.

    Lazy imports keep the module importable without the pack machinery
    (``extractor_v2`` imports this module's ``compile_value_brief``).

    ``installed_namespaces`` (#5163) gates the PACK candidate set to one
    GRAPH's installed pack set — the same namespace filter
    ``compile_value_brief`` applies, so the index the classifier retrieves
    over can never offer a kind from a pack the graph does not install (a
    422 the prompt never offered). ``None`` = no gate (the catalog union —
    the back-compat path for a graph with no ``:PackInstall`` records); the
    CORE sections (objects-from-core/subjects/points/events) are never
    gated.

    Memoized per ``(RESOLVED packs_dir, installed_namespaces gate)`` — the key
    includes the gate (#5163), so a gated compile is never served to an
    ungated (or differently-gated) caller and vice versa; a custom dir or a
    different gate is its own slot (cycle-3 P2 unkeyed memo).

    **#2818: a declared value field is INVISIBLE here by construction.** This
    spec is built from four named keys — ``description``/``synonyms``/
    ``examples``/``nearMisses`` — and ``kind_index.cache_key_for`` is a
    content hash of the spec JSON. Rendering ``values`` into the index ``text``
    would rotate the npz cache key on every pack install that declares a value
    field (an unintended, silent re-embed of the whole kind index), so the
    declaration deliberately never reaches this surface: it belongs to the
    extraction prompt (``_render_master*``), not to the classification text.
    ``tests/test_pack_value_declarations_2818.py`` pins the byte-identity of
    this output with and without a declaration present.
    """
    import copy

    _memo_key = _resolved_kind_spec_key(packs_dir, installed_namespaces)
    # The RESOLVED dir is the first half of the memo key — re-read it from there so
    # this accessor and `kind_index_sections()` cannot resolve it differently.
    packs_dir = Path(_memo_key[0])
    #: #5163: the graph gate. None = no gate (catalog union); the frozen half of
    #: the memo key.
    _gate = _memo_key[1]
    cached = _KIND_SPEC_CACHE.get(_memo_key)
    if cached is not None:
        # deep copy — callers must never mutate the shared cache (the
        # build/load paths treat the spec as read-only).
        return copy.deepcopy(cached)
    from tortoise.extractor_v2 import EVENTS, POINTS, SUBJECTS

    # #9964: the CORE section assignment comes from ONE authority
    # (`kind_layers.core_sections`) — the same map `kind_layers.declared_layers`
    # answers the write doors from, so the classifier's partition and the door's
    # label cannot disagree. The four per-section descriptions stay here: they are
    # this accessor's own surface (the classification TEXT).
    from tortoise.kind_layers import core_sections

    def _surface(kind: str, desc: str, syns: list, exs: list) -> str:
        parts = [f"{kind}: {desc}"] if desc else [kind]
        if syns:
            parts.append("synonyms: " + ", ".join(str(s) for s in syns))
        if exs:
            parts.append("examples: " + ", ".join(str(e) for e in exs))
        return " | ".join(parts)

    brief = compile_value_brief(packs_dir,
                               installed_namespaces=installed_namespaces)
    spec: dict[str, dict] = {}
    #: section → the declared description source for a CORE kind. Kept beside the
    #: section assignment (never re-spelled) so a new section cannot arrive with
    #: a silent description fallback.
    _declared_desc = {
        "objects": lambda k: str(brief.get(k, "") or ""),
        "subjects": lambda k: str(SUBJECTS[k]),
        "points": lambda k: str(POINTS[k]),
        "events": lambda k: str(EVENTS[k]),
    }
    # Preserve declaration order among active kinds. Cache keys are sorted.
    from tortoise.pack_registry import PackRegistry

    reg = PackRegistry(packs_dir)
    reg.load_all()
    cache = reg.concept_cache

    def _concept_for_slug(slug: str):
        hits = cache.resolve_by_label(slug, include_deprecated=True)
        for h in hits:
            if h.slug == slug:
                return h
        return hits[0] if hits else None

    def _extra_alt_labels(rec, bare_kind: str) -> list[str]:
        if rec is None:
            return []
        ignore = {rec.slug.lower(), bare_kind.lower(), rec.pref_label.lower()}
        return [a for a in rec.alt_labels if ":" not in a and a.lower() not in ignore]

    from tortoise.skos_kind_resolver import SCHEME_IDS

    # A retired Point kind can share its slug with a live Object or Event.
    core_schemes = {
        "objects": "core:objectTypes", "subjects": "core:subjectTypes",
        "points": "core:pointTypes", "events": "core:eventTypes",
    }
    for k, section in core_sections().items():
        desc = _declared_desc[section](k)
        hits = cache.resolve_by_label(
            k, scheme_id=SCHEME_IDS[core_schemes[section]], include_deprecated=True,
        )
        c_rec = next((hit for hit in hits if hit.slug == k), None)
        if c_rec is not None and c_rec.status == "deprecated":
            continue
        c_syns = _extra_alt_labels(c_rec, k.split(":", 1)[-1])
        # #14936: a core kind's near-miss partners ride here — see
        # `CORE_KIND_NEAR_MISSES` for why this is not an optional nicety.
        spec[k] = {"text": _surface(k, desc, c_syns, []), "section": section,
                   "description": desc, "synonyms": c_syns, "examples": [],
                   "nearMisses": list(CORE_KIND_NEAR_MISSES.get(k, ()))}
    # core:budget adds spending and cost phrases beyond the declared core kinds.
    budget_rec = _concept_for_slug("core:budget")
    if budget_rec is not None and budget_rec.status != "deprecated" and "core:budget" not in spec:
        b_desc = budget_rec.definition or "Spending allocation or budget envelope"
        b_syns = _extra_alt_labels(budget_rec, "budget")
        spec["core:budget"] = {
            "text": _surface("core:budget", b_desc, b_syns, []),
            "section": "objects",
            "description": b_desc,
            "synonyms": b_syns,
            "examples": [],
            "nearMisses": [],
        }
    # #16871: core:risk is an additional core:objectTypes concept (like
    # core:budget), so it is not in CANONICAL_OBJECT_KINDS / core_sections and
    # needs its own candidate row — a kind the classifier must be able to assign.
    risk_rec = _concept_for_slug("core:risk")
    if risk_rec is not None and risk_rec.status != "deprecated" and "core:risk" not in spec:
        r_desc = risk_rec.definition or (
            "An identified hazard or exposure that has not yet become an incident"
        )
        r_syns = _extra_alt_labels(risk_rec, "risk")
        spec["core:risk"] = {
            "text": _surface("core:risk", r_desc, r_syns, []),
            "section": "objects",
            "description": r_desc,
            "synonyms": r_syns,
            "examples": [],
            "nearMisses": list(CORE_KIND_NEAR_MISSES.get("core:risk", ())),
        }

    for ns, pack in reg.packs.items():
        # #5163: the SAME namespace gate the brief applies. Without it the
        # kind INDEX (the classifier's candidate set) offers kinds from a
        # pack the graph does not install.
        if _gate is not None and ns not in _gate:
            continue
        # Section mapping for DECLARED kinds: eventKinds → events,
        # object/documentKinds → objects (setdefault so a kind declared in
        # BOTH keeps the first non-point section; pointKinds are excluded
        # per FIX A — a document kind like marketing:contentBrief lands in
        # objects via its document declaration).
        declared: dict[str, str] = {}
        for k in (pack.event_kinds or []):
            declared.setdefault(k, "events")
        for k in (pack.subject_kinds or []):
            declared.setdefault(k, "subjects")
        for k in (pack.object_kinds or []) + (pack.document_kinds or []):
            declared.setdefault(k, "objects")
        for kind, kd in (pack.kind_defs or {}).items():
            k = f"{ns}:{kind}"
            # FIX A: a point-only kind (declared in pointKinds, no object/
            # document/event declaration) is never classifiable — skip it.
            if kind in (pack.point_kinds or []) and kind not in declared:
                continue
            c_rec = _concept_for_slug(k)
            if c_rec is not None and c_rec.status == "deprecated":
                continue
            fallback = brief.get(k, "")
            if isinstance(fallback, dict):
                fallback = {kk: vv for kk, vv in fallback.items()
                            if kk != "values"}
            desc = str(kd.get("description", fallback) or "")
            syns = [str(s) for s in (kd.get("synonyms") or [])]
            for alt in _extra_alt_labels(c_rec, kind):
                if alt not in syns:
                    syns.append(alt)
            exs = [str(e) for e in (kd.get("examples") or [])]
            nms = [str(n) for n in (kd.get("nearMisses") or [])]
            spec[k] = {"text": _surface(k, desc, syns, exs),
                       "section": declared.get(kind, "objects"),
                       "description": desc,
                       "synonyms": syns, "examples": exs,
                       "nearMisses": nms}
        # FIX L: declared-but-kindDefs-less pack kinds (dev:apiSpec,
        # marketing:keyword, pm:kanbanBoard, ALL 8 pm eventKinds, ...) are
        # synthesized unless deprecated or suppressed by #15715 (dev:api
        # superseded by product-strategy:interface without touching active
        # object subtypes such as dev:software or dev:database).
        _TYPE_VALUE_SUPPRESSED_KINDS = frozenset({"dev:api"})
        for kind, section in declared.items():
            k = f"{ns}:{kind}"
            if k in spec:
                continue  # a kindDefs entry already rode through
            c_rec = _concept_for_slug(k)
            if c_rec is not None and c_rec.status == "deprecated":
                continue
            if k in _TYPE_VALUE_SUPPRESSED_KINDS:
                continue
            syns = _extra_alt_labels(c_rec, kind)
            spec[k] = {"text": _surface(k, "", syns, []) if syns else k,
                       "section": section,
                       "description": "", "synonyms": syns, "examples": [],
                       "nearMisses": []}
    _KIND_SPEC_CACHE.put_if_absent(_memo_key, spec)
    return copy.deepcopy(spec)


#: Load-once memo for the enforcer's objectKind set, KEYED BY THE GATE
#: (#5163): the set is a function of the graph's installed namespaces, so a
#: single process-global slot would serve a dev-only graph the catalog union
#: (and vice versa). ``None`` = no gate (the union). Bounded + LRU +
#: thread-safe via ``GateMemo`` (``tortoise/_gate_memo.py``) — the key space is
#: tenant-growable, and the first-cut inline cap was a check-then-act that
#: could raise ``KeyError`` out of the enforcer (#5339 review).
_VOCAB_CACHE = GateMemo()


#: Load-once memo for the kind-index spec, keyed by ``(RESOLVED packs dir,
#: installed_namespaces gate)`` (packs are static per process per dir —
#: per-session classifier construction must not re-read + YAML-parse every
#: pack manifest; the key keeps a custom-dir call from poisoning the
#: default-dir memo and vice versa — cycle-3 P2 unkeyed memo — and the gate
#: from #5163 keeps a gated graph's spec from leaking to an ungated caller).
#: Bounded + LRU + thread-safe via ``GateMemo`` (``tortoise/_gate_memo.py``).
#: Mirrors ``_MASTER_LIST_CACHE`` / ``_VOCAB_CACHE``.
_KIND_SPEC_CACHE = GateMemo()


#: ``{kind: section}`` for the kind-index spec, keyed by the SAME
#: ``(resolved packs dir, gate)`` as ``_KIND_SPEC_CACHE`` — so a change that
#: invalidates one invalidates the other by construction. #9964: the write doors
#: ask ``kind_layers.section_of`` once per kind-named write, and rebuilding the
#: reversed map (or deep-copying a 100-entry spec) per write is measurable, so
#: the reversal is memoized rather than recomputed. It is DERIVED from
#: ``compile_kind_index_spec`` — never restated — so the classifier's partition
#: and this map cannot drift.
_KIND_SECTION_CACHE = GateMemo()


def _resolved_kind_spec_key(packs_dir, installed_namespaces) -> tuple[str, object]:
    """The ONE memo key for the kind spec (and its reversed section map).

    Resolution is part of the key: a custom ``packs_dir`` or a different
    installed-namespace gate is its own slot, so neither can poison the other
    (cycle-3 P2 / #5163).
    """
    from tortoise.pack_registry import default_packs_dir

    resolved = str((Path(packs_dir) if packs_dir else default_packs_dir()).resolve())
    gate = (None if installed_namespaces is None
            else frozenset(installed_namespaces))
    return (resolved, gate)


def kind_index_sections(installed_namespaces: Collection[str] | None = None
                        ) -> Mapping[str, str]:
    """``{kind: section}`` — the map the kind classifier partitions by (#9964).

    Readers must treat it as READ-ONLY (a ``MappingProxyType`` over the memo).
    Derived from ``compile_kind_index_spec`` so a section assigned there is the
    section read here; the write doors consume it through
    ``kind_layers.section_of``, which is what makes the classifier's partition
    the ONE decision about a kind's layer instead of a second opinion the write
    path could contradict.
    """
    from types import MappingProxyType

    key = _resolved_kind_spec_key(None, installed_namespaces)
    cached = _KIND_SECTION_CACHE.get(key)
    if cached is None:
        spec = compile_kind_index_spec(installed_namespaces=installed_namespaces)
        cached = _KIND_SECTION_CACHE.put_if_absent(
            key,
            {kind: str(md.get("section") or "")
             for kind, md in spec.items() if isinstance(md, dict)},
        )
    return MappingProxyType(cached)


def _clear_kind_spec_cache() -> None:
    """Test hook — clear ALL memoized kind-index specs (cross-test
    isolation; the per-session re-parse is exactly what the memo avoids).

    The reverse section map is keyed identically and is cleared with it: a test
    that re-injects a packs dir must not be served the previous dir's sections.
    """
    _KIND_SPEC_CACHE.clear()
    _KIND_SECTION_CACHE.clear()


def _object_kind_vocab(installed_namespaces: Collection[str] | None = None
                       ) -> set[str]:
    """The closed objectKind set (core §5 + pack kinds), cached per GATE
    (T12 — compile_value_brief does PackRegistry.load_all() per call). Bare
    forms are normalized to their namespaced key; case is folded.

    ``installed_namespaces`` (#5163) gates the set exactly as
    ``compile_value_brief`` does: ``None`` = the catalog union (a graph with
    no ``:PackInstall`` records — the back-compat path), a collection = only
    those namespaces contribute. The memo is keyed by the gate, so a
    dev-only graph is never served the union's set from a process-global
    slot."""
    cache_key = (None if installed_namespaces is None
                 else frozenset(installed_namespaces))
    cached = _VOCAB_CACHE.get(cache_key)
    if cached is None:
        brief = compile_value_brief(installed_namespaces=installed_namespaces)
        vocab = set()
        for key in brief:
            # #4894: a RESERVED non-kind section is not a kind and must not be
            # accepted as one. Without this skip, the brief's own section keys
            # (``memory_granularity``, ``pack_hints``) become writable
            # objectKinds — an allow-list admitting the vocabulary that
            # describes it.
            if key in RESERVED_BRIEF_KEYS:
                continue
            ns, _, kind = key.rpartition(":")
            vocab.add(key)
            vocab.add(kind)                       # bare form
            vocab.add(kind.lower())              # case-folded
            vocab.add(f"{ns}:{kind.lower()}")   # namespaced + folded
        cached = _VOCAB_CACHE.put_if_absent(cache_key, vocab)
    return cached


# ── Process 1: the summary pass ─────────────────────────────────────────────

SUMMARY_SYSTEM = """You are the session SUMMARIZER for the Tortoise epistemic memory (state-centric model).

Read the WHOLE conversation (a single agent work session). Do NOT classify
sentences - synthesize the session into the epistemic structure. Value is the
filter: procedural chatter, acknowledgments, recaps are DROPPED.

Output ONE JSON object:
{
  "session": {"type": "design|operational|research", "summary": str <=120 words},
  "state": [{"name": str, "objectKind": str, "status": "retained|discarded|proposed|changed",
             "change": str|null, "options": [{"name", "kind", "retained", "note"}], "edu_refs": [int]}],
  "decisions": [{"content": str (posterity wording), "why": str, "for": [str],
                 "against": [str], "mitigations": [str], "options": [str],
                 "chosen": str|null, "sources": [int]}],
  "issues": [{"id": str|null, "status": "created|completed|referenced", "content": str, "edu_refs": [int]}],
  "logic": [{"point": str (posterity wording), "supports": str|null,
             "opposes": str|null, "sources": [int]}]
}
STATE = what IS after this session (durable epistemic objects per the
ontology, incl. OPTIONS retained AND discarded). STRICT EXCLUSION — do NOT
emit as state: file paths, module names, branch names, worktrees, test
suites/files, issue ids/labels, git operations, commands run, or any work
artifact touched. State is what the session CHANGED ABOUT THE WORLD that
remains true and durable (an option chosen, an approach adopted, a ruling, a
feature decision) — NOT the mechanics of how the work was done. If it is a
file/branch/test the agent worked on, it is execution narration, drop it.
Aim for 2-8 state items, not one per artifact. DECISIONS = commitments resolving the confidence
dynamics, with the WHY + FOR/AGAINST + MITIGATIONS, in posterity wording.
ISSUES = created/completed referenced (precise lifecycle syncs from GitHub).
LOGIC = the durable beliefs/knowledge with their sources (edu_refs as
supporting evidence). Empty sections are fine - extract-nothing is valid.

DECISION GATE (R1∧R3 — the real discriminator): a DECISION is a COMMISSIVE
(commits to a future action: decided / chose / agreed to / we're going with /
the ruling is / default to / ship X first / reject Y) AND product-knowledge-
bearing (asserts something durable about the domain: a choice of approach, a
ruling, a commitment with epistemic weight). Exclusions:
- "should" is a RECOMMENDATION, never a decision (measured 44× false positive).
- "will" is ambiguous (prediction vs commitment) — discriminate on subject
  agentivity + product-knowledge-bearing.
- Process/work commitments ("I'll fix both now", "let me verify X", "I'll
  commit after review") are NOT decisions — they are execution narration;
  drop them (they are the S0 noise the value filter removes).
- Commit/push/PR lifecycle events are NOT decisions — they are Events better
  derived from GitHub ingestion; do not emit them as decisions.
If a statement is durable domain knowledge ("X implies Y", "Z costs W", "the
cause is Q"), put it in LOGIC, not DECISIONS.
Output ONLY the JSON object."""


# ── Process 2: the grounding pass ───────────────────────────────────────────

GROUNDING_SYSTEM = """You are the GROUNDING pass: connect a session summary to the EXISTING graph state.

Input: (a) the session summary, (b) the existing graph state (each item has
an explicit "id").

IDENTITY MATCHING: match summary items to existing items by NAME (+ kind on
collision). If a summary item matches an existing item by name -> CHANGED
(supersedes = THE MATCHED EXISTING ID, never itself) or EXISTS (unchanged,
connect only). If NO name match -> NEW. If a summary item describes prior
state the existing graph lacks -> CHANGED with supersedes = the closest prior
item id, or NEW+deprecated.

Output ONE JSON object:
{"delta": [{"item": str, "kind": "state|decision|logic|issue",
            "action": "NEW|CHANGED|EXISTS", "lifecycle": "created|superseded|deprecated|promoted|unchanged",
            "supersedes": "existing-id|null",
            "connections": [{"to": "existing-id", "edge": "aboutObject|IMPL|NAND|MITIGATES|extractedFrom|references", "note": str|null}]}]}
Be precise and minimal."""


# ── The deterministic enforcer (the #956 contract) ─────────────────────────

# §5's core event kinds, DERIVED from the Layer-1 gate's set rather than copied (#2786):
# this literal had drifted to 15 of 16 names (missing `milestone`, the #2767 core event),
# i.e. the exact defect class a hand-maintained mirror produces. Nothing imported this
# copy, so the drift was inert — but a public constant that disagrees with the gate is a
# trap for the next reader. `tests/test_kind_vocabulary_consistency.py` pins the identity.
EVENT_KINDS: frozenset[str] = frozenset(_GATE_EVENT_KINDS)


def validate_summary(summary: dict, vocab: Collection[str] | None = None,
                    mode: str = "fail-closed",
                    installed_namespaces: Collection[str] | None = None
                    ) -> list[str]:
    """Deterministic validation of the summary stream (the enforcer).

    T12 (#1272): ``mode`` selects fail-closed (default — non-vocab
    objectKinds reject) vs warn (Phase B calibration — non-vocab kinds
    become proposal notes, not errors, so the calibration windows are
    reachable; criteria v1 §2.2.6 proposal semantics). The kind check is
    ALWAYS active against the aligned §5+pack vocab.

    ``vocab`` is the accepted-forms set when the caller already holds one;
    when None it is loaded internally. ``installed_namespaces`` (#5163) is
    the graph gate for that internal load — the SDK v1 path passes the
    graph's installed-pack set, so a dev-only graph rejects a ``marketing:*``
    objectKind instead of passing the catalog union. ``None`` = no gate."""
    errors = []
    for d in summary.get("decisions", []) or []:
        if not d.get("content"):
            errors.append("decision: missing content")
        if not d.get("why"):
            errors.append(f"decision {d.get('content','')[:30]}: missing why (the logic)")
        if len(str(d.get("content", ""))) > 1000:
            errors.append("decision: content >1000")
    for s in summary.get("state", []) or []:
        if not s.get("name"):
            errors.append("state: missing name")
        kind = s.get("objectKind")
        if not kind:
            errors.append(f"state {s.get('name','')[:30]}: missing objectKind "
                          "(fail-closed — the mapper default core:other is a "
                          "payload fallback, not a validation pass)")
        elif kind not in (vocab if vocab is not None
                          else _object_kind_vocab(installed_namespaces)):
            if mode == "fail-closed":
                errors.append(f"state {s.get('name','')[:30]}: objectKind "
                              f"{kind!r} not in the closed vocabulary "
                              "(minted kind — T12)")
            else:
                # warn mode: proposal note, not an error (Phase B).
                pass
    for l in summary.get("logic", []) or []:  # noqa: E741
        if not l.get("point"):
            errors.append("logic: missing point")
        if not l.get("sources"):
            errors.append(f"logic {l.get('point','')[:30]}: missing sources (R4)")
    return errors


def check_guards(summary: dict) -> list[str]:
    """Distribution guards: collapse / emptiness warnings."""
    warns = []
    n_dec = len(summary.get("decisions", []) or [])
    n_state = len(summary.get("state", []) or [])
    n_logic = len(summary.get("logic", []) or [])
    if n_state == 0 and n_dec == 0 and n_logic == 0:
        warns.append("empty summary for a non-empty session - possible extraction failure")
    if n_dec > 0 and n_logic == 0:
        warns.append("decisions without logic (the why) - under-extraction")
    return warns


# ── Step 2: graph construction (the structure pass) ─────────────────────────
# The owner's refinement (2026-08-13): first derive the LOGIC (the summary,
# semantics), then CONSTRUCT the graph structure — arguments become statement
# Points wired to the options they argue about (aboutObject) and the decisions
# they support/oppose (IMPL/NAND); mitigations target the support edges. The
# state objects' confidence is derived from these attached points.

CONSTRUCT_SYSTEM = """You are the GRAPH CONSTRUCTOR. Turn a session summary into
the epistemic graph structure. The arguments are the confidence engine: every
for/against/mitigation must become a Point wired to its targets.

Input: the session summary (state/decisions/logic/issues).
Output (ONE JSON object — the derived-commit stream):
{
  "entities": [{"name", "kind", "passes_frequency_gate": true}],   # state objects AND their options
  "events": [{"id": "ev_<sha>", "eventKind": "decision|occurrence", "content",
              "about_entities": [chosen-option], "source_ref": "session.md"}],
  "points": [{"id": "pt_<sha>", "content", "pointKind": "statement",
              "about_entities": [the option this argument argues about],
              "source_ref": "session.md", "quote": ""}],
  "operators": [
    {"src": "pt-id", "dst": "ev-id", "op_type": "IMPL", "direction": "unidirectional"},   # an argument FOR a decision
    {"src": "pt-id", "dst": "ev-id", "op_type": "NAND", "direction": "unidirectional"},   # an argument AGAINST
    {"src": "pt-id", "dst": "ev-id", "op_type": "MITIGATES",
     "target": {"src": "pt-id", "dst": "ev-id", "op_type": "IMPL"},
     "strength": 0.3}   # a mitigation tempers a support edge (target = the edge-identity triple)
  ]
}
RULES:
- Every decision's "for" becomes a statement Point with IMPL -> the decision event.
- Every "against" becomes a statement Point with NAND -> the decision event.
- Every mitigation becomes a statement Point with MITIGATES -> the support edge it tempers.
- Points argue about their option: about_entities = the option name from the decision's options/chosen or the state item it concerns.
- The logic[] items are points too (they are the durable knowledge; IMPL between them when supports/opposes references exist).
- Keep ids deterministic-looking (pt_<sha>/ev_<sha> — the server re-derives them from content).
- Value filter stays: no filler points."""


def construct_graph(summary: dict, model) -> dict:
    """Step 2: summary -> the epistemic graph structure (the derived stream)."""
    for _ in range(3):
        try:
            resp = _complete(model, CONSTRUCT_SYSTEM,
                             json.dumps(summary, indent=1))
            d = _parse_json(resp)
            if d.get("points") or d.get("events"):
                return d
        except Exception:
            continue
    return {"entities": [], "events": [], "points": [], "operators": []}


# ── The chunked runner + deadline (scale + robustness) ──────────────────────

def _complete(model, system: str, user: str, deadline_s: int = 600) -> str:
    """Wall-clock-bounded completion (no token caps - the model decides)."""
    import threading
    box = {}

    def _run():
        box["resp"] = model.complete(system=system, user=user)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=deadline_s)
    if t.is_alive():
        raise TimeoutError(f"model call exceeded {deadline_s}s")
    return box.get("resp")


def _parse_json(response: str) -> dict:
    m = re.search(r"\{.*\}", response or "", re.S)
    if not m:
        raise ValueError("no JSON block")
    block = m.group(0)
    for cut in (None, -1, -2, -3, -5, -10):
        try:
            return json.loads(block if cut is None else block[:cut])
        except json.JSONDecodeError:
            continue
    raise ValueError("unparseable JSON")


_REF_RE = re.compile(r"\b(?:PR|docs PR|issue|epic)?\s*#\d{2,6}\b|"
                     r"\bPR\s+#?\d{2,6}\b|"
                     r"\b(?:issue|epic)\s+#?\d{2,6}\b|"
                     r"\bv\d+\.\d+(?:\.\d+)?\b")


def _mask_refs(text: str) -> str:
    return _REF_RE.sub("[REF]", text)


def _user_prompt(edus: list[dict]) -> str:
    return "TRANSCRIPT:\n" + "\n".join(
        f"{e['index']}: {e['role']}: {e['text']}" for e in edus)


CORRECT_PASS = """You are the CORRECTION pass. The session summary below failed
validation with these errors:
{errors}

The items' names/ids are FIXED. Produce the FULL corrected summary (same keys:
session/state/decisions/logic/issues) fixing ONLY the listed errors (add the
missing sources/why, trim over-long content). Do not invent new items. One
JSON object."""


def summarize(model, edus: list[dict], chunk_size: int = 6) -> dict:
    """Process 1, chunked for long sessions (per-chunk retry/skip).

    T7/T8/T9 (#1272): the merge aggregates per-chunk ``session`` blocks
    (summary concatenated, capped at 2000; type preserved), drops the
    ``ch{n}-`` name prefix (it poisoned the (name, kind) MERGE key),
    de-duplicates state items by (name, kind) across chunks, and counts
    failed chunks so partial extraction is never silent.
    """
    def _one(part, system):
        for _ in range(3):
            try:
                return _parse_json(_complete(model, system, _user_prompt(part)))
            except Exception:
                continue
        return None

    if len(edus) <= chunk_size:
        out = _one(edus, SUMMARY_SYSTEM)
        return out or {"session": {"summary": ""}, "state": [], "decisions": [],
                       "logic": [], "issues": [], "failed_chunks": 0}
    merged = {"session": {"summary": ""}, "state": [], "decisions": [],
              "logic": [], "issues": [], "failed_chunks": 0}
    summaries: list[str] = []
    session_type: str | None = None
    for start in range(0, len(edus), chunk_size):
        chunk = edus[start:start + chunk_size]
        part = _one(chunk, SUMMARY_SYSTEM)  # T8: no ch{n}- prefix instruction
        if not part:
            merged["failed_chunks"] += 1
            continue
        sess = part.get("session") or {}
        if sess.get("summary"):
            summaries.append(str(sess["summary"]))
        if sess.get("type") and session_type is None:
            session_type = str(sess["type"])
        for k in ("state", "decisions", "logic", "issues"):
            merged[k].extend(part.get(k, []) or [])
    # T8: cross-chunk (name, kind) dedup — run ONCE on the accumulated list.
    seen: set[tuple[str, str]] = set()
    deduped: list[dict] = []
    for st in merged["state"]:
        key = (st.get("name", ""), st.get("objectKind", ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(st)
    merged["state"] = deduped
    merged["session"] = {
        "summary": " ".join(summaries)[:2000],   # T7: concatenate, cap at 2000
        "type": session_type or "",
    }
    return merged


def ground(summary: dict, existing: dict, model, pre_match: bool = True) -> dict:
    """Process 2: the diff vs the existing graph. pre_match=True runs the
    deterministic name+kind index first (the scale affordance) so the LLM
    only resolves unmatched items."""
    existing_items = existing.get("objects", []) or []
    index = {(str(o.get("name", "")).lower(), o.get("kind", "")): o.get("id")
             for o in existing_items if o.get("name")}
    if pre_match:
        resolved = {}
        for s in summary.get("state", []) or []:
            key = (str(s.get("name", "")).lower(), s.get("objectKind", ""))
            if key in index:
                resolved[s.get("name")] = {"action": "CHANGED",
                                           "supersedes": index[key]}
        if resolved:
            existing = dict(existing)
            existing["pre_matched"] = resolved
    for _ in range(3):
        try:
            resp = _complete(model, GROUNDING_SYSTEM,
                             json.dumps({"summary": _compact(summary),
                                         "existing_state": existing}, indent=1))
            d = _parse_json(resp)
            if d.get("delta"):
                return d
        except Exception:
            continue
    return {"delta": []}


def _compact(summary: dict) -> dict:
    def _trim(items, keep):
        return [{k: v for k, v in (x or {}).items() if k in keep}
                for x in (items or [])]
    return {
        "state": _trim(summary.get("state", []),
                       ("name", "objectKind", "status", "change")),
        "decisions": _trim(summary.get("decisions", []),
                           ("content", "why", "options", "chosen")),
        "logic": _trim(summary.get("logic", []), ("point", "supports", "opposes")),
        "issues": summary.get("issues", []),
    }


def extract_session(model, conversation: list[dict],
                    existing_state: dict | None = None,
                    session_id: str = "session",
                    chunk_size: int = 6,
                    mode: str = "fail-closed",
                    installed_namespaces: Collection[str] | None = None
                    ) -> dict:
    """The production entry: conversation -> summary (+ delta when existing
    state is provided). Returns the commit-ready stream.

    T10 (#1272): a bounded R4 repair loop — if validate_summary flags errors,
    the model is re-prompted ONCE with the errors (CORRECT_PASS) to fix them
    (≤1 retry; the harness's proven run_iterative pattern, production-schema
    adapted). The mode param (T12) selects fail-closed (default) vs warn.

    ``installed_namespaces`` (#5163) threads the graph's installed-pack gate
    to the objectKind enforcer (and its repair re-check). None = no gate.
    """
    edus = [{"index": i, "role": t.get("role", "unknown"),
             "text": _mask_refs(str(t.get("content", "")))}
            for i, t in enumerate(conversation) if t.get("content")]
    summary = summarize(model, edus, chunk_size=chunk_size)
    errors = validate_summary(summary, mode=mode,
                              installed_namespaces=installed_namespaces)
    if errors:
        # T10: one bounded repair attempt (the dev lineage's CORRECT_PASS).
        try:
            fixed = _parse_json(_complete(
                model, CORRECT_PASS.format(errors="\n".join(errors[:8])),
                json.dumps(summary, indent=1)))
            if isinstance(fixed, dict):
                fixed_errors = validate_summary(
                    fixed, installed_namespaces=installed_namespaces)
                if len(fixed_errors) < len(errors):
                    summary = fixed
                    errors = fixed_errors
        except Exception:
            pass  # repair is best-effort; original errors stand
    warns = check_guards(summary)
    result = {"session_id": session_id, "summary": summary,
              "errors": errors, "guards": warns}
    if existing_state is not None:
        result["delta"] = ground(summary, existing_state, model)
    return result
