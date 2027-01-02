"""Stdlib-only deterministic SKOS Type Scheme kind -> Concept ID resolver (#15783).

Single source of truth shared by :mod:`tortoise.record_projection` (which is
loaded standalone under ``python3 -S`` in the PGlite schema drill without a
virtualenv), :mod:`tortoise.skos_type_seeder`, and :mod:`tortoise.concept_cache`.
"""

from __future__ import annotations

from typing import Any

from tortoise.ids import deterministic_concept_id, deterministic_scheme_id

CORE_OBJECT_TYPES_SCHEME = "core:objectTypes"
CORE_SUBJECT_TYPES_SCHEME = "core:subjectTypes"
CORE_POINT_TYPES_SCHEME = "core:pointTypes"
CORE_EVENT_TYPES_SCHEME = "core:eventTypes"
CORE_SOURCE_TYPES_SCHEME = "core:sourceTypes"
CORE_DOCUMENT_GENRES_SCHEME = "core:documentGenres"

ALL_TYPE_SCHEME_SLUGS: tuple[str, ...] = (
    CORE_OBJECT_TYPES_SCHEME,
    CORE_SUBJECT_TYPES_SCHEME,
    CORE_POINT_TYPES_SCHEME,
    CORE_EVENT_TYPES_SCHEME,
    CORE_SOURCE_TYPES_SCHEME,
    CORE_DOCUMENT_GENRES_SCHEME,
)

CORE_OTHER_SLUG = "core:other"
CORE_OTHER_CONCEPT_ID = deterministic_concept_id(CORE_OBJECT_TYPES_SCHEME, CORE_OTHER_SLUG)

_TABLE_DEFAULT_SCHEME: dict[str, str] = {
    "object": CORE_OBJECT_TYPES_SCHEME,
    "subject": CORE_SUBJECT_TYPES_SCHEME,
    "point": CORE_POINT_TYPES_SCHEME,
    "event": CORE_EVENT_TYPES_SCHEME,
    "source": CORE_SOURCE_TYPES_SCHEME,
    "document": CORE_DOCUMENT_GENRES_SCHEME,
}

_LABEL_TO_TABLE: dict[str, str] = {
    "Object": "object",
    "Subject": "subject",
    "Point": "point",
    "Event": "event",
    "Source": "source",
    "Document": "document",
}


def _cid(scheme_slug: str, concept_slug: str) -> str:
    return deterministic_concept_id(scheme_slug, concept_slug)


def legacy_equivalence_spellings(raw_kind: str) -> set[str]:
    """Every spelling in the READ-path equivalence class of *raw_kind* from
    ``pack_registry.LEGACY_KIND_ALIASES`` (#6146, #16871).

    Lazily imports the registry so this module stays stdlib-only; if it cannot
    be imported the answer is just ``{raw_kind}`` (no alias widening).
    """
    out = {raw_kind}
    try:
        from tortoise.pack_registry import LEGACY_KIND_ALIASES
    except Exception:  # pragma: no cover — stdlib-only standalone import
        return out
    changed = True
    while changed:
        changed = False
        for current, aliases in LEGACY_KIND_ALIASES.items():
            if current in out or any(a in out for a in aliases):
                for spelling in (current, *aliases):
                    if spelling not in out:
                        out.add(spelling)
                        changed = True
    return out


def legacy_alias_concept_ids(raw_kind: str, *, table: str | None = None) -> list[str]:
    """Deterministic Concept IDs a RETIRED spelling of *raw_kind* was stored under.

    A promoted kind's old rows keep their pre-promotion ``kind_concept_id`` (for
    example old ``dev:risk`` objects hold the retired `dev:risk` Concept id).
    The read path must still match them without rewriting history (#6146); the
    live Concept's id is *not* returned here — that comes from
    ``resolve_kind_concept_id``.
    """
    scheme = _TABLE_DEFAULT_SCHEME.get(table or "")
    if not scheme or not isinstance(raw_kind, str) or not raw_kind.strip():
        return []
    try:
        from tortoise.pack_registry import LEGACY_KIND_ALIASES
    except Exception:  # pragma: no cover — stdlib-only standalone import
        return []
    legacy: set[str] = set()
    for current, aliases in LEGACY_KIND_ALIASES.items():
        if raw_kind == current or raw_kind in aliases:
            legacy |= set(aliases)
    if not legacy:
        return []
    return sorted({_cid(scheme, s) for s in legacy})


# Per-table canonical + legacy alias maps -> deterministic cpt_<sha256[:16]>.
# Every key listed here MUST match supabase/migrations/20261214022242_record_skos_columns.sql.

OBJECT_KIND_TO_CONCEPT_ID: dict[str, str] = {
    **{k: _cid(CORE_OBJECT_TYPES_SCHEME, f"core:{k}") for k in (
        "Object", "Problem", "WorkItem", "Project", "agreement", "standard",
        "rule", "risk", "budget", "indicator", "target", "goal", "outcome", "plan",
        "strategy", "skill", "tool", "user", "workflow", "other", "tag",
    )},
    **{f"core:{k}": _cid(CORE_OBJECT_TYPES_SCHEME, f"core:{k}") for k in (
        "Object", "Problem", "WorkItem", "Project", "agreement", "standard",
        "rule", "risk", "budget", "indicator", "target", "goal", "outcome", "plan",
        "strategy", "skill", "tool", "user", "workflow", "other", "tag",
    )},
    "product-strategy:workflow": _cid(CORE_OBJECT_TYPES_SCHEME, "core:workflow"),
    # Owner Ruling 3: customer / competitor live in core:subjectTypes
    "customer": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:customer"),
    "product-strategy:customer": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:customer"),
    "competitor": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:competitor"),
    "product-strategy:competitor": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:competitor"),
    # agent-ops:rule retired into core:rule (#14936); keep read-path alias
    "agent-ops:rule": _cid(CORE_OBJECT_TYPES_SCHEME, "core:rule"),
    # dev:risk promoted into core:risk (#16871); keep read-path alias
    "dev:risk": _cid(CORE_OBJECT_TYPES_SCHEME, "core:risk"),
    # dev
    **{k: _cid(CORE_OBJECT_TYPES_SCHEME, f"dev:{k}") for k in (
        "epic", "issue", "pullRequest", "bug", "technicalDebt",
        "incident", "code", "infrastructure", "database",
        "api", "software", "doraMetric", "theme",
    )},
    **{f"dev:{k}": _cid(CORE_OBJECT_TYPES_SCHEME, f"dev:{k}") for k in (
        "epic", "issue", "pullRequest", "bug", "technicalDebt",
        "incident", "code", "infrastructure", "database",
        "api", "software", "doraMetric", "theme",
    )},
    # finance (composable domain pack)
    "revenueStream": _cid(CORE_OBJECT_TYPES_SCHEME, "finance:revenueStream"),
    "finance:revenueStream": _cid(CORE_OBJECT_TYPES_SCHEME, "finance:revenueStream"),
    # gtm (composable domain pack)
    "deal": _cid(CORE_OBJECT_TYPES_SCHEME, "gtm:deal"),
    "gtm:deal": _cid(CORE_OBJECT_TYPES_SCHEME, "gtm:deal"),
    "icp": _cid(CORE_OBJECT_TYPES_SCHEME, "gtm:icp"),
    "gtm:icp": _cid(CORE_OBJECT_TYPES_SCHEME, "gtm:icp"),
    # portfolio (investment-portfolio-manager)
    "mandate": _cid(CORE_OBJECT_TYPES_SCHEME, "portfolio:mandate"),
    "portfolio:mandate": _cid(CORE_OBJECT_TYPES_SCHEME, "portfolio:mandate"),
    "allocationTarget": _cid(CORE_OBJECT_TYPES_SCHEME, "portfolio:allocationTarget"),
    "portfolio:allocationTarget": _cid(CORE_OBJECT_TYPES_SCHEME, "portfolio:allocationTarget"),
    # marketing
    **{k: _cid(CORE_OBJECT_TYPES_SCHEME, f"marketing:{k}") for k in (
        "campaign", "content", "channel", "audience", "keyword", "competitorContent",
    )},
    **{f"marketing:{k}": _cid(CORE_OBJECT_TYPES_SCHEME, f"marketing:{k}") for k in (
        "campaign", "content", "channel", "audience", "keyword", "competitorContent",
    )},
    # product-strategy
    **{k: _cid(CORE_OBJECT_TYPES_SCHEME, f"product-strategy:{k}") for k in (
        "product", "feature", "requirement", "capability", "customerProblem",
        "customerSegment", "market", "component", "interface", "jobToBeDone",
        "useCase", "userJourney", "valueProposition",
    )},
    **{f"product-strategy:{k}": _cid(CORE_OBJECT_TYPES_SCHEME, f"product-strategy:{k}") for k in (
        "product", "feature", "requirement", "capability", "customerProblem",
        "customerSegment", "market", "component", "interface", "jobToBeDone",
        "useCase", "userJourney", "valueProposition",
    )},
    # pm (bare "issue" resolves to dev:issue which is EXACT_MATCH <-> pm:issue)
    "pm:issue": _cid(CORE_OBJECT_TYPES_SCHEME, "pm:issue"),
    **{k: _cid(CORE_OBJECT_TYPES_SCHEME, f"pm:{k}") for k in ("card", "sprint", "kanbanBoard")},
    **{f"pm:{k}": _cid(CORE_OBJECT_TYPES_SCHEME, f"pm:{k}") for k in ("card", "sprint", "kanbanBoard")},
    # venture
    **{k: _cid(CORE_OBJECT_TYPES_SCHEME, f"venture:{k}") for k in (
        "investment", "program", "asset", "fundingAgreement",
        "tranche", "condition", "actionItem",
    )},
    **{f"venture:{k}": _cid(CORE_OBJECT_TYPES_SCHEME, f"venture:{k}") for k in (
        "investment", "program", "asset", "fundingAgreement",
        "tranche", "condition", "actionItem",
    )},
}

SUBJECT_KIND_TO_CONCEPT_ID: dict[str, str] = {
    **{k: _cid(CORE_SUBJECT_TYPES_SCHEME, f"core:{k}") for k in (
        "Subject", "naturalPerson", "legalPerson", "organization",
        "team", "role", "agent",
    )},
    **{f"core:{k}": _cid(CORE_SUBJECT_TYPES_SCHEME, f"core:{k}") for k in (
        "Subject", "naturalPerson", "legalPerson", "organization",
        "team", "role", "agent",
    )},
    "person": _cid(CORE_SUBJECT_TYPES_SCHEME, "core:naturalPerson"),
    "org": _cid(CORE_SUBJECT_TYPES_SCHEME, "core:organization"),
    "customer": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:customer"),
    "product-strategy:customer": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:customer"),
    "competitor": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:competitor"),
    "product-strategy:competitor": _cid(CORE_SUBJECT_TYPES_SCHEME, "product-strategy:competitor"),
    "other": CORE_OTHER_CONCEPT_ID,
    "core:other": CORE_OTHER_CONCEPT_ID,
}

POINT_KIND_TO_CONCEPT_ID: dict[str, str] = {
    **{k: _cid(CORE_POINT_TYPES_SCHEME, f"core:{k}") for k in (
        "Point", "statement", "vision", "goal", "plan", "strategy",
        "target", "decision", "observation", "hypothesis",
    )},
    **{f"core:{k}": _cid(CORE_POINT_TYPES_SCHEME, f"core:{k}") for k in (
        "Point", "statement", "vision", "goal", "plan", "strategy",
        "target", "decision", "observation", "hypothesis",
    )},
    "rationale": _cid(CORE_POINT_TYPES_SCHEME, "agent-ops:rationale"),
    "agent-ops:rationale": _cid(CORE_POINT_TYPES_SCHEME, "agent-ops:rationale"),
    "contentPerformance": _cid(CORE_POINT_TYPES_SCHEME, "marketing:contentPerformance"),
    "marketing:contentPerformance": _cid(CORE_POINT_TYPES_SCHEME, "marketing:contentPerformance"),
    "estimate": _cid(CORE_POINT_TYPES_SCHEME, "pm:estimate"),
    "pm:estimate": _cid(CORE_POINT_TYPES_SCHEME, "pm:estimate"),
    "retrospective": _cid(CORE_POINT_TYPES_SCHEME, "pm:retrospective"),
    "pm:retrospective": _cid(CORE_POINT_TYPES_SCHEME, "pm:retrospective"),
    "technicalDebt": _cid(CORE_OBJECT_TYPES_SCHEME, "dev:technicalDebt"),
    "dev:technicalDebt": _cid(CORE_OBJECT_TYPES_SCHEME, "dev:technicalDebt"),
    "other": CORE_OTHER_CONCEPT_ID,
    "core:other": CORE_OTHER_CONCEPT_ID,
}

EVENT_KIND_TO_CONCEPT_ID: dict[str, str] = {
    **{k: _cid(CORE_EVENT_TYPES_SCHEME, f"core:{k}") for k in (
        "Event", "milestone", "friction", "documentCreated", "extraction",
        "decision", "review", "sessionCaptured", "AgentSession", "deployment",
        "humanApproval", "pointAdded", "occurrence", "turn", "roleCreated",
        "meeting", "experiment",
    )},
    **{f"core:{k}": _cid(CORE_EVENT_TYPES_SCHEME, f"core:{k}") for k in (
        "Event", "milestone", "friction", "documentCreated", "extraction",
        "decision", "review", "sessionCaptured", "AgentSession", "deployment",
        "humanApproval", "pointAdded", "occurrence", "turn", "roleCreated",
        "meeting", "experiment",
    )},
    "dev:deployment": _cid(CORE_EVENT_TYPES_SCHEME, "core:deployment"),
    "ruleRevised": _cid(CORE_EVENT_TYPES_SCHEME, "agent-ops:ruleRevised"),
    "agent-ops:ruleRevised": _cid(CORE_EVENT_TYPES_SCHEME, "agent-ops:ruleRevised"),
    **{k: _cid(CORE_EVENT_TYPES_SCHEME, f"dev:{k}") for k in (
        "prOpened", "prReviewed", "prMerged", "prClosed",
        "incidentDeclared", "incidentResolved",
    )},
    **{f"dev:{k}": _cid(CORE_EVENT_TYPES_SCHEME, f"dev:{k}") for k in (
        "prOpened", "prReviewed", "prMerged", "prClosed",
        "incidentDeclared", "incidentResolved",
    )},
    "valuationMark": _cid(CORE_EVENT_TYPES_SCHEME, "portfolio:valuationMark"),
    "portfolio:valuationMark": _cid(CORE_EVENT_TYPES_SCHEME, "portfolio:valuationMark"),
    **{k: _cid(CORE_EVENT_TYPES_SCHEME, f"pm:{k}") for k in (
        "cardCreated", "cardMoved", "sprintStarted", "sprintCompleted",
        "stepStarted", "stepCompleted", "gatePassed", "gateBlocked",
    )},
    **{f"pm:{k}": _cid(CORE_EVENT_TYPES_SCHEME, f"pm:{k}") for k in (
        "cardCreated", "cardMoved", "sprintStarted", "sprintCompleted",
        "stepStarted", "stepCompleted", "gatePassed", "gateBlocked",
    )},
    **{k: _cid(CORE_EVENT_TYPES_SCHEME, f"venture:{k}") for k in (
        "disbursement", "conditionMet", "actionItemCompleted",
    )},
    **{f"venture:{k}": _cid(CORE_EVENT_TYPES_SCHEME, f"venture:{k}") for k in (
        "disbursement", "conditionMet", "actionItemCompleted",
    )},
    "other": CORE_OTHER_CONCEPT_ID,
    "core:other": CORE_OTHER_CONCEPT_ID,
}

SOURCE_KIND_TO_CONCEPT_ID: dict[str, str] = {
    **{k: _cid(CORE_SOURCE_TYPES_SCHEME, f"core:{k}") for k in (
        "Source", "T0", "T1", "T2", "T3", "T4", "document", "github_issue",
        "github_pr", "slack_message", "linear_card",
        "linear_cycle", "trello_card", "agentSession", "meeting_summary",
        "meeting_transcript", "meeting_minutes", "conversation",
        "notion_page", "notion_database_entry",
    )},
    **{f"core:{k}": _cid(CORE_SOURCE_TYPES_SCHEME, f"core:{k}") for k in (
        "Source", "T0", "T1", "T2", "T3", "T4", "document", "github_issue",
        "github_pr", "slack_message", "linear_card",
        "linear_cycle", "trello_card", "agentSession", "meeting_summary",
        "meeting_transcript", "meeting_minutes", "conversation",
        "notion_page", "notion_database_entry",
    )},
    "other": CORE_OTHER_CONCEPT_ID,
    "core:other": CORE_OTHER_CONCEPT_ID,
}

DOCUMENT_GENRE_TO_CONCEPT_ID: dict[str, str] = {
    **{k: _cid(CORE_DOCUMENT_GENRES_SCHEME, f"core:{k}") for k in (
        "Document", "research", "brief", "spec", "planDoc", "decisionDoc",
        "experimentResults", "strategyDoc", "reflectPostmortem", "transcript",
        "visionDoc", "evidenceLog", "roadmap", "handoff", "meetingNotes",
    )},
    **{f"core:{k}": _cid(CORE_DOCUMENT_GENRES_SCHEME, f"core:{k}") for k in (
        "Document", "research", "brief", "spec", "planDoc", "decisionDoc",
        "experimentResults", "strategyDoc", "reflectPostmortem", "transcript",
        "visionDoc", "evidenceLog", "roadmap", "handoff", "meetingNotes",
    )},
    **{k: _cid(CORE_DOCUMENT_GENRES_SCHEME, f"dev:{k}") for k in (
        "runbook", "deployRunbook", "architectureDoc", "apiSpec",
    )},
    **{f"dev:{k}": _cid(CORE_DOCUMENT_GENRES_SCHEME, f"dev:{k}") for k in (
        "runbook", "deployRunbook", "architectureDoc", "apiSpec",
    )},
    **{k: _cid(CORE_DOCUMENT_GENRES_SCHEME, f"marketing:{k}") for k in (
        "contentBrief", "contentCalendar", "performanceReport", "brandGuide",
    )},
    **{f"marketing:{k}": _cid(CORE_DOCUMENT_GENRES_SCHEME, f"marketing:{k}") for k in (
        "contentBrief", "contentCalendar", "performanceReport", "brandGuide",
    )},
    **{k: _cid(CORE_DOCUMENT_GENRES_SCHEME, f"product-strategy:{k}") for k in (
        "competitiveAnalysis", "marketResearch", "productSpec", "featureSpec",
    )},
    **{f"product-strategy:{k}": _cid(CORE_DOCUMENT_GENRES_SCHEME, f"product-strategy:{k}") for k in (
        "competitiveAnalysis", "marketResearch", "productSpec", "featureSpec",
    )},
    "other": CORE_OTHER_CONCEPT_ID,
    "core:other": CORE_OTHER_CONCEPT_ID,
}

TABLE_KIND_MAPS: dict[str, dict[str, str]] = {
    "object": OBJECT_KIND_TO_CONCEPT_ID,
    "subject": SUBJECT_KIND_TO_CONCEPT_ID,
    "point": POINT_KIND_TO_CONCEPT_ID,
    "event": EVENT_KIND_TO_CONCEPT_ID,
    "source": SOURCE_KIND_TO_CONCEPT_ID,
    "document": DOCUMENT_GENRE_TO_CONCEPT_ID,
}

_LOWER_TABLE_KIND_MAPS: dict[str, dict[str, str]] = {
    tbl: {k.lower(): v for k, v in mapping.items()}
    for tbl, mapping in TABLE_KIND_MAPS.items()
}

# Deterministic scheme IDs for each core Type Scheme.
SCHEME_IDS: dict[str, str] = {
    slug: deterministic_scheme_id(slug) for slug in ALL_TYPE_SCHEME_SLUGS
}


#: The snake_case kind spellings and their canonical camelCase names.
#: ``tortoise.pack_state._KIND_PROP_SPELLINGS`` is the canonical declaration
#: this mirrors; kept a local copy because this module is loaded standalone
#: under ``python3 -S`` (stdlib only) and ``pack_state`` imports the SDK.
_KIND_PROPERTY_ALIASES: tuple[tuple[str, str], ...] = (
    ("object_kind", "objectKind"),
    ("subject_kind", "subjectKind"),
    ("point_kind", "pointKind"),
    ("event_kind", "eventKind"),
    ("source_kind", "sourceKind"),
    ("document_kind", "documentKind"),
    ("action_kind", "actionKind"),
)


def kind_alias_spellings() -> tuple[str, ...]:
    """The snake_case kind spellings ``normalize_kind_aliases`` collapses."""
    return tuple(alias for alias, _ in _KIND_PROPERTY_ALIASES)


def drop_null_kind_aliases(props: dict) -> dict:
    """Drop explicit-null kind alias entries (a live ``SET`` map only).

    ``normalize_kind_aliases(..., clear_alias=True)`` leaves the alias key as
    ``None`` so a graph map-merge removes a stale snake_case property. That
    entry is not a journaled field (nor part of a returned property dict):
    strip it before a journal payload or a return value is built.
    """
    aliases = frozenset(kind_alias_spellings())
    return {k: v for k, v in props.items() if not (k in aliases and v is None)}


def normalize_kind_aliases(props: dict, *, clear_alias: bool = False) -> None:
    """Map snake_case kind spellings onto their canonical camelCase names.

    The graph stores camelCase kind properties (`pointKind`, `documentKind`,
    ...). Journal records and imported revisions may carry either spelling; a
    payload can even carry both (a revision's `point_kind` followed by a
    replacement snapshot's `pointKind`). The canonical key wins when present
    and the alias is always dropped, so a map-merge (`SET n += $s`) can never
    leave a stale snake_case property beside the canonical one (#16207).

    An explicit ``None`` names the alias property itself: it clears that
    alias and does NOT reassign the clear to the canonical key.

    With ``clear_alias=True`` the alias is kept as ``None`` instead of being
    removed from the map, so a graph map-merge (`SET n += $props`) also
    REMOVES a stale snake_case property already on the node (a null in a
    SET map deletes the property). Callers that collapse keys through
    ``snake()`` afterwards (record projection) keep the default, so both
    spellings never land on the same column.
    """
    for alias, canonical in _KIND_PROPERTY_ALIASES:
        if alias not in props:
            continue
        value = props[alias]
        if value is not None and canonical not in props:
            props[canonical] = value
        if clear_alias:
            props[alias] = None
        else:
            props.pop(alias)


def _normalize_type_ids(props: dict, *, axes: tuple[str, ...] = ("kind", "genre")) -> None:
    # The record and graph accept both spellings. Normalize before inference
    # adds a camelCase ID that could shadow an explicit snake_case one.
    for axis in axes:
        canonical, alias = f"{axis}ConceptId", f"{axis}_concept_id"
        # A blank ID supplies no assignment. Leaving it in the property map
        # both suppresses inference and clears the node without its edge.
        for key in (canonical, alias):
            value = props.get(key)
            if value is None or (isinstance(value, str) and not value.strip()):
                props.pop(key, None)
            elif isinstance(value, str):
                props[key] = value.strip()
        if alias in props:
            props.setdefault(canonical, props.pop(alias))


def explicit_type_ids(props: dict, inferred: object = None) -> dict[str, str]:
    """Unmarked journal IDs are explicit, including same-value assignments (#16191)."""
    pins = {}
    for axis in ("kind", "genre"):
        if isinstance(inferred, list) and axis in inferred:
            continue
        for key in (f"{axis}ConceptId", f"{axis}_concept_id"):
            value = props.get(key)
            if isinstance(value, str) and value.strip():
                pins[axis] = value.strip()
                break
    return pins


def resolve_kind_concept_id(
    raw_kind: str | None,
    *,
    table: str | None = None,
    entity_label: str | None = None,
    concept_cache: Any = None,
    fallback_to_other: bool = True,
) -> str | None:
    """Resolve a legacy *raw_kind* string to its deterministic Concept ID.

    When *concept_cache* is provided, custom-pack and runtime SKOS Concepts
    (slug, ``prefLabel``, or ``altLabels``) resolve to their real Concept ID
    before falling back. Unrecognized non-empty strings return
    :data:`CORE_OTHER_CONCEPT_ID` when *fallback_to_other* is ``True``, or
    ``None`` when ``False`` (so live writes never stamp ``core:other`` onto
    valid custom/runtime sub-kinds or unmapped strings).
    """
    if not isinstance(raw_kind, str):
        return None
    cleaned = raw_kind.strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    tbl = table or (_LABEL_TO_TABLE.get(entity_label or "") if entity_label else None)
    if tbl and tbl in TABLE_KIND_MAPS:
        hit = TABLE_KIND_MAPS[tbl].get(cleaned) or _LOWER_TABLE_KIND_MAPS[tbl].get(lowered)
        if hit is not None:
            return hit
    else:
        for tbl_key in ("object", "subject", "point", "event", "source", "document"):
            hit = (
                TABLE_KIND_MAPS[tbl_key].get(cleaned)
                or _LOWER_TABLE_KIND_MAPS[tbl_key].get(lowered)
            )
            if hit is not None:
                return hit
    if concept_cache is not None:
        target_scheme = _TABLE_DEFAULT_SCHEME.get(tbl) if tbl else None
        target_scheme_id = SCHEME_IDS.get(target_scheme) if target_scheme else None

        def _exact_slug_or_pref(hits: tuple[Any, ...], candidate: str) -> str | None:
            cand_lower = candidate.strip().lower()
            for rec in hits:
                if str(getattr(rec, "slug", "")).strip().lower() == cand_lower:
                    return rec.id
            for rec in hits:
                if str(getattr(rec, "pref_label", "")).strip().lower() == cand_lower:
                    return rec.id
            return None

        cache_hits = concept_cache.resolve_by_label(
            cleaned, scheme_id=target_scheme_id, include_deprecated=True,
        )
        matched = _exact_slug_or_pref(cache_hits, cleaned)
        if matched is not None:
            return matched
        if ":" not in cleaned:
            core_cand = f"core:{cleaned}"
            pref_hits = concept_cache.resolve_by_label(
                core_cand, scheme_id=target_scheme_id, include_deprecated=True,
            )
            matched = _exact_slug_or_pref(pref_hits, core_cand)
            if matched is not None:
                return matched
    return CORE_OTHER_CONCEPT_ID if fallback_to_other else None
