"""Open, standards-aligned knowledge graph export serializers (#15704).

Converts Tortoise's normalized logical graph snapshot (from either Postgres
System-of-Record ``export_snapshot_from_record`` or FalkorDB
``hosted_backup.dump_graph``) into:

1. **JSON-LD 1.1** (``serialize_jsonld``) — self-contained document with full
   inline ``@context`` so every export works 100% offline.
2. **Turtle / RDF-star reification** (``serialize_turtle_star``) — deterministic
   Turtle representation with reified ``rdf:Statement`` / ``tortoise:Operator``
   resources, compatible with standard RDF 1.1/1.2 parsers (including
   ``rdflib>=7.6``) and SPARQL engines.

Canonical Namespace IRI (Owner Approved): ``https://premiselabs.ai/ns/tortoise/v3#``

Security & hygiene invariants:
- Strips internal runtime/cache fields (``embedding``, ``embedding_vec``,
  ``_searchText``, ``msg_alpha``, ``msg_beta``, ``GraphEvent`` logs, raw binary
  bytes, and any ``_``/``__``-prefixed internal property).
- Redacts credential patterns by default via ``tortoise.security.redact_secrets``
  (CLI may pass ``redact=False``; hosted API never disables redaction).
- Deterministic output ordering so identical graphs serialize byte-identically.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

import yaml

from tortoise.live import DRAFT_STATUS, TERMINAL_EXCLUDED_STATUSES, is_position_ended

# ⛔ ONE SPELLING OF THE HEAL-WATERMARK KEY. `projection` states the rule the previous
# literal violated verbatim: "Two spellings of this string is how the second one goes
# stale silently" (`projection/__init__.py:2110`). The old literal here was
# `event_id_identity_heal_v1`, which matches NO key any writer stamps — the canonical
# value is `EVENT_ID_IDENTITY_HEAL_META_KEY = "event_id_canonical_v1"` — so the entry
# never matched and could never be maintained.
from tortoise.projection import EVENT_ID_IDENTITY_HEAL_META_KEY
from tortoise.security import redact_secrets

# ── Canonical & Standard Namespace IRIs ──────────────────────────────────────

TORTOISE_NS = "https://premiselabs.ai/ns/tortoise/v3#"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS_NS = "http://www.w3.org/2000/01/rdf-schema#"
OWL_NS = "http://www.w3.org/2002/07/owl#"
XSD_NS = "http://www.w3.org/2001/XMLSchema#"
PROV_NS = "http://www.w3.org/ns/prov#"
PAV_NS = "http://purl.org/pav/"
SCHEMA_NS = "https://schema.org/"
BIBO_NS = "http://purl.org/ontology/bibo/"
TIME_NS = "http://www.w3.org/2006/time#"
FOAF_NS = "http://xmlns.com/foaf/0.1/"
ORG_NS = "http://www.w3.org/ns/org#"
DCTERMS_NS = "http://purl.org/dc/terms/"
PREMIS_NS = "http://www.loc.gov/premis/rdf/v3/"
SKOS_NS = "http://www.w3.org/2004/02/skos/core#"

PREFIXES: dict[str, str] = {
    "tortoise": TORTOISE_NS,
    "rdf": RDF_NS,
    "rdfs": RDFS_NS,
    "owl": OWL_NS,
    "xsd": XSD_NS,
    "prov": PROV_NS,
    "pav": PAV_NS,
    "schema": SCHEMA_NS,
    "bibo": BIBO_NS,
    "time": TIME_NS,
    "foaf": FOAF_NS,
    "org": ORG_NS,
    "dcterms": DCTERMS_NS,
    "premis": PREMIS_NS,
    "skos": SKOS_NS,
}

# ── Internal-cache / bookkeeping exclusion tables ────────────────────────────

INTERNAL_STRIP_PROPS: frozenset[str] = frozenset({
    "embedding",
    "embedding_vec",
    "embedding_verbatim",
    "embedding_repair_failed_at",
    "_searchText",
    "_search_text",
    "msg_alpha",
    "msg_beta",
    "back_msg_alpha",
    "back_msg_beta",
    "raw_bytes",
    "content_bytes",
    "binary_bytes",
    "document_bytes",
    "ep_dirty",
    "ep_dirty_at",
    "__dump_id",
    "_graph_id",
    "_nid",
    "cache_tier",
    "search_keys",
    "searchKeys",
    "dedup_candidate",
    "dedup_method",
    "dedup_similarity",
    "dedup_target_id",
    "dedup_reviewed",
    "temporal_candidate",
    "temporal_target_ids",
    "temporal_target_id",
    "temporal_replacement",
    "temporal_reviewed",
})

INTERNAL_BOOKKEEPING_LABELS: frozenset[str] = frozenset({
    "GraphEvent",
    "GraphEventMeta",
    "TeamMeta",
    "EpMeta",
    "PackSelection",
    "OnboardingState",
    "OnboardingStep",
    "Batch",
    "PackInstall",
    "PackManifest",
})

_SKIP_META_KEYS: frozenset[str] = frozenset({
    "point_fts_v2",
    "event_fts_v2",
    EVENT_ID_IDENTITY_HEAL_META_KEY,
    "skos_revision",
})

_NON_LIVE_STATUSES: frozenset[str] = frozenset(TERMINAL_EXCLUDED_STATUSES) | {
    DRAFT_STATUS,
    "deleted",
    "removed",
}

_EPISODIC_EVENT_KINDS: frozenset[str] = frozenset({
    "turn",
    "sessionCaptured",
    "AgentSession",
})

_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$"
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: Turtle PN_LOCAL as this serializer may EMIT it: a legal first char, then any
#: number of legal inner chars, but ⛔ no trailing `.` — Turtle forbids it, and
#: emitting `tortoise:foo.` makes the whole document unparseable.
_PN_LOCAL = re.compile(r"^[A-Za-z_](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?$")

_LABEL_PRIORITY: tuple[str, ...] = (
    "Point",
    "Subject",
    "Object",
    "Event",
    "Source",
    "Session",
    "ConceptScheme",
    "Concept",
)


# ── Helpers: cleaning, redaction, IRIs ───────────────────────────────────────


def _is_internal_prop(key: str) -> bool:
    return key in INTERNAL_STRIP_PROPS or key.startswith("_")


def _strip_and_redact_value(
    value: Any,
    *,
    redact: bool,
    counts: dict[str, int],
) -> Any:
    """Strip binary/internal data and optionally run ``redact_secrets``."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, str):
        if not redact:
            return value
        redacted, c = redact_secrets(value)
        for kind, n in c.items():
            counts[kind] = counts.get(kind, 0) + n
        return redacted
    if isinstance(value, list | tuple):
        out_list = []
        for item in value:
            cleaned = _strip_and_redact_value(item, redact=redact, counts=counts)
            if cleaned is not None:
                out_list.append(cleaned)
        return out_list
    if isinstance(value, Mapping):
        out_dict: dict[str, Any] = {}
        for k in sorted(value.keys(), key=str):
            ks = str(k)
            if _is_internal_prop(ks):
                continue
            cleaned = _strip_and_redact_value(value[k], redact=redact, counts=counts)
            if cleaned is not None:
                out_dict[ks] = cleaned
        return out_dict
    text = str(value)
    if redact:
        redacted, c = redact_secrets(text)
        for kind, n in c.items():
            counts[kind] = counts.get(kind, 0) + n
        return redacted
    return text


def _primary_label(labels: Iterable[str]) -> str:
    label_set = set(labels)
    for candidate in _LABEL_PRIORITY:
        if candidate in label_set:
            return candidate
    if label_set:
        return sorted(label_set)[0]
    return "Entity"


def _canonical_node_key(label: str, props: Mapping[str, Any], dump_id: Any) -> str:
    if label == "Event":
        for k in ("id", "eventId", "event_id"):
            val = props.get(k)
            if isinstance(val, str) and val:
                return val
    elif label == "Source":
        for k in ("id", "url", "canonicalUrl", "canonical_url"):
            val = props.get(k)
            if isinstance(val, str) and val:
                return val
    elif label in ("Subject", "Object"):
        for k in ("id", "name"):
            val = props.get(k)
            if isinstance(val, str) and val:
                return val
    else:
        for k in ("id", "slug", "name"):
            val = props.get(k)
            if isinstance(val, str) and val:
                return val
    return f"node-{dump_id}"


def _node_iri(label: str, canonical_key: str) -> str:
    return f"{TORTOISE_NS}node/{quote(label, safe='A-Za-z0-9._~-')}/{quote(canonical_key, safe='A-Za-z0-9._~-')}"


def _scheme_iri(scheme_id: str) -> str:
    return _node_iri("ConceptScheme", scheme_id)


def _concept_iri(concept_id: str) -> str:
    return _node_iri("Concept", concept_id)


def _pack_iri(namespace: str) -> str:
    return f"{TORTOISE_NS}pack/{quote(namespace, safe='A-Za-z0-9._~-')}"


def _is_safe_http_uri(val: Any) -> bool:
    if not isinstance(val, str) or not val:
        return False
    if any(ch.isspace() or ch in '<>"{}|\\^`' for ch in val):
        return False
    parsed = urlsplit(val)
    return parsed.scheme in ("http", "https", "urn") and (
        bool(parsed.netloc) or parsed.scheme == "urn"
    )


def _is_type_pin(labels: Iterable[str], props: Mapping[str, Any]) -> bool:
    """Private SKOS assignments can outlive the owner in the cache.

    A pin can identify a session even when no owner remains to filter.
    Only a full native dump needs this state for restoring future edits.
    """
    key = props.get("key")
    return "Meta" in labels and isinstance(key, str) and key.startswith((
        "skos:Point:", "skos:Source:", "skos:SourceEdit:", "skos:Subject:",
        "skos:Object:", "skos:Event:", "skos:Document:",
    ))


def _is_bookkeeping_node(labels: Iterable[str], props: Mapping[str, Any]) -> bool:
    label_set = set(labels)
    if label_set & INTERNAL_BOOKKEEPING_LABELS or _is_type_pin(label_set, props):
        return True
    if "Meta" in label_set and props.get("key") in _SKIP_META_KEYS:  # noqa: SIM103
        return True
    return False


def _is_non_live_node(props: Mapping[str, Any]) -> bool:
    status = props.get("status")
    if isinstance(status, str) and status.lower() in _NON_LIVE_STATUSES:
        return True
    if props.get("outdated") is True:
        return True
    if is_position_ended(
        is_closed=props.get("isClosed") or props.get("is_closed"),
        stage_slot=props.get("stage_slot") or props.get("stageSlot"),
    ):
        return True
    for k in ("expiredAt", "expired_at", "supersededAt", "superseded_at"):
        val = props.get(k)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _is_episodic_node(labels: Iterable[str], props: Mapping[str, Any]) -> bool:
    """Does this node belong to the episodic layer (``--exclude-episodic``)?

    ⛔ THE ``Session`` LABEL IS NOT THE ANSWER BY ITSELF. ``is_episodic`` is the
    quota/exemption discriminator recorded on Point, Event, Source **and Session**
    (`docs/ONTOLOGY.md` §"is_episodic"; `commit_schema.py` — "the Session's own
    ``is_episodic`` flag is the QUOTA discriminator"), so a Session that does not
    carry it is NOT episodic and ``--exclude-episodic``, documented as "exclude
    episodic Sessions", must keep it. A blanket ``True`` for the label dropped
    every Session the flag exists to distinguish — the flag was never consulted
    for the one label the docs name it on.
    """
    label_set = set(labels)
    if props.get("is_episodic") is True or props.get("isEpisodic") is True:
        return True
    if "Event" in label_set:
        ek = props.get("eventKind") or props.get("event_kind")
        if ek in _EPISODIC_EVENT_KINDS:
            return True
        # Both hosted feeds can carry the only remaining turn discriminator
        # in a creation or revision payload after the owner leaves the cache.
        payload = props.get("payload")
        if str(props.get("type")).startswith("Point") and isinstance(payload, Mapping):
            return _is_episodic_node(("Point",), payload)
    if "Point" in label_set:
        # ⛔ `kind` is the EXPORT-SHAPED spelling of `pointKind`: the hosted
        # snapshot builder renames it (`tortoise/hosted_api.py`,
        # `_export_graph_snapshot`) before `_filter_tortoise_export_snapshot`
        # consults this predicate, so a `pointKind`-only read made
        # `exclude_episodic` a silent no-op for turn Points on the `tortoise`
        # format while the jsonld/turtle paths filtered correctly (review P1).
        pk = (
            props.get("pointKind")
            or props.get("point_kind")
            or props.get("kind")
        )
        if pk == "turn":
            return True
    if "Source" in label_set:
        sk = props.get("sourceKind") or props.get("source_kind")
        url = str(props.get("url") or "")
        # `session:` IS the canonical capture spelling (`sdk.py` 
        # `url = f"session:{session_id}"`; `cache_projection` names
        # `_EPISODIC_SOURCE_URL_PREFIX = "session:"`); `session://` is the older
        # spelling that `session:` already covers. A session-stub Source left with
        # a legacy `document` sourceKind must still be excluded, or its `url`
        # leaks the excluded session id into every export arm.
        if sk == "agentSession" or url.startswith("session:"):
            return True
    return False


def _extract_pack_config_from_nodes(
    raw_nodes: Iterable[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Fallback pack_config extraction when a snapshot carries PackInstall/PackManifest nodes."""
    installs: list[dict[str, Any]] = []
    manifests: dict[str, str] = {}
    for n in raw_nodes:
        labels = set(n.get("labels") or ())
        props = n.get("props") or {}
        if "PackManifest" in labels:
            ns = props.get("namespace")
            ym = props.get("yaml")
            if isinstance(ns, str) and ns and isinstance(ym, str):
                manifests[ns] = ym
        elif "PackInstall" in labels:
            ns = props.get("namespace")
            if isinstance(ns, str) and ns:
                status = props.get("status") or "active"
                installs.append({
                    "namespace": ns,
                    "version": props.get("version") or "0.1.0",
                    "activated": status == "active",
                    "status": status if status in ("active", "disabled", "removed") else "disabled",
                    "source": props.get("source"),
                })
    if not installs:
        return None
    packs = []
    for rec in sorted(installs, key=lambda r: str(r["namespace"])):
        ns = rec["namespace"]
        packs.append({
            "namespace": ns,
            "version": rec["version"],
            "activated": rec["activated"],
            "status": rec["status"],
            "yaml": manifests.get(ns) if rec.get("source") == "custom" or ns in manifests else None,
        })
    return {"schema_version": 1, "packs": packs}


def _compute_end_state(props: Mapping[str, Any], *, is_event: bool = False) -> str:
    """Compute #4.7 three-state end: 'open' | 'known' | 'unknown'."""
    end_val = props.get("endedAt") if is_event else None
    if end_val is None:
        end_val = props.get("validTo") or props.get("valid_to")
    prec = props.get("validToPrecision") or props.get("valid_to_precision")
    if prec == "unknown":
        return "unknown"
    if isinstance(end_val, str) and end_val.strip():
        if _ISO_DATETIME_RE.match(end_val.strip()) or _ISO_DATE_RE.match(end_val.strip()):
            return "known"
        return "unknown"
    return "open"


def _normalize_props_for_node(props: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize snake/camel aliases cleanly while keeping canonical properties."""
    out = dict(props)
    alias_pairs = (
        ("point_kind", "pointKind"),
        ("subject_kind", "subjectKind"),
        ("object_kind", "objectKind"),
        ("event_kind", "eventKind"),
        ("source_kind", "sourceKind"),
        ("document_kind", "documentKind"),
        ("valid_from", "validFrom"),
        ("valid_to", "validTo"),
        ("valid_from_precision", "validFromPrecision"),
        ("valid_to_precision", "validToPrecision"),
        ("created_at", "createdAt"),
        ("updated_at", "updatedAt"),
        ("expired_at", "expiredAt"),
        ("superseded_at", "supersededAt"),
        ("superseded_by", "supersededBy"),
        ("started_at", "startedAt"),
        ("ended_at", "endedAt"),
        ("captured_at", "capturedAt"),
        ("ingested_at", "ingestedAt"),
        ("content_hash", "contentHash"),
        ("canonical_url", "canonicalUrl"),
        ("external_id", "externalId"),
        ("source_date", "sourceDate"),
        ("credibility_tier", "credibilityTier"),
        ("authored_by", "authoredBy"),
        ("owned_by", "ownedBy"),
        ("managed_by", "managedBy"),
        ("event_id", "eventId"),
        ("session_id", "sessionId"),
        ("source_path", "sourcePath"),
        ("goal_state", "goalState"),
        ("kind_concept_id", "kindConceptId"),
        ("genre_concept_id", "genreConceptId"),
        ("scheme_id", "schemeId"),
        ("pref_label", "prefLabel"),
        ("alt_labels", "altLabels"),
        ("scope_note", "scopeNote"),
        ("pack_id", "packId"),
        ("governance_mode", "governanceMode"),
    )
    for snake_k, camel_k in alias_pairs:
        if snake_k in out and camel_k not in out:
            out[camel_k] = out.pop(snake_k)
        elif snake_k in out and camel_k in out:
            out.pop(snake_k)
    return out


# ── Snapshot Normalization ───────────────────────────────────────────────────


# ── Episodic-session reference scrubbing (--exclude-episodic) ────────────────

_EPISODIC_SESSION_URI_PREFIXES = ("session:", "agent-session://")

_EPISODIC_SESSION_IDENTITY_PROPS = ("sessionId", "session_id", "source_session")

_EPISODIC_SESSION_REF_PROPS = (
    "extractedFrom",
    "extractedFromAll",
    "sourceVersionTransit",
    # The OTHER provenance pointer: `graph_census.PROVENANCE_POINTER_PROPS`
    # names exactly `("provenanceSource", "extractedFrom")`, and capture stamps
    # it with `source_id = f"session:{session_id}"` (sdk.py / entities.py).
    "provenanceSource",
)


def _iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)


def _is_session_uri_like(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.strip().startswith(_EPISODIC_SESSION_URI_PREFIXES)
    )


def _session_ref_identities(value: str) -> set[str]:
    """Return a session ref plus its bare-id spelling (fragments stripped)."""
    v = value.strip()
    out = {v}
    base = v.split("#", 1)[0]
    if base and base != v:
        out.add(base)
    for prefix in _EPISODIC_SESSION_URI_PREFIXES:
        if v.startswith(prefix):
            rest = v[len(prefix):].lstrip("/")
            if rest:
                out.add(rest)
                rest_base = rest.split("#", 1)[0]
                if rest_base:
                    out.add(rest_base)
            break
    return out


def _add_episodic_session_ref(refs: set[str], value: Any) -> None:
    """Record a session id/URL and its bare-id spelling for exact matching."""
    if not isinstance(value, str):
        return
    v = value.strip()
    if not v:
        return
    refs.update(_session_ref_identities(v))


def _add_session_uri_fields(
    refs: set[str], props: Mapping[str, Any]
) -> None:
    """Record only session-scheme URLs (never ordinary document citations)."""
    for key in ("url", "canonicalUrl", "canonical_url"):
        if _is_session_uri_like(props.get(key)):
            _add_episodic_session_ref(refs, props.get(key))
    for key in ("urlAliases", "url_aliases"):
        aliases = props.get(key)
        if isinstance(aliases, (list, tuple, set)):
            for item in aliases:
                if _is_session_uri_like(item):
                    _add_episodic_session_ref(refs, item)


def _nested_session_refs(value: Any) -> Iterable[str]:
    """Session refs carried NESTED under an event ``payload`` etc.

    Hosted feed events store `source_session`/`sessionId` inside their nested
    `payload` (`sdk.py` `PointRevised`), so a top-level-only read misses them.
    Identity props yield their values directly; ref props yield only
    session-scheme strings (ordinary citations are not sessions).
    """
    if isinstance(value, Mapping):
        for k, v in value.items():
            if k in _EPISODIC_SESSION_IDENTITY_PROPS:
                yield from _iter_strings(v)
            elif k in _EPISODIC_SESSION_REF_PROPS:
                for s in _iter_strings(v):
                    if _is_session_uri_like(s):
                        yield s
            yield from _nested_session_refs(v)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _nested_session_refs(item)


def _collect_episodic_session_refs(
    raw_nodes: Iterable[Mapping[str, Any]],
) -> tuple[set[str], set[str]]:
    """Collect ``(excluded, kept)`` session reference identities.

    Excluded refs come from excluded episodic nodes and from session-scheme
    references on surviving nodes whose session is not a kept non-episodic
    Session/Source. Ordinary document URLs are never collected: an excluded
    episodic ``:Source`` may be an external document, and a durable Point's
    citation of that URL must survive (``cache_projection`` notes
    ``is_episodic=True`` is stamped on document Sources too).

    An excluded **Session's own** identity outranks a surviving Source that
    happens to share the id; a *reference* an excluded Point/Event merely
    carries does NOT delete a kept Session/Source's own identity.
    """
    excluded: set[str] = set()
    excluded_session_owned: set[str] = set()
    kept: set[str] = set()
    records: list[tuple[set[str], Mapping[str, Any], bool]] = []
    for raw_node in raw_nodes:
        labels = [str(l) for l in (raw_node.get("labels") or ())]  # noqa: E741
        props = raw_node.get("props") or {}
        if not isinstance(props, Mapping):
            props = {}
        records.append((set(labels), props, _is_episodic_node(labels, props)))

    # Pass 1: identities named by excluded episodic nodes. A Session node's
    # own id/urls are SESSION-OWNED (they outrank a surviving collision); the
    # same props on an excluded Point/Event are only references.
    for label_set, props, episodic in records:
        if not episodic:
            continue
        is_session = "Session" in label_set
        target = excluded_session_owned if is_session else excluded
        for key in _EPISODIC_SESSION_IDENTITY_PROPS:
            _add_episodic_session_ref(target, props.get(key))
        for key in _EPISODIC_SESSION_REF_PROPS:
            for s in _iter_strings(props.get(key)):
                if _is_session_uri_like(s):
                    _add_episodic_session_ref(target, s)
        for nested in _nested_session_refs(props):
            _add_episodic_session_ref(target, nested)
        if is_session:
            _add_episodic_session_ref(target, props.get("id"))
        _add_session_uri_fields(target, props)

    # Pass 2: identities owned by surviving non-episodic Sessions/Sources.
    for label_set, props, episodic in records:
        if episodic or not (label_set & {"Session", "Source"}):
            continue
        if "Session" in label_set:
            _add_episodic_session_ref(kept, props.get("id"))
        if "Source" in label_set:
            # A surviving Source's ``sessionId`` is a legitimate DOCUMENT
            # coordinate, not episodic provenance.
            for key in _EPISODIC_SESSION_IDENTITY_PROPS:
                _add_episodic_session_ref(kept, props.get(key))
        _add_session_uri_fields(kept, props)
    # An excluded SESSION's own identity wins over a surviving Source that
    # shares the id (compare by IDENTITY, not exact string — a surviving
    # `url: session:<id>` would otherwise keep the prefixed spelling and shield
    # the refs). A bare reference carried by an excluded non-Session node does
    # NOT erase a kept Session/Source's identity.
    kept = {
        k for k in kept
        if not (_session_ref_identities(k) & excluded_session_owned)
    }
    kept_ids = {i for k in kept for i in _session_ref_identities(k)}
    if kept_ids:
        excluded = {
            k for k in excluded
            if not (_session_ref_identities(k) & kept_ids)
        }
    excluded |= excluded_session_owned

    # Pass 3: session-scheme refs on surviving nodes identify episodic sessions
    # unless a kept Session/Source owns that identity.
    for _label_set, props, episodic in records:
        if episodic:
            continue
        for key in (
            *_EPISODIC_SESSION_IDENTITY_PROPS,
            *_EPISODIC_SESSION_REF_PROPS,
        ):
            for s in _iter_strings(props.get(key)):
                if not _is_session_uri_like(s):
                    continue
                ids = _session_ref_identities(s)
                if ids & kept:
                    continue
                excluded.update(ids)
    return excluded, kept


def _is_episodic_session_ref(
    value: Any, excluded_refs: set[str], kept_refs: set[str]
) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v:
        return False
    ids = _session_ref_identities(v)
    if ids & kept_refs:
        return False
    if ids & excluded_refs:
        return True
    return _is_session_uri_like(v)


_EPISODIC_SESSION_ALIAS_PROPS = ("urlAliases", "url_aliases")

#: URI-bearing fields that can carry a session ref. Mirrors
#: `_add_session_uri_fields` on the STRIP side: a surviving Event payload or
#: Source alias naming an excluded session must lose it, while a document URL
#: (`_is_episodic_session_ref` is False for it) survives.
_EPISODIC_SESSION_URI_PROPS = (
    "url",
    "uri",
    "canonicalUrl",
    "canonical_url",
    "sourceKey",
    "source_key",
    "source",
)

_EPISODIC_SESSION_URI_OR_ALIAS_PROPS = (
    *_EPISODIC_SESSION_URI_PROPS, *_EPISODIC_SESSION_ALIAS_PROPS
)


def _transit_entry_is_episodic_session(
    entry: Any, excluded_refs: set[str], kept_refs: set[str]
) -> bool:
    if isinstance(entry, str):
        return _is_episodic_session_ref(entry, excluded_refs, kept_refs)
    if isinstance(entry, Mapping):
        # BOTH keys and values: a mapping keyed by the session URI
        # (`extractedFrom: {"session:<id>": "sha"}`) leaks the id as a key.
        for k, v in entry.items():
            if isinstance(k, str) and _is_episodic_session_ref(
                k, excluded_refs, kept_refs
            ):
                return True
            if _is_episodic_session_ref(v, excluded_refs, kept_refs):
                return True
        return False
    if isinstance(entry, (list, tuple)):
        if not entry:
            return False
        return _transit_entry_is_episodic_session(
            entry[0], excluded_refs, kept_refs
        )
    return False


def _scrub_nested(
    value: Any, excluded_refs: set[str], kept_refs: set[str]
) -> None:
    """Recurse through containers the way `_iter_strings` COLLECTS.

    A list-of-lists-of-dicts or a tuple-nested dict would otherwise escape
    the scrub (the collector walks all of them).
    """
    if isinstance(value, dict):
        _strip_episodic_session_provenance(value, excluded_refs, kept_refs)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _scrub_nested(item, excluded_refs, kept_refs)


def _drop_episodic_session_values(
    props: dict[str, Any], key: str,
    excluded_refs: set[str], kept_refs: set[str],
) -> None:
    """Drop a scalar session ref, or filter a container of them."""
    if key not in props:
        return
    val = props[key]
    if isinstance(val, (list, tuple, set)):
        kept_values = [
            x for x in val
            if not _is_episodic_session_ref(x, excluded_refs, kept_refs)
        ]
        if not kept_values:
            props.pop(key, None)
        elif isinstance(val, tuple):
            props[key] = tuple(kept_values)
        elif isinstance(val, set):
            props[key] = set(kept_values)
        else:
            props[key] = kept_values
    elif _is_episodic_session_ref(val, excluded_refs, kept_refs):
        props.pop(key, None)


def _strip_episodic_session_provenance(
    props: dict[str, Any],
    excluded_refs: set[str],
    kept_refs: set[str],
) -> None:
    """Remove episodic-session provenance from a surviving node/edge's props.

    Identity props (``sessionId``/``source_session``) are dropped when they
    name an excluded episodic session, as are session-scheme URI fields
    (``url``/``urlAliases``/...). List-valued ref properties
    (``extractedFrom``, ``extractedFromAll``, ``sourceVersionTransit``) and
    the scalar ``provenanceSource`` pointer are FILTERED rather than dropped
    wholesale so ordinary non-session citations survive; the key is removed
    only when nothing remains.
    """
    for key in list(props.keys()):
        if key in _EPISODIC_SESSION_REF_PROPS:
            val = props[key]
            if isinstance(val, list):
                filtered = [
                    entry for entry in val
                    if not _transit_entry_is_episodic_session(
                        entry, excluded_refs, kept_refs
                    )
                ]
                if filtered:
                    props[key] = filtered
                    for entry in filtered:
                        _scrub_nested(entry, excluded_refs, kept_refs)
                else:
                    props.pop(key, None)
            elif isinstance(val, tuple):
                filtered_tuple = tuple(
                    entry for entry in val
                    if not _transit_entry_is_episodic_session(
                        entry, excluded_refs, kept_refs
                    )
                )
                if filtered_tuple:
                    props[key] = filtered_tuple
                    for entry in filtered_tuple:
                        _scrub_nested(entry, excluded_refs, kept_refs)
                else:
                    props.pop(key, None)
            elif _transit_entry_is_episodic_session(
                val, excluded_refs, kept_refs
            ):
                props.pop(key, None)
            else:
                _scrub_nested(val, excluded_refs, kept_refs)
            continue
        if key in _EPISODIC_SESSION_IDENTITY_PROPS or (
            key in _EPISODIC_SESSION_URI_OR_ALIAS_PROPS
        ):
            _drop_episodic_session_values(
                props, key, excluded_refs, kept_refs
            )
            continue
        # Depth-independent: a nested mapping (an event `payload`) or a tuple /
        # list of mappings carries the same identity props.
        _scrub_nested(props[key], excluded_refs, kept_refs)


def normalize_snapshot(
    snapshot: Mapping[str, Any],
    *,
    live_only: bool = False,
    exclude_episodic: bool = False,
    redact: bool = True,
) -> dict[str, Any]:
    """Normalize a ``dump_graph`` / ``export_snapshot_from_record`` snapshot.

    Strips internal caches, applies ``live_only`` and ``exclude_episodic``
    filters, redacts secrets by default, and enforces deterministic ordering
    with zero dangling edges.
    """
    redaction_counts: dict[str, int] = {}
    raw_nodes = list(snapshot.get("nodes") or ())
    raw_edges = list(snapshot.get("edges") or ())

    pack_config = snapshot.get("pack_config")
    if pack_config is None:
        pack_config = _extract_pack_config_from_nodes(raw_nodes)

    surviving_nodes: list[dict[str, Any]] = []
    dump_id_to_node: dict[Any, dict[str, Any]] = {}
    key_to_iri: dict[tuple[str, str], str] = {}

    excluded_episodic_refs: set[str] = set()
    kept_episodic_session_refs: set[str] = set()
    if exclude_episodic:
        (
            excluded_episodic_refs,
            kept_episodic_session_refs,
        ) = _collect_episodic_session_refs(raw_nodes)

    for raw_node in raw_nodes:
        labels = [str(l) for l in (raw_node.get("labels") or ())]  # noqa: E741
        raw_props = dict(raw_node.get("props") or {})
        if _is_bookkeeping_node(labels, raw_props):
            continue
        if live_only and _is_non_live_node(raw_props):
            continue
        if exclude_episodic and _is_episodic_node(labels, raw_props):
            continue

        cleaned_props: dict[str, Any] = {}
        for k in sorted(raw_props.keys(), key=str):
            ks = str(k)
            if _is_internal_prop(ks):
                continue
            val = _strip_and_redact_value(
                raw_props[k], redact=redact, counts=redaction_counts
            )
            if val is not None:
                cleaned_props[ks] = val

        cleaned_props = _normalize_props_for_node(cleaned_props)
        if exclude_episodic:
            _strip_episodic_session_provenance(
                cleaned_props,
                excluded_episodic_refs,
                kept_episodic_session_refs,
            )
        primary = _primary_label(labels)
        dump_id = raw_node.get("dump_id")
        c_key = _canonical_node_key(primary, cleaned_props, dump_id)
        iri = _node_iri(primary, c_key)

        node_entry = {
            "iri": iri,
            "primary_label": primary,
            "labels": sorted(set(labels) or {primary}),
            "key": c_key,
            "props": cleaned_props,
        }
        surviving_nodes.append(node_entry)
        if dump_id is not None:
            dump_id_to_node[dump_id] = node_entry
        key_to_iri[(primary, c_key)] = iri

    surviving_nodes.sort(key=lambda n: (n["primary_label"], n["key"], n["iri"]))

    surviving_edges: list[dict[str, Any]] = []
    for raw_edge in raw_edges:
        src_node = dump_id_to_node.get(raw_edge.get("src"))
        dst_node = dump_id_to_node.get(raw_edge.get("dst"))
        if src_node is None or dst_node is None:
            continue
        rel_type = str(raw_edge.get("type") or "related")
        raw_e_props = dict(raw_edge.get("props") or {})
        cleaned_e_props: dict[str, Any] = {}
        for k in sorted(raw_e_props.keys(), key=str):
            ks = str(k)
            if _is_internal_prop(ks):
                continue
            val = _strip_and_redact_value(
                raw_e_props[k], redact=redact, counts=redaction_counts
            )
            if val is not None:
                cleaned_e_props[ks] = val
        if exclude_episodic:
            _strip_episodic_session_provenance(
                cleaned_e_props,
                excluded_episodic_refs,
                kept_episodic_session_refs,
            )
        idx = cleaned_e_props.get("idx", 0)
        surviving_edges.append({
            "src_iri": src_node["iri"],
            "src_label": src_node["primary_label"],
            "src_key": src_node["key"],
            "dst_iri": dst_node["iri"],
            "dst_label": dst_node["primary_label"],
            "dst_key": dst_node["key"],
            "type": rel_type,
            "idx": int(idx) if isinstance(idx, int) and not isinstance(idx, bool) else 0,
            "props": cleaned_e_props,
        })

    surviving_edges.sort(
        key=lambda e: (e["src_iri"], e["type"], e["dst_iri"], e["idx"], json.dumps(e["props"], sort_keys=True))
    )

    cleaned_pack_config = None
    if isinstance(pack_config, Mapping):
        cleaned_pack_config = _strip_and_redact_value(
            pack_config, redact=redact, counts=redaction_counts
        )

    cleaned_schemes = []
    for sch in snapshot.get("skos_schemes") or ():
        if isinstance(sch, Mapping):
            c_sch = _strip_and_redact_value(sch, redact=redact, counts=redaction_counts)
            if isinstance(c_sch, dict):
                cleaned_schemes.append(_normalize_props_for_node(c_sch))
    cleaned_schemes.sort(key=lambda s: str(s.get("id") or s.get("slug") or ""))

    graph_name = _strip_and_redact_value(
        snapshot.get("graph_name") or "tortoise",
        redact=redact,
        counts=redaction_counts,
    )
    dumped_at = snapshot.get("dumped_at") or ""

    return {
        "graph_name": graph_name,
        "dumped_at": dumped_at,
        "org_id": snapshot.get("org_id"),
        "graph_id": snapshot.get("graph_id"),
        "source_store": snapshot.get("source_store") or "falkordb",
        "nodes": surviving_nodes,
        "edges": surviving_edges,
        "key_to_iri": key_to_iri,
        "pack_config": cleaned_pack_config,
        "skos_schemes": cleaned_schemes,
        "redacted": redact,
        "redaction_counts": dict(sorted(redaction_counts.items())),
        "redaction_total": sum(redaction_counts.values()),
    }


# ── Edge & Type Mapping Tables ───────────────────────────────────────────────

_SUBJECT_KIND_TYPES: dict[str, list[str]] = {
    "naturalPerson": ["foaf:Person"],
    "person": ["foaf:Person"],
    "organization": ["org:Organization", "foaf:Organization"],
    "legalPerson": ["org:Organization", "foaf:Organization"],
    "org": ["org:Organization", "foaf:Organization"],
    "team": ["org:OrganizationalUnit", "org:Organization"],
    "role": ["org:Role"],
    "agent": ["prov:SoftwareAgent"],
}

_EDGE_PREDICATES: dict[str, tuple[str, ...]] = {
    "IMPL": ("tortoise:implies",),
    "NAND": ("tortoise:contradicts",),
    "INPUT": ("tortoise:input",),
    "mitigated_by": ("tortoise:mitigatedBy",),
    "mitigates": ("tortoise:mitigates",),
    "resolves": ("tortoise:resolves",),
    "wasDerivedFrom": ("prov:wasDerivedFrom",),
    "extractedFrom": ("tortoise:extractedFrom", "prov:wasDerivedFrom"),
    "references": ("dcterms:references",),
    "hasPart": ("dcterms:hasPart",),
    "CONTAINS": ("tortoise:contains", "dcterms:hasPart"),
    "CORRECTS": ("tortoise:corrects",),
    "SUPERSEDES": ("tortoise:supersedes", "dcterms:replaces"),
    "supersedes": ("tortoise:supersedes", "dcterms:replaces"),
    "uses": ("prov:used", "schema:instrument"),
    "produces": ("schema:result", "tortoise:produces"),
    "performs": ("tortoise:performs",),
    "authoredBy": ("tortoise:authoredBy", "prov:wasAttributedTo", "dcterms:creator"),
    "ownedBy": ("tortoise:ownedBy",),
    "managedBy": ("tortoise:managedBy",),
    "memberOf": ("org:memberOf",),
    "hasMember": ("org:hasMember",),
    "holdsRole": ("org:holds",),
    "reportsTo": ("org:reportsTo",),
    "participatesIn": ("tortoise:participatesIn",),
    "related": ("tortoise:related", "schema:relatedLink"),
    "dependsOn": ("tortoise:dependsOn",),
    "aboutSubject": ("tortoise:aboutSubject", "schema:about"),
    "aboutObject": ("tortoise:aboutObject", "schema:about"),
    "aboutEvent": ("tortoise:aboutEvent", "schema:about"),
    "aboutPoint": ("tortoise:aboutPoint", "schema:about"),
    "aboutDocument": ("tortoise:aboutDocument", "schema:about"),
    "aboutAction": ("tortoise:aboutAction", "schema:about"),
    "aboutSource": ("tortoise:aboutSource", "schema:about"),
    "consideredIn": ("tortoise:consideredIn",),
    "selectedIn": ("tortoise:selectedIn",),
    "realises": ("tortoise:realises",),
    "serves": ("tortoise:serves",),
    # #15674: `uses` is an alias of `access(read)` and stored as `access`,
    # so the PROV-O alignment `uses` carried (`prov:used` / `schema:instrument`)
    # rides the canonical spelling too.
    "access": ("prov:used", "schema:instrument", "tortoise:access"),
    "BROADER": ("skos:broader",),
    "CONCEPT_BROADER": ("skos:broader",),
    "RELATED": ("skos:related",),
    "CONCEPT_RELATED": ("skos:related",),
    "EXACT_MATCH": ("skos:exactMatch",),
    "CONCEPT_EXACT_MATCH": ("skos:exactMatch",),
    "HAS_KIND": ("tortoise:hasKind",),
    "HAS_GENRE": ("tortoise:hasGenre",),
    "TAGGED": ("tortoise:tagged", "dcterms:subject"),
    "BELONGS_TO": ("tortoise:belongsTo",),
    "FOR_TEAM": ("tortoise:forTeam",),
    "SUPPORTS": ("tortoise:supports",),
    "INFORMED_BY": ("tortoise:informedBy",),
    "PRODUCES": ("tortoise:produces",),
}

_REIFIED_EDGE_TYPES: frozenset[str] = frozenset({
    "IMPL",
    "NAND",
    "INPUT",
    "mitigated_by",
    "mitigates",
    "resolves",
    "CORRECTS",
    "extractedFrom",
})

_DOCUMENT_GENRE_BIBO: dict[str, str] = {
    "research": "bibo:AcademicArticle",
    "brief": "bibo:Brief",
    "spec": "bibo:Specification",
    "decisionDoc": "bibo:Document",
    "planDoc": "bibo:Document",
    "strategyDoc": "bibo:Document",
    "visionDoc": "bibo:Document",
    "reflectPostmortem": "bibo:Report",
    "experimentResults": "bibo:Report",
    "evidenceLog": "bibo:Document",
    "handoff": "bibo:Document",
    "meetingNotes": "bibo:Note",
    "transcript": "bibo:Transcript",
    "roadmap": "bibo:Document",
}


def _rdf_types_for_node(primary: str, labels: Iterable[str], props: Mapping[str, Any]) -> list[str]:
    types: list[str] = []
    if primary == "Point":
        if props.get("is_operator") or props.get("isOperator"):
            types.extend(["tortoise:Operator", "tortoise:Point", "prov:Entity"])
        else:
            types.extend(["tortoise:Point", "prov:Entity"])
    elif primary == "Subject":
        types.extend(["tortoise:Subject", "prov:Agent"])
        sk = props.get("subjectKind")
        if isinstance(sk, str):
            short = sk.split(":")[-1]
            types.extend(_SUBJECT_KIND_TYPES.get(sk, _SUBJECT_KIND_TYPES.get(short, ())))
    elif primary == "Object":
        types.extend(["tortoise:Object", "prov:Entity", "schema:Thing"])
    elif primary == "Event":
        types.extend(["tortoise:Event", "prov:Activity", "schema:Event", "time:TemporalEntity"])
    elif primary == "Source":
        types.extend(["tortoise:Source", "prov:Entity"])
        sk = props.get("sourceKind")
        dk = props.get("documentKind")
        if sk == "document" or (isinstance(dk, str) and dk):
            types.extend(["tortoise:DocumentSource", "bibo:Document"])
            if isinstance(dk, str) and dk:
                short_dk = dk.split(":")[-1]
                mapped_bibo = _DOCUMENT_GENRE_BIBO.get(dk) or _DOCUMENT_GENRE_BIBO.get(short_dk)
                if mapped_bibo and mapped_bibo not in types:
                    types.append(mapped_bibo)
    elif primary == "Session":
        types.extend(["tortoise:Session", "prov:Activity"])
    elif primary == "ConceptScheme":
        types.extend(["skos:ConceptScheme", "tortoise:ConceptScheme"])
    elif primary == "Concept":
        types.extend(["skos:Concept", "tortoise:Concept"])
    else:
        types.append(f"tortoise:{quote(primary, safe='A-Za-z0-9_-')}")

    for lbl in sorted(set(labels)):
        if lbl not in (primary, "Point", "Subject", "Object", "Event", "Source", "Session", "ConceptScheme", "Concept"):
            types.append(f"tortoise:{quote(lbl, safe='A-Za-z0-9_-')}")

    seen: set[str] = set()
    deduped: list[str] = []
    for t in types:
        if t not in seen:
            seen.add(t)
            deduped.append(t)
    return deduped


def _jsonld_context() -> dict[str, Any]:
    """Full inline JSON-LD 1.1 @context for 100% offline standards parsing."""
    ctx: dict[str, Any] = {
        "@version": 1.1,
        "@base": TORTOISE_NS,
        **PREFIXES,
        "id": "dcterms:identifier",
        "title": "dcterms:title",
        "name": "schema:name",
        "label": "rdfs:label",
        "content": "schema:text",
        "summary": "dcterms:description",
        "description": "dcterms:description",
        "keywords": "schema:keywords",
        "topics": "dcterms:subject",
        "status": "pav:status",
        "version": "pav:version",
        "contentHash": "premis:messageDigest",
        "url": "tortoise:url",
        "retrievedFrom": {"@id": "pav:retrievedFrom", "@type": "@id"},
        "createdAt": "dcterms:created",
        "updatedAt": "dcterms:modified",
        "validFrom": "prov:generatedAtTime",
        "validTo": "prov:invalidatedAtTime",
        "startedAt": "prov:startedAtTime",
        "endedAt": "prov:endedAtTime",
        "ingestedAt": "pav:importedOn",
        "capturedAt": "tortoise:capturedAt",
        "expiredAt": "tortoise:expiredAt",
        "supersededAt": "tortoise:supersededAt",
        "supersededBy": "tortoise:supersededBy",
        "validFromPrecision": "tortoise:validFromPrecision",
        "validToPrecision": "tortoise:validToPrecision",
        "endState": "tortoise:endState",
        "pointKind": "tortoise:pointKind",
        "subjectKind": "tortoise:subjectKind",
        "objectKind": "tortoise:objectKind",
        "eventKind": "tortoise:eventKind",
        "sourceKind": "tortoise:sourceKind",
        "documentKind": "tortoise:documentKind",
        "isOperator": "tortoise:isOperator",
        "opType": "tortoise:opType",
        "direction": "tortoise:direction",
        "operatorLabel": "tortoise:operatorLabel",
        "confidence": "tortoise:confidence",
        "epAlpha": "tortoise:epAlpha",
        "epBeta": "tortoise:epBeta",
        "cCal": "tortoise:cCal",
        "posteriorAlpha": "tortoise:posteriorAlpha",
        "posteriorBeta": "tortoise:posteriorBeta",
        "baselineSource": "tortoise:baselineSource",
        "baselineAlpha": "tortoise:baselineAlpha",
        "baselineBeta": "tortoise:baselineBeta",
        "mitigationStrength": "tortoise:mitigationStrength",
        "mitigatedBy": {"@id": "tortoise:mitigatedBy", "@type": "@id"},
        "inScheme": {"@id": "skos:inScheme", "@type": "@id"},
        "hasTopConcept": {"@id": "skos:hasTopConcept", "@type": "@id"},
        "topConceptOf": {"@id": "skos:topConceptOf", "@type": "@id"},
        "prefLabel": "skos:prefLabel",
        "altLabel": "skos:altLabel",
        "definition": "skos:definition",
        "scopeNote": "skos:scopeNote",
        "notation": "skos:notation",
        "broader": {"@id": "skos:broader", "@type": "@id"},
        "exactMatch": {"@id": "skos:exactMatch", "@type": "@id"},
        "wasDerivedFrom": {"@id": "prov:wasDerivedFrom", "@type": "@id"},
        "used": {"@id": "prov:used", "@type": "@id"},
        "references": {"@id": "dcterms:references", "@type": "@id"},
        "hasPart": {"@id": "dcterms:hasPart", "@type": "@id"},
        "replaces": {"@id": "dcterms:replaces", "@type": "@id"},
        "memberOf": {"@id": "org:memberOf", "@type": "@id"},
        "subClassOf": {"@id": "rdfs:subClassOf", "@type": "@id"},
        "equivalentClass": {"@id": "owl:equivalentClass", "@type": "@id"},
        "subject": {"@id": "rdf:subject", "@type": "@id"},
        "predicate": {"@id": "rdf:predicate", "@type": "@id"},
        "object": {"@id": "rdf:object", "@type": "@id"},
    }
    return ctx


# ── Unified Semantic Model Builder ───────────────────────────────────────────


def _typed_literal_spec(key: str, value: Any) -> tuple[Any, str | None]:
    """Return (value, xsd_datatype_curie) for deterministic serialization."""
    if isinstance(value, bool):
        return value, "xsd:boolean"
    if isinstance(value, int):
        return value, "xsd:integer"
    if isinstance(value, float):
        return value, "xsd:double"
    if isinstance(value, str):
        if key in (
            "validFrom", "validTo", "createdAt", "updatedAt", "expiredAt",
            "supersededAt", "startedAt", "endedAt", "ingestedAt", "capturedAt",
            "sourceDate", "promoted_at", "rawStateAt", "mined_at",
        ):
            s = value.strip()
            if _ISO_DATETIME_RE.match(s):
                # Normalize space separator to T for strict xsd:dateTime validity.
                if len(s) > 10 and s[10] == " ":
                    s = s[:10] + "T" + s[11:]
                return s, "xsd:dateTime"
            if _ISO_DATE_RE.match(s):
                return s, "xsd:date"
        return value, None
    return json.dumps(value, sort_keys=True), None


_PROP_CURIE_MAP: dict[str, tuple[str, ...]] = {
    "id": ("dcterms:identifier", "tortoise:id"),
    "eventId": ("tortoise:eventId",),
    "name": ("schema:name", "rdfs:label"),
    "title": ("dcterms:title", "schema:name", "rdfs:label"),
    "content": ("schema:text", "tortoise:content"),
    "summary": ("dcterms:description", "tortoise:summary"),
    "description": ("dcterms:description",),
    "contentHash": ("premis:messageDigest", "tortoise:contentHash"),
    "version": ("pav:version", "tortoise:version"),
    "url": ("tortoise:url",),
    "canonicalUrl": ("tortoise:canonicalUrl",),
    "externalId": ("tortoise:externalId",),
    "sourceDate": ("tortoise:sourceDate", "dcterms:date"),
    "credibilityTier": ("tortoise:credibilityTier",),
    "status": ("pav:status", "tortoise:status"),
    "outdated": ("tortoise:outdated",),
    "pointKind": ("tortoise:pointKind",),
    "subjectKind": ("tortoise:subjectKind",),
    "objectKind": ("tortoise:objectKind",),
    "eventKind": ("tortoise:eventKind",),
    "sourceKind": ("tortoise:sourceKind",),
    "documentKind": ("tortoise:documentKind",),
    "format": ("dcterms:format", "tortoise:format"),
    "validFrom": ("tortoise:validFrom", "prov:generatedAtTime"),
    "validTo": ("tortoise:validTo", "prov:invalidatedAtTime"),
    "startedAt": ("tortoise:startedAt", "prov:startedAtTime", "schema:startDate"),
    "endedAt": ("tortoise:endedAt", "prov:endedAtTime", "schema:endDate"),
    "validFromPrecision": ("tortoise:validFromPrecision",),
    "validToPrecision": ("tortoise:validToPrecision",),
    "createdAt": ("tortoise:createdAt", "dcterms:created"),
    "ingestedAt": ("tortoise:ingestedAt", "pav:importedOn", "dcterms:created"),
    "capturedAt": ("tortoise:capturedAt", "dcterms:created"),
    "expiredAt": ("tortoise:expiredAt",),
    "updatedAt": ("tortoise:updatedAt", "dcterms:modified"),
    "supersededAt": ("tortoise:supersededAt",),
    "supersededBy": ("tortoise:supersededBy",),
    "is_operator": ("tortoise:isOperator",),
    "isOperator": ("tortoise:isOperator",),
    "op_type": ("tortoise:opType",),
    "opType": ("tortoise:opType",),
    "direction": ("tortoise:direction",),
    "label": ("tortoise:operatorLabel", "rdfs:label"),
    "confidence": ("tortoise:confidence",),
    "ep_alpha": ("tortoise:epAlpha",),
    "ep_beta": ("tortoise:epBeta",),
    "c_cal": ("tortoise:cCal",),
    "posterior_alpha": ("tortoise:posteriorAlpha",),
    "posterior_beta": ("tortoise:posteriorBeta",),
    "baseline_source": ("tortoise:baselineSource",),
    "baseline_alpha": ("tortoise:baselineAlpha",),
    "baseline_beta": ("tortoise:baselineBeta",),
    "mitigation_strength": ("tortoise:mitigationStrength",),
    "authoredBy": ("tortoise:authoredByLiteral",),
    "keywords": ("schema:keywords",),
    "topics": ("dcterms:subject",),
    "tags": ("tortoise:tag",),
    "quote": ("tortoise:quote",),
    "speaker": ("tortoise:speaker",),
    "when": ("tortoise:when",),
    "grounding": ("tortoise:grounding",),
    "goalState": ("tortoise:goalState",),
    "assessor": ("tortoise:assessor",),
    "is_episodic": ("tortoise:isEpisodic",),
    "isEpisodic": ("tortoise:isEpisodic",),
    "turn_count": ("tortoise:turnCount",),
    "harness": ("tortoise:harness",),
    "model": ("tortoise:model",),
    "actor_user_id": ("tortoise:actorUserId",),
    "prefLabel": ("skos:prefLabel", "rdfs:label"),
    "altLabels": ("skos:altLabel",),
    "definition": ("skos:definition",),
    "scopeNote": ("skos:scopeNote",),
    "slug": ("skos:notation", "tortoise:slug"),
    "role": ("tortoise:schemeRole",),
    "governanceMode": ("tortoise:governanceMode",),
    "origin": ("tortoise:conceptOrigin",),
    "packId": ("tortoise:packId",),
}


def _build_pack_resources(pack_config: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Build RDF/JSON-LD resources for active expansion packs and kind classes."""
    if not isinstance(pack_config, Mapping):
        return []
    packs = pack_config.get("packs") or ()
    resources: list[dict[str, Any]] = []
    for pack in sorted(
        (p for p in packs if isinstance(p, Mapping) and p.get("namespace")),
        key=lambda p: str(p.get("namespace")),
    ):
        ns = str(pack["namespace"])
        pack_res: dict[str, Any] = {
            "iri": _pack_iri(ns),
            "types": ["tortoise:ExpansionPack", "owl:Ontology"],
            "literals": [
                ("tortoise:packNamespace", ns, None),
                ("tortoise:packVersion", str(pack.get("version") or "0.1.0"), None),
                ("tortoise:packStatus", str(pack.get("status") or "active"), None),
                ("tortoise:packActivated", bool(pack.get("activated", True)), "xsd:boolean"),
            ],
            "links": [],
        }
        resources.append(pack_res)

        yaml_text = pack.get("yaml")
        if isinstance(yaml_text, str) and yaml_text.strip():
            try:
                parsed = yaml.safe_load(yaml_text)
            except Exception:
                parsed = None
            if isinstance(parsed, Mapping):
                ont = parsed.get("ontology") if isinstance(parsed.get("ontology"), Mapping) else {}
                if "concepts" in ont:
                    from tortoise.pack_registry import normalize_concepts_ontology

                    ont = normalize_concepts_ontology(dict(ont), ns)
                kind_defs = ont.get("kindDefs") if isinstance(ont.get("kindDefs"), Mapping) else {}
                kind_buckets = (
                    ("objectKinds", "tortoise:Object"),
                    ("pointKinds", "tortoise:Point"),
                    ("eventKinds", "tortoise:Event"),
                    ("subjectKinds", "tortoise:Subject"),
                    ("sourceKinds", "tortoise:Source"),
                    ("documentKinds", "bibo:Document"),
                )
                for bucket_key, parent_curie in kind_buckets:
                    items = ont.get(bucket_key)
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        if isinstance(item, str) and item:
                            k_name = item if ":" in item else f"{ns}:{item}"
                            k_iri = f"{TORTOISE_NS}kind/{quote(k_name, safe='A-Za-z0-9._~-')}"
                            lits_str: list[tuple[str, Any, str | None]] = [
                                ("rdfs:label", k_name, None),
                                ("dcterms:identifier", k_name, None),
                            ]
                            kd_entry = kind_defs.get(item) or kind_defs.get(k_name)
                            if isinstance(kd_entry, Mapping):
                                kd_desc = kd_entry.get("description")
                                if isinstance(kd_desc, str) and kd_desc:
                                    lits_str.append(("dcterms:description", kd_desc, None))
                            resources.append({
                                "iri": k_iri,
                                "types": ["rdfs:Class", "owl:Class"],
                                "literals": lits_str,
                                "links": [
                                    ("rdfs:subClassOf", parent_curie),
                                    ("rdfs:isDefinedBy", pack_res["iri"]),
                                ],
                            })
                        elif isinstance(item, Mapping):
                            raw_name = item.get("name") or item.get("id") or item.get("kind")
                            if isinstance(raw_name, str) and raw_name:
                                k_name = raw_name if ":" in raw_name else f"{ns}:{raw_name}"
                                k_iri = f"{TORTOISE_NS}kind/{quote(k_name, safe='A-Za-z0-9._~-')}"
                                lits: list[tuple[str, Any, str | None]] = [
                                    ("rdfs:label", k_name, None),
                                    ("dcterms:identifier", k_name, None),
                                ]
                                desc = item.get("description")
                                if isinstance(desc, str) and desc:
                                    lits.append(("dcterms:description", desc, None))
                                links = [
                                    ("rdfs:subClassOf", parent_curie),
                                    ("rdfs:isDefinedBy", pack_res["iri"]),
                                ]
                                eq = item.get("equivalentClass")
                                if isinstance(eq, str) and _is_safe_http_uri(eq):
                                    links.append(("owl:equivalentClass", eq))
                                resources.append({
                                    "iri": k_iri,
                                    "types": ["rdfs:Class", "owl:Class"],
                                    "literals": lits,
                                    "links": links,
                                })
    return resources


def _build_rdf_model(normalized: Mapping[str, Any]) -> dict[str, Any]:
    """Build deterministic RDF resource/statement list shared by JSON-LD & Turtle."""
    resources: list[dict[str, Any]] = []
    statements: list[dict[str, Any]] = []

    graph_name = str(normalized.get("graph_name") or "tortoise")
    dataset_iri = f"{TORTOISE_NS}export/{quote(graph_name, safe='A-Za-z0-9._~-')}"
    ds_literals: list[tuple[str, Any, str | None]] = [
        ("dcterms:title", f"Tortoise Knowledge Graph Export ({graph_name})", None),
        ("tortoise:graphName", graph_name, None),
        ("tortoise:sourceStore", str(normalized.get("source_store") or "falkordb"), None),
        ("tortoise:redacted", bool(normalized.get("redacted", True)), "xsd:boolean"),
    ]
    if normalized.get("dumped_at"):
        val, dt = _typed_literal_spec("createdAt", str(normalized["dumped_at"]))
        ds_literals.append(("dcterms:created", val, dt))
    if normalized.get("org_id"):
        ds_literals.append(("tortoise:orgId", str(normalized["org_id"]), None))
    if normalized.get("graph_id"):
        ds_literals.append(("tortoise:graphId", str(normalized["graph_id"]), None))
    resources.append({
        "iri": dataset_iri,
        "types": ["owl:Ontology", "prov:Bundle", "tortoise:GraphExport"],
        "literals": ds_literals,
        "links": [],
    })

    # Identify SKOS root concepts (no intra-scheme BROADER parent) so both
    # ConceptScheme (skos:hasTopConcept) and root Concept (skos:topConceptOf)
    # carry explicit top-concept links usable without RDFS reasoners.
    concept_scheme_by_iri: dict[str, str] = {}
    for node in normalized["nodes"]:
        if node["primary_label"] == "Concept":
            sid = node["props"].get("schemeId")
            if isinstance(sid, str) and sid:
                concept_scheme_by_iri[node["iri"]] = sid

    concepts_with_broader: set[str] = set()
    for edge in normalized["edges"]:
        if edge["type"] in ("BROADER", "CONCEPT_BROADER"):
            s_iri = edge["src_iri"]
            d_iri = edge["dst_iri"]
            s_scheme = concept_scheme_by_iri.get(s_iri)
            d_scheme = concept_scheme_by_iri.get(d_iri)
            if s_scheme is None or d_scheme is None or s_scheme == d_scheme:
                concepts_with_broader.add(s_iri)

    scheme_top_concepts: dict[str, list[str]] = {}
    top_concept_iris: set[str] = set()
    for node in normalized["nodes"]:
        if node["primary_label"] == "Concept":
            sid = node["props"].get("schemeId")
            status = str(node["props"].get("status") or "live").lower()
            if (
                isinstance(sid, str)
                and sid
                and status == "live"
                and node["iri"] not in concepts_with_broader
            ):
                sch_iri = _scheme_iri(sid)
                scheme_top_concepts.setdefault(sch_iri, []).append(node["iri"])
                top_concept_iris.add(node["iri"])

    # SKOS ConceptScheme records from snapshot["skos_schemes"] (deduped against node list)
    existing_node_iris = {n["iri"] for n in normalized["nodes"]}
    for sch in normalized.get("skos_schemes") or ():
        sch_id = str(sch.get("id") or sch.get("slug") or "")
        if not sch_id:
            continue
        sch_iri = _scheme_iri(sch_id)
        if sch_iri in existing_node_iris:
            continue
        lits: list[tuple[str, Any, str | None]] = [("dcterms:identifier", sch_id, None)]
        for prop_k in ("slug", "role", "governanceMode", "title", "description", "createdAt", "updatedAt"):
            if sch.get(prop_k) is not None:
                for curie in _PROP_CURIE_MAP.get(prop_k, (f"tortoise:{prop_k}",)):
                    v, dt = _typed_literal_spec(prop_k, sch[prop_k])
                    lits.append((curie, v, dt))
        sch_links: list[tuple[str, str]] = [("dcterms:isPartOf", dataset_iri)]
        for top_c_iri in sorted(set(scheme_top_concepts.get(sch_iri, ()))):
            sch_links.append(("skos:hasTopConcept", top_c_iri))
        resources.append({
            "iri": sch_iri,
            "types": ["skos:ConceptScheme", "tortoise:ConceptScheme"],
            "literals": lits,
            "links": sch_links,
        })

    # All entity nodes
    explicit_edge_keys: set[tuple[str, str, str]] = {
        (e["src_iri"], e["type"], e["dst_iri"]) for e in normalized["edges"]
    }
    for node in normalized["nodes"]:
        iri = node["iri"]
        primary = node["primary_label"]
        props = node["props"]
        types = _rdf_types_for_node(primary, node["labels"], props)
        lits: list[tuple[str, Any, str | None]] = []
        links: list[tuple[str, str]] = [("dcterms:isPartOf", dataset_iri)]

        # Explicit three-state end + valid/txn metadata for temporal clarity
        if primary in ("Point", "Subject", "Object", "Event", "Source"):
            end_state = _compute_end_state(props, is_event=(primary == "Event"))
            lits.append(("tortoise:endState", end_state, None))

        # Source URL URI link (preserving pav:retrievedFrom + dcterms:source)
        if primary == "Source" and props.get("url"):
            if _is_safe_http_uri(props.get("url")):
                links.append(("pav:retrievedFrom", str(props["url"])))
                links.append(("dcterms:source", str(props["url"])))
            else:
                lits.append(("dcterms:source", str(props["url"]), None))

        # SKOS ConceptScheme -> top concepts hook
        if primary == "ConceptScheme":
            for top_c_iri in sorted(set(scheme_top_concepts.get(iri, ()))):
                links.append(("skos:hasTopConcept", top_c_iri))

        # SKOS Concept -> ConceptScheme membership + root topConceptOf hook
        if primary == "Concept" and isinstance(props.get("schemeId"), str) and props["schemeId"]:
            sch_iri = _scheme_iri(props["schemeId"])
            links.append(("skos:inScheme", sch_iri))
            if iri in top_concept_iris:
                links.append(("skos:topConceptOf", sch_iri))

        # W3C SKOS lexical & documentation properties (strict @en, <=1 prefLabel,
        # S13/S14 disjoint prefLabel vs altLabel)
        skos_handled_props: frozenset[str] = frozenset()
        if primary == "Concept":
            skos_handled_props = frozenset({"prefLabel", "altLabels", "definition", "scopeNote"})
            raw_pref = props.get("prefLabel")
            pref_candidates = (
                raw_pref if isinstance(raw_pref, list | tuple) else [raw_pref]
            )
            pref_str = ""
            for cand in pref_candidates:
                if isinstance(cand, str) and cand.strip():
                    pref_str = cand.strip()
                    break
            pref_norm = " ".join(pref_str.lower().split()) if pref_str else ""
            if pref_str:
                lits.append(("skos:prefLabel", pref_str, "@en"))
                lits.append(("rdfs:label", pref_str, None))

            raw_alts = props.get("altLabels")
            alt_candidates = (
                raw_alts if isinstance(raw_alts, list | tuple) else [raw_alts]
            )
            seen_alt_norms: set[str] = set()
            for alt_cand in alt_candidates:
                if not isinstance(alt_cand, str) or not alt_cand.strip():
                    continue
                alt_str = alt_cand.strip()
                alt_norm = " ".join(alt_str.lower().split())
                if alt_norm == pref_norm or alt_norm in seen_alt_norms:
                    continue
                seen_alt_norms.add(alt_norm)
                lits.append(("skos:altLabel", alt_str, "@en"))

            defn = props.get("definition")
            if isinstance(defn, str) and defn.strip():
                lits.append(("skos:definition", defn.strip(), "@en"))

            scope_note = props.get("scopeNote")
            if isinstance(scope_note, str) and scope_note.strip():
                lits.append(("skos:scopeNote", scope_note.strip(), "@en"))
            elif isinstance(scope_note, list | tuple):
                for sn in scope_note:
                    if isinstance(sn, str) and sn.strip():
                        lits.append(("skos:scopeNote", sn.strip(), "@en"))

        # SKOS kindConceptId / genreConceptId hooks (#15783 / #15784 ready)
        kind_cid = props.get("kindConceptId")
        if isinstance(kind_cid, str) and kind_cid:
            c_iri = _concept_iri(kind_cid)
            if (iri, "HAS_KIND", c_iri) not in explicit_edge_keys:
                links.append(("tortoise:hasKind", c_iri))
        genre_cid = props.get("genreConceptId")
        if isinstance(genre_cid, str) and genre_cid:
            c_iri = _concept_iri(genre_cid)
            if (iri, "HAS_GENRE", c_iri) not in explicit_edge_keys:
                links.append(("tortoise:hasGenre", c_iri))

        # Deterministic property mapping
        for prop_k in sorted(props.keys()):
            if prop_k in skos_handled_props:
                continue
            val = props[prop_k]
            if val is None:
                continue
            curies = _PROP_CURIE_MAP.get(prop_k)
            if curies is None:
                safe_k = quote(prop_k, safe="A-Za-z0-9_-")
                curies = (f"tortoise:{safe_k}",)
            if isinstance(val, list):
                for item in val:
                    v, dt = _typed_literal_spec(prop_k, item)
                    for curie in curies:
                        lits.append((curie, v, dt))
            elif isinstance(val, Mapping):
                v, dt = _typed_literal_spec(prop_k, json.dumps(val, sort_keys=True))
                for curie in curies:
                    lits.append((curie, v, dt))
            else:
                v, dt = _typed_literal_spec(prop_k, val)
                for curie in curies:
                    lits.append((curie, v, dt))

        # Deduplicate literals preserving order
        seen_lits: set[tuple[str, str, str | None]] = set()
        dedup_lits: list[tuple[str, Any, str | None]] = []
        for c, v, dt in lits:
            sig = (c, repr(v), dt)
            if sig not in seen_lits:
                seen_lits.add(sig)
                dedup_lits.append((c, v, dt))

        resources.append({
            "iri": iri,
            "types": types,
            "literals": dedup_lits,
            "links": links,
        })

    # Edges + reified RDF statements / ordered OperatorInputs
    for edge_num, edge in enumerate(normalized["edges"]):
        src_iri = edge["src_iri"]
        dst_iri = edge["dst_iri"]
        rel_type = edge["type"]
        e_props = edge["props"]
        preds = _EDGE_PREDICATES.get(rel_type)
        if preds is None:
            preds = (f"tortoise:{quote(rel_type, safe='A-Za-z0-9_-')}",)

        # Direct graph triple(s)
        for pred in preds:
            statements.append({
                "kind": "direct",
                "subject": src_iri,
                "predicate": pred,
                "object": dst_iri,
            })

        # Reify epistemic / scored / ordered edges as rdf:Statement (+ OperatorInput for INPUT)
        needs_reification = (rel_type in _REIFIED_EDGE_TYPES) or bool(e_props)
        if needs_reification:
            stmt_iri = (
                f"{TORTOISE_NS}edge/{edge_num}/"
                f"{quote(rel_type, safe='A-Za-z0-9_-')}"
            )
            stmt_types = ["rdf:Statement", "tortoise:ReifiedEdge"]
            if rel_type == "INPUT":
                stmt_types.append("tortoise:OperatorInput")
            stmt_lits: list[tuple[str, Any, str | None]] = [
                ("tortoise:edgeType", rel_type, None),
            ]
            for pk in sorted(e_props.keys()):
                pv = e_props[pk]
                if pv is None:
                    continue
                if pk == "idx":
                    # ⛔ Coercion is BEST-EFFORT, never terminal (review P2): an edge's
                    # property tail is free-form JSON, so one non-numeric `idx` must
                    # not make the whole graph unexportable. An uncoercible value is
                    # kept as the plain literal it is.
                    try:
                        stmt_lits.append(("tortoise:inputIndex", int(pv), "xsd:integer"))
                    except (TypeError, ValueError):
                        stmt_lits.append(("tortoise:inputIndex", str(pv), None))
                elif pk in ("confidence", "weight"):
                    pred = "tortoise:confidence" if pk == "confidence" else "tortoise:weight"
                    # ⛔ FINITE ONLY (review P2): `float("nan")`/`float("1e999")` are
                    # accepted by `float()` but NOT valid in either output — RFC 8259
                    # has no `NaN`/`Infinity` (a strict JSON parse rejects the whole
                    # JSON-LD document) and `xsd:double`'s lexical form is
                    # case-sensitive `NaN`/`INF`. A non-finite value is kept as the
                    # plain literal it is, like every other uncoercible value here.
                    try:
                        num = float(pv)
                    except (TypeError, ValueError):
                        num = None
                    if num is not None and math.isfinite(num):
                        stmt_lits.append((pred, num, "xsd:double"))
                    else:
                        stmt_lits.append((pred, str(pv), None))
                elif pk == "direction":
                    stmt_lits.append(("tortoise:direction", str(pv), None))
                elif pk == "label":
                    stmt_lits.append(("tortoise:edgeLabel", str(pv), None))
                    stmt_lits.append(("rdfs:label", str(pv), None))
                elif pk in ("source_version", "sourceVersion"):
                    stmt_lits.append(("tortoise:sourceVersion", str(pv), None))
                else:
                    v, dt = _typed_literal_spec(pk, pv)
                    stmt_lits.append((f"tortoise:{quote(pk, safe='A-Za-z0-9_-')}", v, dt))

            stmt_links: list[tuple[str, str]] = [
                ("rdf:subject", src_iri),
                ("rdf:predicate", preds[0]),
                ("rdf:object", dst_iri),
            ]
            if rel_type == "INPUT":
                stmt_links.append(("tortoise:operator", src_iri))
                stmt_links.append(("tortoise:targetNode", dst_iri))

            resources.append({
                "iri": stmt_iri,
                "types": stmt_types,
                "literals": stmt_lits,
                "links": stmt_links,
            })
            # Link source node to its reified edge statement (RDF 1.2 rdf:reifies semantics)
            statements.append({
                "kind": "direct",
                "subject": src_iri,
                "predicate": "tortoise:reifies",
                "object": stmt_iri,
            })

    # Pack Config definitions
    resources.extend(_build_pack_resources(normalized.get("pack_config")))

    return {
        "dataset_iri": dataset_iri,
        "resources": resources,
        "statements": statements,
    }


# ── JSON-LD 1.1 Serializer ───────────────────────────────────────────────────


def _expand_curie_or_iri(term: str) -> str:
    if term.startswith(("http://", "https://", "urn:")):
        return term
    if ":" in term:
        prefix, local = term.split(":", 1)
        ns = PREFIXES.get(prefix)
        if ns is not None:
            return f"{ns}{local}"
    return term


def serialize_jsonld(
    snapshot: Mapping[str, Any],
    *,
    live_only: bool = False,
    exclude_episodic: bool = False,
    redact: bool = True,
) -> str:
    """Serialize a graph snapshot to deterministic JSON-LD 1.1 (100% offline)."""
    normalized = normalize_snapshot(
        snapshot,
        live_only=live_only,
        exclude_episodic=exclude_episodic,
        redact=redact,
    )
    return _jsonld_from_normalized(normalized)


def _jsonld_from_normalized(normalized: Mapping[str, Any]) -> str:
    """JSON-LD document for an ALREADY-normalized snapshot.

    Split out so a caller that has normalized (``serialize_export``, which needs
    the same normalized tree for its stats) does not run the whole strip/redact
    pass a second time over every node and every edge.
    """
    model = _build_rdf_model(normalized)

    # Index direct outgoing edges by subject IRI so they attach cleanly on nodes
    outgoing: dict[str, dict[str, list[str]]] = {}
    for stmt in model["statements"]:
        subj = stmt["subject"]
        pred = stmt["predicate"]
        obj = stmt["object"]
        outgoing.setdefault(subj, {}).setdefault(pred, []).append(obj)

    graph_items: list[dict[str, Any]] = []
    for res in model["resources"]:
        iri = res["iri"]
        obj: dict[str, Any] = {
            "@id": iri,
            "@type": list(res["types"]),
        }
        # ⛔ ONE MAP PER PREDICATE, LITERALS AND LINKS TOGETHER. Two maps emitted
        # with `obj[pred] = …` each made the SECOND assignment overwrite the first,
        # so any predicate populated by both a property and an edge silently lost
        # its literal in JSON-LD while `serialize_turtle_star` kept both triples —
        # the "Turtle is RDF-isomorphic with JSON-LD 1.1" invariant this module
        # promises, broken on the flagship format. It is reachable:
        # `_PROP_CURIE_MAP["topics"]` is `dcterms:subject` and
        # `_EDGE_PREDICATES["TAGGED"]` also emits `dcterms:subject`, and `topics`
        # is a real `Source` property. Append, never reassign.
        value_map: dict[str, list[Any]] = {}
        for pred, val, dt in res["literals"]:
            if isinstance(dt, str) and dt.startswith("@") and len(dt) > 1:
                lit_val: Any = {"@value": str(val), "@language": dt[1:]}
            elif dt in ("xsd:dateTime", "xsd:date"):
                lit_val = {"@value": val, "@type": dt}
            elif dt == "xsd:double":
                # ⛔ A malformed value must not abort the WHOLE export (review P2):
                # the property tail is free-form, so an uncoercible number is kept
                # as the plain literal it is rather than raising `ValueError` out
                # of the serializer.
                try:
                    num = float(val)
                except (TypeError, ValueError):
                    num = None
                # Non-finite doubles are not representable: `NaN`/`Infinity` are not
                # JSON tokens and `nan`/`inf` are not `xsd:double` lexicals (review
                # P2 — the same class the coercion guards above close).
                if num is not None and math.isfinite(num):
                    lit_val = {"@value": num, "@type": "xsd:double"}
                else:
                    lit_val = val
            elif dt == "xsd:integer":
                try:
                    lit_val = int(val)
                except (TypeError, ValueError):
                    lit_val = val
            elif dt == "xsd:boolean":
                lit_val = bool(val)
            else:
                lit_val = val
            value_map.setdefault(pred, []).append(lit_val)

        link_map: dict[str, list[str]] = {}
        for pred, target in res["links"]:
            link_map.setdefault(pred, []).append(target)
        for pred, targets in outgoing.get(iri, {}).items():
            for t in targets:
                link_map.setdefault(pred, []).append(t)

        for pred in sorted(link_map.keys()):
            seen_t: set[str] = set()
            for t in link_map[pred]:
                if t in seen_t:
                    continue
                seen_t.add(t)
                value_map.setdefault(pred, []).append({"@id": t})

        # Two lanes fixed this independently (the peer commit appended the link values
        # onto `obj[pred]` after the fact); this shape is the same guarantee with ONE map:
        # literals and links accumulate in `value_map`, so neither can overwrite the other.
        for pred in sorted(value_map.keys()):
            vals = value_map[pred]
            obj[pred] = vals[0] if len(vals) == 1 else vals

        graph_items.append(obj)

    doc: dict[str, Any] = {
        "@context": _jsonld_context(),
        "@graph": graph_items,
    }
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# ── Turtle / RDF-star Reification Serializer ─────────────────────────────────


def _turtle_escape_str(s: str) -> str:
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _turtle_term(term: str) -> str:
    if term.startswith(("http://", "https://", "urn:")):
        return f"<{term}>"
    if ":" in term:
        prefix, local = term.split(":", 1)
        # ⛔ A CURIE's local part must not END in `.` (Turtle's PN_LOCAL is
        # `(PN_CHARS_U|[0-9])((PN_CHARS|'.')* PN_CHARS)?`), and `.` is not a
        # trailing character either. The loose form admitted `tortoise:foo.`
        # for a free-form property key, which makes the WHOLE document
        # unparseable, so a key that cannot be spelled as a CURIE is emitted as
        # the expanded IRI instead (review P2).
        if prefix in PREFIXES and _PN_LOCAL.match(local):
            return term
        return f"<{_expand_curie_or_iri(term)}>"
    return f"<{TORTOISE_NS}{quote(term, safe='A-Za-z0-9._~-')}>"
def _turtle_literal(val: Any, dt: str | None) -> str:
    if isinstance(dt, str) and dt.startswith("@") and len(dt) > 1:
        return f"{_turtle_escape_str(str(val))}{dt}"
    if dt == "xsd:boolean":
        return "true" if val else "false"
    if dt == "xsd:integer":
        return str(int(val))
    if dt == "xsd:double":
        return f'"{float(val)!r}"^^xsd:double'
    if dt in ("xsd:dateTime", "xsd:date"):
        return f"{_turtle_escape_str(str(val))}^^{dt}"
    return _turtle_escape_str(str(val))


def serialize_turtle_star(
    snapshot: Mapping[str, Any],
    *,
    live_only: bool = False,
    exclude_episodic: bool = False,
    redact: bool = True,
) -> str:
    """Serialize a graph snapshot to deterministic Turtle with reified epistemic edges."""
    normalized = normalize_snapshot(
        snapshot,
        live_only=live_only,
        exclude_episodic=exclude_episodic,
        redact=redact,
    )
    return _turtle_from_normalized(normalized)


def _turtle_from_normalized(normalized: Mapping[str, Any]) -> str:
    """Turtle document for an ALREADY-normalized snapshot (single-pass caller)."""
    model = _build_rdf_model(normalized)

    lines: list[str] = []
    for prefix, iri in PREFIXES.items():
        lines.append(f"@prefix {prefix}: <{iri}> .")
    lines.append("")

    outgoing: dict[str, list[tuple[str, str]]] = {}
    for stmt in model["statements"]:
        outgoing.setdefault(stmt["subject"], []).append((stmt["predicate"], stmt["object"]))

    for res in model["resources"]:
        subj = _turtle_term(res["iri"])
        po_lines: list[str] = []
        types_str = ", ".join(_turtle_term(t) for t in res["types"])
        po_lines.append(f"    a {types_str}")

        seen_pairs: set[tuple[str, str]] = set()
        for pred, target in res["links"]:
            pair = (_turtle_term(pred), _turtle_term(target))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                po_lines.append(f"    {pair[0]} {pair[1]}")
        for pred, target in sorted(outgoing.get(res["iri"], ())):
            pair = (_turtle_term(pred), _turtle_term(target))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                po_lines.append(f"    {pair[0]} {pair[1]}")

        for pred, val, dt in res["literals"]:
            pair = (_turtle_term(pred), _turtle_literal(val, dt))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                po_lines.append(f"    {pair[0]} {pair[1]}")

        block = f"{subj}\n" + " ;\n".join(po_lines) + " ."
        lines.append(block)
        lines.append("")

    return "\n".join(lines)
