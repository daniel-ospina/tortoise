"""Canonical onboarding seed module (#1999, W3).

ONE shared, graph-agnostic source of truth for the ontology-precise seed:
the two anchor Subjects (Organization ``organization`` + User
``naturalPerson`` linked ``memberOf``), the collision rule (never silently
merge distinct identities), person→naturalPerson normalization (legacy
``subjectKind`` free-string — normalize, never validate-block), and the
never-invented-identity name handling (email-prefix derivation is a PROPOSAL
the caller must confirm before filing).

Mirrors ``tortoise/onboarding/state.py`` hygiene: importable without
hosted_api (no circular import), every writer takes a duck-typed handle.
The required handle surface (hosted org SDK / MCP SDK / W12 self-host SDK):

- ``create_subject_anchor(name, subjectKind=..., **props)`` → node dict (id etc.)
- ``create_edge(relation, from_id, to_id)`` → {created: bool, ...}
- ``query(cypher, **params)`` → result with ``.result_set``

⛔ The anchor door is ``create_subject_anchor``, NEVER ``create_subject``. That spelling is a
RETIRED SDK method name (``tortoise/sdk_retired.py``, #12901), the repo-wide census that refuses
one is receiver-blind, and it cannot exempt a surface reached through a function parameter
(#13863 P1) — so a surface door spelled like it reds a correct call (#13971). A handle that
implements THIS header with ``create_subject`` therefore raises ``AttributeError`` on every
production run of both lanes; the two real surfaces publish ``create_subject_anchor`` and
this module calls it by that name (``_write_anchor``).

Pins (epic plan §2 WF-2, §4 DM-3; test-design #1992 surfaces 7/15; W5 scope
pin 12): collision check BEFORE any MERGE-with-refs (a same-name Subject
that is NOT this org/user raises ``SubjectCollision`` — the caller surfaces
disambiguation; NEVER silently merge distinct identities); anchors are
Subject nodes ONLY (never Object/Statement — B1); name stays the display
property; ``org_id``/``user_id``/``email`` are the stable identity refs.
"""
from __future__ import annotations

from typing import Any

from ..entity_identity import (
    AmbiguousEntityName,
    display_holder_ids,
    name_key_space_same_entity,
    name_space_row_ok,
    record_non_folded,
)

# ── ontology vocabulary (ONTOLOGY.md §4.2/§5, §3.6) ──────────

ORG_ANCHOR_KIND = "organization"
PERSON_ANCHOR_KIND = "naturalPerson"
LEGACY_PERSON_KIND = "person"          # legacy free-string kind to normalize
ANCHOR_SUBJECT_KINDS = frozenset({ORG_ANCHOR_KIND, PERSON_ANCHOR_KIND})
MEMBER_OF_RELATION = "memberOf"        # Subject→Subject canonical (§3.6)
ORG_REF = "org_id"                     # stable ref on the org anchor Subject
USER_REF = "user_id"                   # stable ref on the person anchor Subject
EMAIL_REF = "email"                    # stable ref on the person anchor Subject


# ── pure helpers ─────────────────────────────────────────────

def normalize_person_kind(kind: str | None) -> str | None:
    """Legacy ``subjectKind='person'`` → ``'naturalPerson'`` (DM-3 pin:
    normalize on the seed path, never validate-block). Other kinds pass
    through unchanged."""
    if kind == LEGACY_PERSON_KIND:
        return PERSON_ANCHOR_KIND
    return kind


def derive_display_name_from_email(email: str | None) -> str | None:
    """Email-prefix display-name derivation (hosted seed proposal).

    ``alex.johnson@example.com`` → ``"Alex Johnson"``; separators
    ``. _ - +`` split words; a ``+tag`` is dropped (mailbox semantics);
    words are title-cased; a bare numeric local-part is kept. Returns None
    when no name can be derived (missing/empty local part, no ``@``) — the
    caller must ask instead of inventing a placeholder.

    The result is a PROPOSAL only: DM-3 requires ask-once confirmation when
    the name is not user-provided (never file a silently derived name).
    """
    if not isinstance(email, str) or "@" not in email:
        return None
    local = email.rsplit("@", 1)[0]
    base = local.split("+", 1)[0]  # +tag is a mailbox subaddress, not a name word
    tokens = [t for t in _split_name_tokens(base) if t]
    if not tokens:
        return None
    words: list[str] = []
    for tok in tokens:
        if tok.isdigit():
            words.append(tok)
        else:
            words.append(tok[:1].upper() + tok[1:].lower())
    return " ".join(words)


def _split_name_tokens(local: str) -> list[str]:
    import re
    return [t for t in re.split(r"[._\-+]+", local) if t]


def is_own_subject(props: dict[str, Any], *, org_id: str | None = None,
                   user_id: str | None = None,
                   email: str | None = None) -> bool:
    """Identity predicate for the collision check (DM-3 stable refs).

    - ORG anchor: ours iff ``props.org_id == org_id``.
    - PERSON anchor: ours iff ``props.user_id == user_id`` (a DIFFERENT
      user_id is a different identity even when the email matches), else
      iff ``props.email == email`` AND the existing subject carries NO
      user_id (an email match cannot prove identity against a node that
      already claims another user).
    - No matching ref → False. NEVER True by name alone: a ref-less
      same-name node is identity-unprovable → collision (disambiguation),
      never a silent claim.
    """
    if org_id is not None:
        return props.get(ORG_REF) == org_id
    if user_id is not None:
        return props.get(USER_REF) == user_id
    if email is not None:
        return props.get(EMAIL_REF) == email and props.get(USER_REF) is None
    return False


# ── collision exception ──────────────────────────────────────

class SubjectCollision(Exception):
    """A same-name Subject exists that is NOT this org/user (DM-3 P1).

    Raised BEFORE any MERGE-with-refs: the caller must surface
    disambiguation (suffix / canonical key) to the user — never silently
    merge distinct identities."""

    def __init__(self, *, name: str, kind: str, existing_id: str | None,
                 reason: str, refs: dict[str, Any] | None = None):
        self.name = name
        self.kind = kind
        self.existing_id = existing_id
        self.reason = reason
        self.refs = refs or {}
        super().__init__(f"seed collision on {name!r}: {reason}")


# ── graph read/write primitives ──────────────────────────────

def _run(handle: Any, cypher: str, params: dict[str, Any] | None = None):
    """Run a query on the injected handle — tolerant of both the
    FalkorProjection surface (``.query(cypher, **params)``) and the raw
    graph surface (``.query(cypher, params=...)``). A cypher/DB error
    raises (never a TypeError), so the fallback only fires on a signature
    mismatch.

    §17.1 (#7951/#9121): the public ``FalkorProjection.query`` lane refuses a
    mutating statement on a journal-backed projection. This primitive is a
    duck-typed helper whose sole caller (``find_subject_by_name``, below) issues a
    READ, so its raw-handle preference is a leftover from the pre-declaration era,
    not a write path.

    ⛔ It is NOT a §17.1 declaration, and it must not be read as one. The
    onboarding lane's declaration lives in ``onboarding.state._run`` (see
    ``ONBOARDING_WRITE_LANE`` there); this module writes through the SDK's
    journalled doors (``create_subject_anchor`` / ``create_edge``), so a mutating
    statement added to THIS primitive is a NEW unjournaled writer: it gets no
    authorization from the onboarding declaration, and on a journal-backed
    projection whose handle guard is armed it is refused rather than silently
    written. Declare it where its class is argued — do not point at a
    docstring for a lane this call does not enter."""
    params = params or {}
    raw = getattr(handle, "g", None)  # FalkorProjection -> its raw handle
    if raw is not None and hasattr(raw, "query"):
        return raw.query(cypher, params=params)
    try:
        return handle.query(cypher, **params)
    except TypeError:
        return handle.query(cypher, params=params)


def _name_key_space(
    name: str, *, graph: Any = None,
) -> tuple[str, dict]:
    """(WHERE clause, params) selecting EVERY holder of ``name`` — the writer's key space.

    #12120 finding 3 (P2): ``create_subject_anchor`` — the write this module's
    collision guard protects — resolves on the folded UNION (``name`` · ``canonical_name`` ·
    ``aliases``, over the raw and the folded spelling). A guard that enumerates
    only the raw ``name`` can therefore classify a fold-colliding anchor "safe to
    create", and the write resolves onto the OTHER identity's node. The arms come
    from ``entity_identity._name_key_predicate``, which is the ONE definition of
    "who holds this name" — never a second copy of the predicate.

    Returns ``("", {})`` for a blank name: nothing holds it, and a degenerate
    ``WHERE ()`` would raise rather than answer.
    """
    return name_key_space_same_entity(
        "s", name, graph=graph, labels=("Subject",))


def find_subject_by_name(handle: Any, name: str) -> dict[str, Any] | None:
    """The single Subject props holding ``name`` (None when absent).

    #3633 route-then-refuse (the #3590 plan's §B.1 disposition): a name is a
    natural key and same-name coexistence is legal (D2). Zero holders -> None;
    exactly one -> its props; two or more -> ``AmbiguousEntityName``. The old
    ``LIMIT 1`` returned an ARBITRARY carrier, so a same-name pair could claim
    — or collide against — the wrong identity.

    **No status filter — deliberately.** This probe guards a name-keyed WRITE:
    ``_write_anchor`` -> ``create_subject_anchor`` -> ``_upsert_subject`` MERGEs on
    ``(s:Subject {name:$name})`` (ON MATCH reuses the node). Filtering terminal
    holders out of the READ would make a retracted anchor invisible here and
    then silently ADOPTED by that MERGE for a DIFFERENT org — identity
    resurrection, the very thing this guard exists to prevent. A reader must
    enumerate the key space its writer merges on — which since #12047 is the
    FOLDED UNION (``name`` · ``canonical_name`` · ``aliases``), not the raw
    ``name`` alone (#12120 finding 3) — so a terminal same-name holder must be
    counted (and, with any other holder, refused).

    Subject-only: an Object/Statement with the same name is a different label
    and can never collide with an anchor (B1)."""
    raw_graph = getattr(handle, "g", None)
    graph_handle = (
        raw_graph if raw_graph is not None and hasattr(raw_graph, "query")
        else handle if hasattr(handle, "query") else None
    )
    where, params = _name_key_space(name, graph=graph_handle)
    if not where:
        # A blank name holds nothing — and `WHERE ()` would raise, not answer.
        return None
    res = _run(handle,
               f"MATCH (s:Subject) WHERE {where} "
               "RETURN properties(s)",
               params)
    rows = getattr(res, "result_set", None)
    if rows is None:
        # Fail CLOSED: an unrecognized handle shape must never read as "the
        # name is free" (that silently disables collision detection).
        raise TypeError(
            "find_subject_by_name: handle.query(...) must return an object "
            f"carrying .result_set; got {type(res).__name__} (#3633)")
    rows = list(rows)
    if not rows:
        return None
    props: list[dict[str, Any]] = []
    for row in rows:
        raw = row[0]
        if isinstance(raw, dict):
            _props = dict(raw)
        else:
            existing = getattr(raw, "properties", None)
            _props = dict(existing) if isinstance(existing, dict) else {}
        if not name_space_row_ok(
                _props.get("name"), _props.get("canonical_name"),
                _props.get("aliases"), name):
            continue
        props.append(_props)
    # ⛔ Collapse merged-away carriers BEFORE the 1-vs-2 decision (#12120): one
    # entity reached through two rows (a non-destructive merge) is ONE holder,
    # which is the answer `create_subject_anchor` gives. Without it a re-seed of an org
    # whose anchor was ever merged raised `SubjectCollision` for a name the write
    # resolves to a single node.
    holders = _collapse_merged_anchor_rows(handle, props)
    try:
        from ..ep_visibility import is_id_visible, resolve_visible_ids
        _vis = resolve_visible_ids()
    except Exception:
        _vis = frozenset()
    if _vis is not None:
        holders = [
            h for h in holders
            if isinstance(h.get("id"), str) and is_id_visible(h.get("id"), _vis)
        ]
        try:
            from ..entity_visibility import filter_scoped_entity_payload
            holders = [
                filter_scoped_entity_payload(dict(h), visible_ids=_vis, entity=True)
                for h in holders
            ]
        except Exception:
            holders = []
    if len(holders) > 1:
        # Record the non-folded entry BEFORE refusing (the module's contract:
        # a refusal is always accompanied by its evidence), and keep the
        # id-less holder VISIBLE in that evidence.
        holder_ids = display_holder_ids([p.get("id") for p in holders])
        record_non_folded("Subject", name, holder_ids)
        raise AmbiguousEntityName("Subject", name, holder_ids)
    return holders[0]


def _anchor_props_by_id(handle: Any, node_id: str) -> dict[str, Any]:
    """One label-scoped id read for an anchor's props; ``{}`` when absent."""
    res = _run(handle, "MATCH (s:Subject {id: $sid}) RETURN properties(s)",
               {"sid": node_id})
    rows = getattr(res, "result_set", None) or []
    if not rows or not rows[0]:
        return {}
    raw = rows[0][0]
    if isinstance(raw, dict):
        return dict(raw)
    props = getattr(raw, "properties", None)
    return dict(props) if isinstance(props, dict) else {}


def _collapse_merged_anchor_rows(handle: Any,
                                 props: list[dict[str, Any]]) -> list[dict]:
    """Collapse merged-away carriers onto their SURVIVOR — **any status**.

    ⛔ The reader must agree with the WRITER, and on the union ALONE it does not
    (#12120 finding 3, completed here). ``apply_entity_merge`` is
    NON-destructive: the candidate stays live and keeps a folded key, so after a
    merge the name union legitimately returns TWO rows for ONE entity — and
    ``create_subject_anchor`` collapses them (``_live_holders_same_entity``). Counting
    rows raised ``AmbiguousEntityName`` (→ ``SubjectCollision``) for a name the
    write resolves to a single node, so a re-seed of an org whose anchor was ever
    merged failed at a door that worked before the widening. Agreeing on the
    union but not on the collapse is the same reader/writer disagreement in the
    other direction.

    ANY status on purpose, and unlike ``_collapse_resolved_holders`` this one
    KEEPS a terminal survivor instead of dropping the pair: the guard must SEE a
    terminal holder and refuse, never read it as free and let the write resurrect
    it.
    """
    by_id = {str(p["id"]): p for p in props if p.get("id")}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, p in enumerate(props):
        pid = p.get("id")
        if pid is None:
            # An id-less legacy row carries no ``resolved_from`` evidence and is
            # a holder in its own right, per-row (the write path's node-exactness).
            key = f"id-less:{idx}"
            if key not in seen:
                seen.add(key)
                out.append(p)
            continue
        current, cur = str(pid), p
        chain = {str(pid)}
        while True:
            target = cur.get("resolved_from")
            if not target or str(target) in chain:
                break
            current = str(target)
            chain.add(current)
            cur = by_id.get(current) or _anchor_props_by_id(handle, current)
            if not cur:
                break
        if current in seen:
            continue
        seen.add(current)
        out.append(cur or p)
    return out


# ── two-Subject seed ─────────────────────────────────────────

def seed_onboarding_anchors(surface: Any, *, org_name: str, org_id: str,
                            person_name: str | None = None,
                            user_id: str | None = None,
                            person_email: str | None = None,
                            include_person: bool = True) -> dict[str, Any]:
    """File the two anchor Subjects + memberOf edge (WF-2, DM-3).

    Collision rule: before each MERGE-with-refs, look for a same-name
    Subject. OURS (refs match — a prior seed / migrated anchor) → idempotent
    reuse + kind normalization on MATCH. NOT ours → ``SubjectCollision``
    raised with zero writes for that anchor (the caller surfaces
    disambiguation). Never silently merge distinct identities.

    ``include_person=False`` files the org-anchor Subject only (compact
    seed-lite, DM-1: the node's onboards edge needs the org anchor ALWAYS).

    Returns the seed report:
    {org_subject, user_subject (None when include_person=False),
     member_of (None when include_person=False), org_created, person_created,
     org_kind_normalized, person_kind_normalized}.
    """
    org_name = _require_name(org_name, "org_name")
    if include_person:
        person_name = _require_name(person_name, "person_name")

    # ── PHASE 1 (no writes): classify EVERY anchor before any write so a
    #    collision leaves the graph untouched (the hosted endpoint's
    #    all-or-nothing contract — a disambiguation round never leaves a
    #    half-seed behind). ────────────────────────────────────────────
    org_class = _classify_anchor(
        surface, name=org_name, kind=ORG_ANCHOR_KIND,
        ours_refs={"org_id": org_id})
    person_class = None
    if include_person:
        person_refs: dict[str, Any] = {}
        if user_id is not None:
            person_refs[USER_REF] = user_id
        if person_email is not None:
            person_refs[EMAIL_REF] = person_email
        person_class = _classify_anchor(
            surface, name=person_name, kind=PERSON_ANCHOR_KIND,
            ours_refs={"user_id": user_id, "email": person_email})

    # ── PHASE 2 (writes) ─────────────────────────────────────────────
    org_subject, org_created, org_normalized = _write_anchor(
        surface, name=org_name, kind=ORG_ANCHOR_KIND, refs={"org_id": org_id},
        classification=org_class)
    report: dict[str, Any] = {
        "org_subject": org_subject,
        "org_created": org_created,
        "org_kind_normalized": org_normalized,
    }
    if not include_person:
        report["user_subject"] = None
        report["person_created"] = False
        report["person_kind_normalized"] = False
        report["member_of"] = None
        return report
    user_subject, person_created, person_normalized = _write_anchor(
        surface, name=person_name, kind=PERSON_ANCHOR_KIND, refs=person_refs,
        classification=person_class)
    member_of = surface.create_edge(MEMBER_OF_RELATION,
                                user_subject["id"], org_subject["id"])
    report.update({
        "user_subject": user_subject,
        "person_created": person_created,
        "person_kind_normalized": person_normalized,
        "member_of": member_of,
    })
    return report


def _require_name(name: str | None, label: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{label} is required (never invent identity)")
    return name.strip()


def _classify_anchor(surface: Any, *, name: str, kind: str,
                     ours_refs: dict[str, Any]) -> dict[str, Any] | None:
    """Phase-1 collision classification: None = safe to create;
    {"subject": props} = OURS (reuse + normalize on match); raises
    ``SubjectCollision`` when a same-name Subject exists that is not ours
    (identity-unprovable or ref-mismatch). Zero writes."""
    try:
        existing = find_subject_by_name(surface, name)
    except AmbiguousEntityName as exc:
        # #3633: a name held by two live Subjects has no single identity to
        # classify — refuse through the seed's OWN contract (callers map
        # SubjectCollision to a disambiguation response) rather than adding an
        # arbitrary carrier to the graph.
        raise SubjectCollision(
            name=name, kind=kind, existing_id=None,
            reason=("same-name Subject is ambiguous — "
                    f"{len(exc.candidate_ids)} live carriers "
                    f"{list(exc.candidate_ids)}; never a silent pick, "
                    "disambiguate (suffix/canonical key)"),
            refs={}) from exc
    if existing is None:
        return None
    if not is_own_subject(existing, **ours_refs):
        raise SubjectCollision(
            name=name, kind=kind, existing_id=existing.get("id"),
            reason=("same-name Subject already exists and is not this "
                    "org/user — disambiguate (suffix/canonical key), "
                    "never silent merge"),
            refs={k: v for k, v in existing.items()
                  if k in (ORG_REF, USER_REF, EMAIL_REF)})
    return {"subject": existing}


def _write_anchor(surface: Any, *, name: str, kind: str,
                  refs: dict[str, Any],
                  classification: dict[str, Any] | None,
                  ) -> tuple[dict, bool, bool]:
    """Phase-2 collision-checked MERGE-with-refs for ONE anchor (safe after
    ``_classify_anchor``). Returns (subject_props, created, kind_normalized).
    OURS (prior seed / migrated anchor): normalize the kind on MATCH — the
    canonical SubjectAdded write (ON MATCH subjectKind=coalesce + refs
    SET +=) is idempotent and journals the corrected kind (DM-3: normalize,
    never validate-block)."""
    created = classification is None
    normalized = False
    existing = (classification or {}).get("subject")
    # ⛔ ``surface`` HERE IS THE SEED SURFACE, NOT THE SDK (``_OrgSeedSurface`` /
    # ``_SdkSeedSurface``), and its published door is ``create_subject_anchor`` — the
    # private ``_create_subject`` is what the surface itself calls on the real SDK
    # underneath.
    # `#13899` retired the public ``create_subject`` spelling from the SDK, and this
    # door is deliberately NOT spelled that way: the retired-name census
    # (`test_11609_write_containers.py`) is receiver-blind and cannot exempt a door
    # reached through a function parameter, so the shared spelling was a red on a
    # correct call. The surfaces' own comments record the reasoning.
    if existing is not None and existing.get("subjectKind") != kind:
        # legacy free-string kind on OUR anchor → canonical kind on MATCH
        return (dict(surface.create_subject_anchor(name, subjectKind=kind, **refs)),
                False, True)
    if existing is not None and not refs:
        return (dict(existing), False, False)
    node = dict(surface.create_subject_anchor(name, subjectKind=kind, **refs))
    return node, created, normalized
