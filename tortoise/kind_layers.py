"""ONE authority for the kind ↔ layer question (#9964, #9675's step 1).

A kind is *declared* on a **layer** — Subject / Object / Point / Event
(ONTOLOGY §1). Two surfaces used to answer "which layer does this kind belong
to?" separately:

* the **classifier**, which partitions its candidate set by SECTION before it
  chooses a kind (``kind_classifier.TYPE_SECTIONS`` over the kind-index spec,
  whose ``section`` field is assigned from the declarations here — see
  ``core_sections()`` and ``value_extractor.compile_kind_index_spec``), and
* the **write path**, which labels the node (``:Subject`` / ``:Object`` / …) —
  from the caller's ``type`` argument at the public doors, and from
  ``subject_binding.is_subject_kind`` in the two lanes that happened to route
  it (the extractor's capture spine and the hosted commit door).

Two answers to one question is the defect, and the disagreement is SILENT.
``KindClassifier.TYPE_SECTIONS["entity"]`` merges the object and subject
sections, so the kind the classifier returns carries no layer at all:
MEASURED at ``4c797596d`` on ``2026-10-25``,
``classify_items([{"type": "entity", "text": "the Acme Corp leadership
team"}])`` returns ``core:team`` (a ``subjects``-section kind) for an item the
SDK door then stored as ``:Object`` — and
``create_object("T3 Acme Holdings", objectKind="core:organization")`` minted a
``:Object`` that ``MATCH (s:Subject {subjectKind:'core:organization'})``
cannot see (0 rows), permanently (#2489: ``rebuild_all`` does not repair an
existing graph).

This module answers it ONCE, and every consumer derives from it:

* ``section_of(kind, installed_namespaces=...)`` — the kind's section in the
  kind-index spec, i.e. the classifier's partition. ``None`` (the default) reads
  the CATALOG union — a superset — for catalog-level callers; the graph's
  write doors thread the graph's installed namespace set (#5163) so the
  partition the door routes by is the same set the classifier partitions with.
  Core sections come from ``core_sections()`` here, so for a kind both sets
  carry the two cannot drift.
* ``declared_layers(kind)`` — every layer that DECLARES the kind: its index
  section, the §5 Subject vocabulary, and each layer's write-gate vocabulary
  (``domain_loader.known_kinds(bucket)``). It is a SET, not one value, because
  the point↔object and point↔event overlaps are CORRECT (#7813 owner ruling,
  implemented by #7853): ``goal``/``plan``/``strategy``/``target`` are declared
  on both Point and Object, ``decision``/``humanApproval`` on both Point and
  Event. A write on any declaring layer is correct and must never be
  "corrected" — that would reverse a recorded decision.
* ``undeclared_on(kind, layer)`` — the OTHER layers that declare it when
  ``layer`` does not. THAT is a kind↔layer disagreement, and the write doors
  report it as a warning (warn-not-block is #1934's recorded decision, so the
  write LANDS; a refusal would be a reopen for the owner).
* ``entity_route(kind)`` — the single entity layer a kind is declared on, for
  the one disagreement a door can re-route LOSSLESSLY: an Object kind at the
  subject door, or a Subject kind at the object door. Both are ``:entity``
  nodes in the classifier's partition, so the door's ``type`` argument is a
  hint and the KIND is the decision. The two entity layers are disjoint
  (measured: no Object kind is a §5 Subject kind, and no pack declares a
  subject kind), so the route has one answer.
  ⛔ It reads the CLASSIFIER's partition and the §5 Subject vocabulary
  (``routing_layers``), NOT the write-gate vocabularies: the object bucket
  accepts the bare form of its legacy names, so routing from it re-labels an
  explicitly Subject-typed write. ``tool`` is the surviving ILLUSTRATION of
  that shape — a bare Object key with no classifier section, so
  ``entity_route('tool')`` is ``None`` — and NOT the measured instance: the
  #9964 review measured ``create_subject('pi-agent', 'agent')``, an explicitly
  Subject-typed write re-labelled into an ``:Object``, which redded
  ``test_entity_identity.py::…::test_provenance_resolves_id_typed_authored_by``
  and ``test_p1_differentiators.py::…::test_provenance_with_matching_subject``
  (both write ``agent``; neither writes ``tool``). ``agent`` sat off the §5
  Subject axis at that head — #15707 moved it on, which is why the example
  here is ``tool``. A kind only the write-gate vocabulary knows is REPORTED by
  the door (``kind_other_layer``, warn-not-block #1934), never used to overrule
  the door the caller chose (#9964 review).
  ⚠️ That claim is about the BARE spelling: ``section_of('tool')`` is ``None``
  (the catalog declares nothing for it), while the NAMESPACED
  ``core:tool`` IS in the classifier's ``objects`` section and therefore DOES
  route a subject door to ``:Object``. Two different answers for two different
  strings, both correct — the catalog is keyed by the namespaced kind
  (``extractor_v2.CORE_OBJECT_KEYS``), and the legacy bare form reaches only
  the write-gate bucket.
  ⚠️ ``agent`` was the example here until #15707 moved it onto the §5 Subject
  axis (owner ruling 2026-12-09, 4C) — ``core:agent`` is a ``subjects``-section
  kind now, so a door naming it is ROUTED to ``:Subject``, not reported.

``other`` / ``core:other`` declares NOTHING about the layer — §5's catch-all,
and the fold's ON CREATE default for every entity label — so it is never
routed and never warned about.

⛔ **Source and Operator are OUT OF SCOPE here, and this is deliberate — stated
because the owner ruling on #9964 (Scope 1) requires it to be stated rather than
left implicit.** Both are real layers (``docs/ONTOLOGY.md`` §1/§2), and their
records carry real kind props (``sourceKind``/``documentKind`` on the Source and
document legs; the operator has no kind prop at all), so they are *not* excluded
because they lack a kind. They are excluded because **nothing in this module
could decide them**: the partition this module reads has no section for either —
measured at the #9964 head, ``kind_index_sections()`` is
``{objects: 70, subjects: 5, events: 26, points: 1}`` and
``kind_classifier.TYPE_SECTIONS`` is ``{entity: (objects, subjects),
 event: (events,), point: (points,)}``. A route could therefore never fire for a
Source or an operator, and inventing a table for them here would be a SECOND
authority for the kind↔layer question — the exact drift this module exists to
remove. Giving them routing means adding them to the CLASSIFIER's partition
first, then deriving from it; the ruling's "a Source/document genre re-files
losslessly" is a statement that re-filing them is SAFE, not that this module can
decide it today. ``LAYERS`` therefore names only the four layers a section
exists for.

Deliberately stdlib-only at module scope (like ``kind_fallbacks``): this module
is imported by the SDK doors, the binder and the classifier's spec builder, and
each of those would otherwise inherit a cycle. Every vocabulary read is lazy.
"""
from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any

_logger = logging.getLogger(__name__)

#: The layers a kind can be declared on, in the order the write doors know them.
LAYERS = ("subject", "object", "event", "point")

#: The layers that are `:entity` nodes in the classifier's partition
#: (``TYPE_SECTIONS["entity"] = ("objects", "subjects")``) — the two a door can
#: re-route between losslessly.
ENTITY_LAYERS = ("object", "subject")

#: kind-index spec section → layer. The spec's section names are the classifier's
#: partition (`objects`/`subjects`/`events`/`points`), not the label names.
SECTION_LAYERS: dict[str, str] = {
    "objects": "object",
    "subjects": "subject",
    "events": "event",
    "points": "point",
}

#: The canonical kind property each layer writes (ONTOLOGY §4.1-§4.3, §4.5).
#: The layer→prop direction is the authority; the prop→layer direction is derived.
KIND_PROP: dict[str, str] = {
    "subject": "subjectKind",
    "object": "objectKind",
    "event": "eventKind",
    "point": "pointKind",
}

PROP_LAYER: dict[str, str] = {prop: layer for layer, prop in KIND_PROP.items()}

#: The door that writes each layer — named in the warning so the caller has the
#: remedy, not just the diagnosis.
DOOR: dict[str, str] = {
    "subject": "create_subject",
    "object": "create_object",
    "event": "create_event",
    "point": "create_point",
}

#: §5's catch-all bucket. It is a REAL writable kind on every entity layer (the
#: fold's ON CREATE default) and it asserts nothing about the layer, so it never
#: routes and never warns.
NIL_KINDS = frozenset({"other", "core:other"})


# ── the core declarations ─────────────────────────────────────────────────

def core_sections() -> dict[str, str]:
    """``{core kind: section}`` — the CORE half of the classifier's partition.

    The classifier retains declaration order for active kinds and skips
    deprecated concepts. Cache identity is independent of insertion order.
    The four source declarations are imported, never
    re-spelled — ONTOLOGY §5 is canonical and ``extractor_v2`` mirrors it.
    """
    from tortoise.extractor_v2 import CORE_OBJECT_KEYS, EVENTS, POINTS, SUBJECTS
    from tortoise.pack_registry import CORE_ADDITIONAL_OBJECT_KINDS

    sections: dict[str, str] = {}
    for kind in CORE_OBJECT_KEYS:
        sections[kind] = "objects"
    for kind in sorted(CORE_ADDITIONAL_OBJECT_KINDS):
        sections[f"core:{kind}"] = "objects"
    for kind in SUBJECTS:
        sections[kind] = "subjects"
    for kind in POINTS:
        sections[kind] = "points"
    for kind in EVENTS:
        sections[kind] = "events"
    return sections


def subject_kind_names() -> frozenset[str]:
    """The declared §5 Subject kind vocabulary — ``extractor_v2.SUBJECTS`` keys
    EXACT, with the ``other`` NIL bucket excluded (it declares nothing about the
    layer; see ``NIL_KINDS``).

    The ONE declaration of the subject vocabulary: ``subject_binding`` re-exports
    this (its ``is_subject_kind`` gate and the drift test that pins it against
    ``extractor_v2.SUBJECTS``), so the binder, the retype path, the write doors
    and the classifier's spec cannot disagree about what a Subject kind is.
    """
    from tortoise.extractor_v2 import SUBJECTS

    return frozenset(
        str(k).strip() for k in SUBJECTS
        if str(k).strip().split(":", 1)[-1].lower() != "other"
    )


def declares_subject(kind: Any, *, installed_namespaces: Collection[str] | None = None) -> bool:
    """True iff ``kind`` names a DECLARED §5 Subject kind (the D2/T2 contract).

    Accepted EXACTLY: either a declared key (``core:team``) or — only when the
    declared key lives in the ``core:`` namespace — its bare form (``team``).
    A foreign namespace (``acme:team``), a leading-colon form (``:team``), a
    case/whitespace variant, and ``None``/``""`` are False. Never invent a
    Subject from an arbitrary namespace.

    Wave 3D (owner-approved C2-A4): a PACK-DECLARED ``:Subject`` subtype (e.g.
    ``product-strategy:customer``, ``product-strategy:competitor``) is also
    accepted when the classifier's catalog declares it in the ``subjects``
    section — read through ``value_extractor.kind_index_sections``. An arbitrary
    foreign namespace is unknown to the catalog and stays False (the namespace
    is never stripped to a bare name).

    ⚠️ NO whitespace normalization, on purpose: ``' core:team '`` is not a
    declared key, and the fail-closed contract of the binder depends on the
    comparison being the caller's RAW string.

    ``installed_namespaces`` (#5163) gates the PACK-declared subject subtypes
    to one graph's catalog partition (``None`` = the catalog union; core §5
    subjects are never gated).
    """
    if not isinstance(kind, str):
        return False
    declared = subject_kind_names()
    if kind in declared:
        return True
    if ":" in kind:
        # A namespaced form is accepted only when it is a declared key itself
        # (handled above) or a pack-declared :Subject subtype in the catalog's
        # `subjects` section. Never strip an arbitrary namespace to a bare name.
        try:
            from tortoise.value_extractor import kind_index_sections

            return (
                kind_index_sections(installed_namespaces).get(kind) == "subjects"
            )
        except Exception:
            return False
    # Bare form: accepted only for a declared ``core:`` key.
    return f"core:{kind}" in declared


# ── the classifiers partition, read from the spec ─────────────────────────

def section_of(kind: Any,
               installed_namespaces: Collection[str] | None = None
               ) -> str | None:
    """The kind's section in the kind-index spec — gated per graph (#5163).

    ``installed_namespaces=None`` compiles the CATALOG union (catalog-level
    callers); a graph's write doors pass the graph's installed set so the
    section partition is the one its classifier works with — an uninstalled
    pack's section can never decide a label (#5163).

    ``None`` for a kind the spec does not carry (a legacy/registered/pack kind
    with no classification entry) — the caller then answers from the write-gate
    vocabularies alone.

    ⛔ NEVER RAISES (#1934). The spec is COMPILED from the installed pack
    manifests, so a structurally valid manifest carrying malformed YAML raises
    out of the compile (measured: ``kindDefs: {thing: {kind: object, text:
    [unclosed, flow`` -> ``yaml.parser.ParserError``). This function sits on the
    write doors' ADVISORY path, where such a raise would REFUSE a write that
    landed before the advisory existed — the hard refusal #1934 forbids, and the
    reason this is a deliberate ``except Exception``: a section we cannot read is
    "no section", never a failed write. Same fail-open posture as
    ``domain_loader._get_registry`` (any load failure degrades to the base kinds)
    and ``create_point``'s sibling advisory (#5516).

    A compile failure is still LOUD — the operator hears about a broken pack
    install on the write that would have been refused, instead of a write
    silently changing layer behaviour.
    """
    if not isinstance(kind, str) or not kind:
        return None
    from tortoise.value_extractor import kind_index_sections

    try:
        return kind_index_sections(installed_namespaces).get(kind)
    except Exception as exc:  # noqa: BLE001, RUF100 — an advisory read must never raise
        _logger.warning(
            "kind_layers.section_of: the kind-index spec could not be compiled "
            "(%s: %s) — answering 'no section' so the write is not refused "
            "(#1934), so the CATALOG-SECTION half of the kind<->layer decision is "
            "unavailable for this write: a kind ONLY this section declares keeps "
            "the door's label, while a §5 Subject kind still routes "
            "(routing_layers reads declares_subject, not this spec). Fix the "
            "installed pack manifests to restore the classifier's partition.",
            type(exc).__name__, exc)
        return None


# ── the answer ────────────────────────────────────────────────────────────

def _gate_allows_kind(kind: str,
                      installed_namespaces: Collection[str] | None) -> bool:
    """Whether a graph's installed-pack gate admits ``kind``'s namespace.

    ``None`` = no gate (the catalog union). Core/bare kinds are never gated;
    a namespaced kind counts only when its namespace is installed.
    """
    if installed_namespaces is None:
        return True
    if ":" not in kind:
        return True
    ns = kind.split(":", 1)[0]
    return ns == "core" or ns in installed_namespaces


def declared_layers(kind: Any, *,
                    installed_namespaces: Collection[str] | None = None
                    ) -> frozenset[str]:
    """Every layer that DECLARES ``kind`` (empty set = nothing declares it).

    The union of three declarations, each read from its own home:

    * the classifier's section (``section_of``) — the section decides its layer;
    * the §5 Subject vocabulary (``declares_subject``);
    * each layer's write-gate vocabulary (``domain_loader.known_kinds(bucket)``)
      — the same predicate the hosted validator uses (``kind_is_known``), so
      this answer matches what the write gate already accepts, both spellings of
      a namespaced kind included.

    A ``NIL_KINDS`` value returns EMPTY: ``other`` is writable on every entity
    layer (the fold's ON CREATE default) and asserts nothing, so it must not be
    read as evidence for one layer.

    ⚠️ This is the ADVISORY authority. A door must not re-LABEL a write from it:
    the write-gate vocabularies accept a wide legacy surface (bare object
    names, namespaces stripped), which is right for "does this layer know the
    kind" and wrong for "which layer does the kind belong to". Routing reads
    ``routing_layers`` instead (#9964 review).
    """
    if not isinstance(kind, str) or not kind.strip():
        return frozenset()
    if kind in NIL_KINDS:
        return frozenset()
    from tortoise.domain_loader import kind_is_known

    layers: set[str] = set()
    section = section_of(kind, installed_namespaces=installed_namespaces)
    if section in SECTION_LAYERS:
        layers.add(SECTION_LAYERS[section])
    if declares_subject(kind, installed_namespaces=installed_namespaces):
        layers.add("subject")
    if not _gate_allows_kind(kind, installed_namespaces):
        return frozenset(layers)
    for layer in LAYERS:
        if layer == "subject":
            continue  # no subject bucket: §5's subject vocabulary is SUBJECTS
        if kind_is_known(kind, KIND_PROP[layer]):
            layers.add(layer)
    return frozenset(layers)


def undeclared_on(kind: Any, layer: str, *,
                  installed_namespaces: Collection[str] | None = None
                  ) -> tuple[str, ...]:
    """The OTHER layers declaring ``kind``, when ``layer`` does not.

    Empty when the write is consistent (``layer`` is among the declaring layers,
    or nothing declares the kind at all — the vocabulary is deliberately open).
    Sorted for a stable message.
    """
    layers = declared_layers(kind, installed_namespaces=installed_namespaces)
    if not layers or layer in layers:
        return ()
    return tuple(sorted(layers))


def routing_layers(kind: Any, *,
                   installed_namespaces: Collection[str] | None = None
                   ) -> frozenset[str]:
    """The layers that may DECIDE a door's label — and nothing else.

    Two declarations, and only two:

    * the classifier's section (``section_of``) — the partition the PR's own
      authority is built on, and
    * the §5 Subject vocabulary (``declares_subject``) — read from
      ``extractor_v2.SUBJECTS``, so it survives an unreadable pack catalog
      (``section_of`` degrades to "no section" there, and the subject kinds
      must still route — ``test_a_malformed_pack_manifest_cannot_refuse_a_write``
      pins exactly that).

    ⛔ The write-gate vocabularies (``domain_loader.known_kinds``) are
    DELIBERATELY absent, even though ``declared_layers`` uses them for the
    ADVISORY. They are the wrong authority for deciding a label:
    ``objectKind``'s bucket accepts the bare form of its legacy names, and
    ``kind_is_known`` strips a namespace before matching, so an OBJECT kind
    whose bare form has no classifier section — ``tool`` is the surviving
    example: a §5 Object key, while the namespaced ``core:tool`` IS in the
    ``objects`` section, see the module docstring's caveat — was declared
    "object only" and a Subject-typed write naming it was re-labelled into an
    ``:Object``. Measured at the #9964 review head: that broke
    ``create_subject('pi-agent', 'agent')`` — an explicitly Subject-typed write
    whose door AND property say Subject, which ``provenance`` and
    ``file_human_approval`` read Subject-side — and redded two shipped tests,
    ``test_entity_identity.py::…::test_provenance_resolves_id_typed_authored_by``
    and ``test_p1_differentiators.py::…::test_provenance_with_matching_subject``,
    both of which write ``agent`` and neither of which writes ``tool``.
    ``agent`` was off the §5 Subject axis at that head; #15707 moved it on,
    which is why the example above is ``tool``.
    A "this kind is known to that layer's vocabulary" fact is a WARNING
    (``undeclared_on``), not a licence to overrule the door the caller chose
    (#1934: warn, never block; here, never re-label either).
    """
    if not isinstance(kind, str) or not kind.strip() or kind in NIL_KINDS:
        return frozenset()
    layers: set[str] = set()
    section = section_of(kind, installed_namespaces=installed_namespaces)
    if section in SECTION_LAYERS:
        layers.add(SECTION_LAYERS[section])
    if declares_subject(kind, installed_namespaces=installed_namespaces):
        layers.add("subject")
    return frozenset(layers)


def entity_route(kind: Any, *,
                 installed_namespaces: Collection[str] | None = None
                 ) -> str | None:
    """The ONE entity layer ``kind`` is declared on by a ROUTING declaration.

    ``None`` when the kind is undeclared there, declared on more than one entity
    layer (impossible today — the two are disjoint — but not assumed), or
    declared anywhere outside the entity partition (``goal`` is Point AND Object;
    an event kind is an Event). Only a kind that belongs *exclusively* to one
    entity layer can decide a door's label without losing something.

    See ``routing_layers`` for why the write-gate vocabularies do not
    participate: routing from them re-labelled main's
    ``create_subject('pi-agent', 'agent')`` into an ``:Object`` (#9964 review
    P1) — the measured instance; ``tool`` is only today's surviving example of
    the same shape.
    """
    layers = routing_layers(kind, installed_namespaces=installed_namespaces)
    if not layers or layers - set(ENTITY_LAYERS):
        return None
    found = sorted(layers)
    return found[0] if len(found) == 1 else None


_LAYER_TO_TABLE = {
    "object": "object",
    "subject": "subject",
    "point": "point",
    "event": "event",
    "source": "source",
    "document": "document",
}


def resolve_layer_kind_concept(
    kind: Any,
    *,
    layer: str | None = None,
    concept_cache=None,
) -> str | None:
    """Resolve *kind* on *layer* to a SKOS Concept ID with ``core:other`` fallback."""
    if not isinstance(kind, str) or not kind.strip():
        return None
    table = _LAYER_TO_TABLE.get(layer or "", layer)
    if concept_cache is not None:
        from tortoise.skos_kind_resolver import CORE_OTHER_CONCEPT_ID, SCHEME_IDS

        scheme_slug_by_table = {
            "object": "core:objectTypes",
            "subject": "core:subjectTypes",
            "point": "core:pointTypes",
            "event": "core:eventTypes",
            "source": "core:sourceTypes",
            "document": "core:documentGenres",
        }
        scheme_slug = scheme_slug_by_table.get(table or "")
        scheme_id = SCHEME_IDS.get(scheme_slug or "") if scheme_slug else None
        rec = concept_cache.resolve_kind_or_other(kind, scheme_id=scheme_id, include_deprecated=True)
        if rec is not None and rec.id != CORE_OTHER_CONCEPT_ID:
            return rec.id
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    return resolve_kind_concept_id(kind, table=table)
