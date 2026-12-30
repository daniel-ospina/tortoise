"""Operating-model probe: does extraction produce the pack's KINDS, CONNECTED? (#14936)

THE END GOAL, stated as a measurement
-------------------------------------
The point of this epic is not "did the summary keep a sentence". It is: **does
extraction produce the right operating model — entities connected per the
installed packs' business logic — from a business document?** A point with no
entity and no relation is a fact in a list, not an operating model.

So this probe measures three things per gold row, not one:
  1. KIND    — was an item emitted whose kind matches the row's declared kind
               (`agent-ops:rule`, `venture:actionItem`, …)? The ladder's 6th
               column is that annotation, so the gold already carries it.
  2. CONTENT — does that item's text match the row (content-word overlap)?
  3. LINKED  — does the emitted item carry entities (`slots`/`about_entities`)
               or participate in a relation/operator? An unlinked item is not
               connected business logic.

ARMS
----
  narrative — S2 over the S1 story (what ships today)
  raw       — S2 over the source split into bounded pieces, all of them
              (the owner's ruling: piece it, discard nothing)

Both arms run the SAME model, the SAME master list and the SAME gold, so the
difference is attributable to the input shape.

WHY IT SEARCHES EVERY BUCKET, AND RESOLVES THE KIND (#15960)
-----------------------------------------------------------
Three instrument defects made the acceptance number structurally unreachable —
a measurement that cannot report success is not a measurement:

  1. **`kind_match` was an exact string comparison** between a declared kind and
     the ladder's RAW cell. The ladder writes its kinds backticked
     (`` `agent-ops:rule` ``) and, under a namespace it does not declare, on 28
     rows as `core:rule` and on 25 as `core:statement` (53 rows over those two
     spellings; 94 over every `core:*` label), while an emission never carries a
     backtick.
     No emission could ever equal that cell, so the score was `0` BY
     CONSTRUCTION. The gold and the emission are now both RESOLVED against the
     master vocabulary with `kind_oracle.resolve_kind` — the same resolver, and
     the same `kind_menu`/`kind_index`/`UNRATED_KINDS`, that `tools/kind_oracle.py`
     uses — so a spelling that names exactly one declared kind is scored as that
     kind, and a spelling that names none (`core:observation`) or two is reported
     as the vocabulary question it is rather than as a model miss.
  2. **It searched `points` only.** Every Point carries `pointKind:
     "statement"`, while the typed Objects the packs declare (`agent-ops:rule`,
     `core:target`, `dev:bug`) are emitted into `entities` and the typed Events
     (`core:decision`, `core:friction`, `core:experiment`) into `events`. Two
     thirds of the operating model were invisible to the scorer — both as a
     content match and as a kind match. `BUCKETS` is now the three of them, and
     each result records WHICH bucket matched.
  3. **The `raw` arm dropped `relations`**, and `_is_linked()` only looked at
     `about_entities`/`slots`. A row recovered as a connected entity-plus-edge
     scored as unlinked because the edge had been discarded before scoring, and
     an item that participates in an operator (the other half of the operating
     model) was never recognised. `relations` is preserved by the merge, and
     `_is_linked()` reads relation and operator participation too.

WHY A NAME IS SCORED BY A DIFFERENT RULE (#15960 open decision 2)
-----------------------------------------------------------------
An Object is emitted as `{name, kind, lifecycle, supersedes, note}` — its only
free text is `note`. A two-word name cannot COVER a twelve-word ladder sentence
(the real ladder's rows carry 4–26 content words, median 12), so scoring an
entity by "how much of the row does it contain" makes the Object bucket
unreachable for a reason that has nothing to do with the model: measured, a
two-word name clears the 0.45 threshold on **1 of 45** rows, a three-word name on
4. The question a name CAN answer is the one that matters anyway — *was this
Object named in the row?* — so the entity bucket also matches by NAME
CONTAINMENT (`_named_in_row`), and `matched_by` records which rule credited the
row. That is not a looser threshold in disguise: the name's content words must
ALL appear in the row and the name must carry at least two of them, so a generic
one-word name cannot credit anything.

WHAT IT DOES NOT DO
-------------------
- It does not assert the pack's business logic is *correct*, only whether the
  emitted graph is connected and typed the way the pack's kinds describe.
- It does not grade relation *semantics* (does `supports` mean what the operator
  says); that needs the typed-edge vocabulary and is a later stage.
- **Its connectivity is not a re-implementation of the write path, and where it
  cannot call the write path it says so.** A relation counts only when
  `_assemble_relations` — the writer's own predicate — keeps it, so no arm of that
  gate can drift. ELEVEN residuals remain, all stated at their source rather than
  left to be discovered: a relation whose endpoint resolves only against a STORED
  row (#15701) reads as dropped here, because a single emission has no store; a
  relation naming an entity S3 **HELD** is dropped by the write path and counted
  KEPT here, because the hold set is an identity verdict only a store can give
  (the writer resolves against `payload_entities`, which is POST-hold); a claim
  connected only through an `about_entities`/`subject`/`object` surface that S3
  held is counted connected here while the writer STRIPS that surface from the
  carrier (#11653), so the graph receives a less-connected claim; the TOPIC CHANNEL
  itself is store-gated (`sdk.commit_session` attaches `about_entities` only inside
  `if dedup == DEDUP_NEW:`, and "a dedup hit … writes no edge"), so re-capturing a
  claim the graph already holds — this tool's own repeated use — credits an edge
  that only the FIRST capture created, or that NO capture created when the canonical
  came from a minted `statement` Point (a false pass, not just an unattributable
  one); a reference
  Layer 1 cannot resolve refuses the WHOLE session rather than one item
  (`commit_schema` + `sdk.commit_session`'s `ok=False` before the POST), which is
  disclosed as `dangling_entity_refs` because it cannot be expressed per row —
  ⛔ while an unresolvable subject/object SLOT is instead DROPPED by
  `_resolve_slot_refs` ("a stray slot must never sink the whole commit"), so it
  costs connectivity and nothing else; a reference credited through a carrier the
  write path DROPS WHOLE is not credited here either — an empty-content item and an
  intra-batch duplicate (POINT and EVENT, `_payload_items`) are both modelled, but the
  writer's CONSOLIDATION decision (`classify_consolidation`: a NOOP/MERGE folds the
  point onto an existing node, so `emitted_points` counts a point the graph merges
  away) is store-side like the `#15701` arm and is NOT modelled; a name the writer routes through
  the BINDER rather than the topic channel — a §5 SUBJECT-kind entity named by
  `about_entities` — credits nothing here, because the binder reads the claim's
  `slots` (#1370/#4934), and the LANDED label comes from `kind_guards.resolve`, whose
  PACK half is called with an empty install set (a pack guard whose premise needs the
  graph's installed packs ABSTAINS here and the declared layer stands, so a
  pack-redirected name is judged by its declared layer — under- AND over-count
  depending on the direction of the redirect); the writer's KIND REPAIRS are modelled only
  where the caller supplies the master list — `score(master=…)` (which `main()`
  does) runs `_clean_slots` with the real vocabulary, so a minted slot kind is
  repaired exactly as the writer repairs it, while a caller that passes no master
  leaves that kind unrepaired and scores the slot unbound (UNDER-count, and the
  `unbound_refs` label says "does not resolve" rather than the false "names no
  emitted entity"); with a master list, a RECOGNIZED entity-kind case variant is
  canonicalized to the declared spelling before identities, labels, sibling
  conflicts and guards (as `execute_embed` does), while an ENTITY's
  out-of-vocabulary kind is repaired by `execute_embed` to `_ENTITY_FALLBACK` and
  that arm is NOT modelled, so a slot naming the repaired kind scores unbound
  (under-count) while one naming the emitted kind is credited where the graph
  would have the repaired one (over-count); the binder's THRESHOLDS are its module defaults
  (`decide_binding`), so a deployment with `TORTOISE_SUBJECT_TAU_*` set moves the
  writer's boundary and not this one; the binder also resolves its target against
  the STORE (`_resolve_target`) and only edges a `created_here` point, neither of
  which one emission can see — the same under-count arm as the store-gated half;
  and operator connectivity errs in BOTH directions, in more
  than one state. It
  UNDER-counts where the writer MINTS an endpoint it cannot resolve (#2552); it
  OVER-counts where the mint is instead REFUSED or HELD — a `MITIGATES` target pair
  carrying a mechanism a target cannot declare, a target naming a GRAPH entity that
  was not re-emitted this session (#4716 — the emitted-entity refusal IS modelled
  statically), and an `unresolved`/`partial` identity lookup that HOLDS the endpoint
  with its edge (#10997 S3). `_operator_endpoints` is the authoritative
  enumeration of those arms. Operator-derived `linked` is therefore not a
  conservative bound in either direction: read it as approximate. Relation-derived
  connectivity is exact only up to that same store-less hold blind spot — it is
  not "the exact half".

WHAT IS MODELLED, so a reader (and a reviewer) can bound what is left
------------------------------------------------------------------------
The writer's decision is DELEGATED wherever it is a pure function, and re-derived
only where it is not:

* the emitted-entity key `(name, bare kind)`, the slot cleaning (`_clean_slots`,
  including the #5060/confidence coercion), the dedupe key (`_norm`), the relation
  arrival rule (`_relation_candidates`), the relation keep predicate
  (`_assemble_relations`) and the #10360 value-fidelity refusal
  (`_refuse_rewritten_value`, with its arm and its hard-cut fail-open) are CALLED,
  not copied;
* the POPULATION is the writer's, not the emission's: `_payload_items` is the one
  list every reader uses — the credit path (`_candidates`) and the reference and
  disclosure paths alike — and it models the four drops that discard a carrier whole
  (empty content after the clamp; point duplicate; event duplicate; the #10360
  refusal; a nameless entity);
* the CHANNELS are the writer's: `about_entities` is points-only (an Event's entries
  materialize no `about*` edge, #8653), a §5 Subject-kind name is skipped by the
  topic channel for the binder (#1370/#4934), the binder is point-only, and its target
  lookup is LABEL-scoped — an `object` slot naming a Subject-kind entity cannot bind,
  and a `subject` slot naming an entity a guard REDIRECTED away from the subject
  label (an `owner/name` declared `core:naturalPerson` lands `core:Project`) cannot
  bind either, decided from the landed layer the entity is emitted with;
* Layer 1's raw entity-reference comparison, and the binder's gates
  (`is_subject_kind`, `decide_binding`), are modelled with the writer line each
  mirrors;
* the OPERATOR IDENTITY is one reader (`_emit_identity`): the writer's `_resolve` over
  the emitted atoms with its own three ref spellings, its `src == dst` self-edge gate
  on RESOLVED ids — where an UNRESOLVED ref's identity is the MINT's own key
  (`_norm(_write_span(ref, _MAX_CONTENT))`), AND the keys the #2552 mint pre-pass
  registers, which the operator pass' maps already hold because the mint runs first
  (so a ref that names no emitted atom can still resolve, to a node ANOTHER ref minted —
  two refs folded onto one minted node are one side) — the `emitted_edges` pair ledger
  as it ACCUMULATES a materialised target IMPL, the writer's OPERATOR-PASS coercion of
  a ref (`str(o.get(side, ""))`, deliberately NOT `or ""`: that `or ""` is the mint
  PRE-PASS', so a falsy-but-present ref is coerced by one pass and never minted by the
  other), its ENTITY guard keyed on `_endpoint_keys` (the ref's truncated and
  whitespace-collapsed windows, matched against the same key set built from the entity
  names — a raw fold is NOT that key), and the NAND-direction canonicalization the
  writer applies BEFORE that ledger records the pair. Its turns come from the writer's own
  `_resolve_source_turn` over the TRANSCRIPT — the verbatim quote is the anchor and the
  emission's `source_turn_id` is ADVISORY, so a caller that passes no transcript gets
  the writer's own answer for that input — and they cover MINTED endpoints too (the
  writer builds `turn_by_point` over `payload_points` after its mint pre-pass). A side
  that resolves to NOTHING drops the operator WHOLE — in the count AND in the endpoint
  leg, which credited the resolvable side of a half-resolved operator before. The
  payload count, the materialised-target decision and the endpoint leg are therefore
  one decision rather than three approximations of each other;
* EVERYTHING ELSE is a residual, and the list above is the whole of it. A reviewer
  should treat an arm named there as DECLARED, not as a finding; an arm that is
  neither modelled nor declared is a finding.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — this repo pins 3.12, and a
# 3.11+/3.12-only construct reached through them would fail first with an UNATTRIBUTED
# error, which reads as "this tool is broken" (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/operating_model_probe.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/operating_model_probe.py --help`"
    )

import argparse
import collections
import functools
import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tortoise.extractor_v2 import _SlotEntityIndex

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tools"))

import kind_oracle as oracle  # noqa: E402
import s1_survival as S  # noqa: E402

#: Every bucket an operating-model row can be emitted into:
#: ``(label, key, text fields, kind fields, matches_by_name)``.
#:
#: The label is what a result records as the bucket that MATCHED, so a reader can
#: see whether a row landed as a claim, a typed Object or a typed Event — the
#: three shapes the packs describe, and the three the pre-#15960 scorer could not
#: distinguish because it only looked at the first.
#:
#: The TEXT fields are JOINED before scoring. `OUTPUT_CONTRACT` emits
#: ``points[content]``, ``events[content]`` and ``entities{name, note}`` — an
#: entity carries NO `content`/`description`, which is exactly why it needs the
#: name-containment rule below; the extra entity fields are read defensively
#: because a STORED row carries its own free text, and joining them cannot lose a
#: match. The KIND field is the ONE field the writer READS for that section — `pointKind`,
#: `kind`, `eventKind`. ⛔ Not a preference order: `execute_embed` never reads `kind` on a
#: point or an event, and never reads `objectKind`/`subjectKind` on an emission, so
#: accepting them scored a kind the graph does not land (round-11 review).
BUCKETS = (
    # ⛔ `content` ONLY: `execute_embed`'s `pt_entry` carries `content` (plus its id,
    # quote, about_entities, slots, when…), never `name` — crediting a row on a point's
    # `name` scored text the graph discards (round-14 review).
    ("point", "points", ("content",), ("pointKind",), False),
    # ⛔ `name` ONLY. `execute_embed` builds an entity as
    # `{"name", "kind", "passes_frequency_gate"}` and `commit_schema.Entity` is
    # `extra="forbid"`, so `note`/`description`/`rationale`/`summary`/`content` NEVER
    # reach the graph — crediting a row on one of them inflates `matched_and_linked` with
    # text the write path discards (round-13 review).
    ("entity", "entities", ("name",), ("kind",), True),
    # ⛔ `content` ONLY, for the same reason: `ev_entry` carries content/eventKind/
    # about_entities/slots/confidence/id/source_ref and nothing else.
    ("event", "events", ("content",), ("eventKind",), False),
)

#: How many content words a NAME must carry before containment may credit a row.
#: A one-word name (`Team`, `Revenue`) is not a distinguishing label — it appears
#: in almost every sentence — so crediting on it would saturate the metric instead
#: of measuring it.
NAME_MATCH_MIN_WORDS = 2

#: The operator mechanisms the write path admits. `extractor_v2.py` upper-cases
#: `op_type` and drops anything else outright ("operator with unknown op_type …
#: dropped"), BEFORE any endpoint is resolved — so an operator carrying an
#: unrecognised mechanism never reaches the graph and cannot connect a row.
OPERATOR_TYPES = frozenset({"IMPL", "NAND", "COHERENCE", "MITIGATES"})

#: Identity namespaces for nodes an operator ref can address. A ref resolves to an
#: emitted atom (identified by its folded name) or to a MINTED node (a token). The
#: writer keeps both in ONE `point_ids` map, so a string prefix would collide with a
#: real content spelling; a tuple cannot (#15960 round-24 review).
_MINT_TOKEN = "minted"
_UNRESOLVED_TOKEN = "unminted"


def _writer_population() -> dict:
    """The writer's OWN rules `_payload_items` applies — imported once, no copies.

    Every entry is a pure function or constant of `execute_embed`'s drop gates. They
    are CALLED rather than re-implemented, so this module cannot drift from the write
    path on a rule the writer owns (the discipline the module states for
    `_clean_slots`, `_assemble_relations` and `_relation_candidates`).
    """
    from tortoise.extractor_v2 import (
        _MAX_CONTENT,
        _MAX_QUOTE,
        _norm,
        _refuse_rewritten_value,
        _state_value_verbatim_enforced,
        _write_span,
        _write_span_is_hard_cut,
    )

    return {
        "MAX_CONTENT": _MAX_CONTENT,
        "MAX_QUOTE": _MAX_QUOTE,
        "norm": _norm,
        "refuse_rewritten_value": _refuse_rewritten_value,
        "state_value_verbatim_enforced": _state_value_verbatim_enforced,
        "write_span": _write_span,
        "write_span_is_hard_cut": _write_span_is_hard_cut,
    }


def _as_dicts(value, *, mapping_ok: bool = True) -> list[dict]:
    """A section as a list of mappings.

    Two shapes are tolerated — but ONLY when ``mapping_ok`` is true: an id-keyed
    mapping (ALL of whose values are mappings) is unwrapped, and a SINGLE item
    emitted where a list was asked for is kept as one item. The second is not hypothetical — the writer's own RELATION
    reader recovers "the realistic mistype (the triple where a list was asked for)",
    so treating such a mapping as its VALUES (three strings) would silently drop an
    item the product keeps.

    ⛔ ``mapping_ok=False`` for every section the writer does NOT recover that
    mistype in. The recovery is relations-only (`_relation_candidates`), and
    `_assemble_relations` is handed the RAW embed list so it applies its own;
    `points`/`entities`/`events`/`operators` are read by the pipeline as plain
    sequences, so a bare triple there yields ZERO items and no edge. Tolerating it
    credited connectivity the graph never receives (#15960 review).
    """
    if isinstance(value, dict):
        if not mapping_ok:
            return []
        value = (list(value.values())
                 if value and all(isinstance(v, dict) for v in value.values())
                 else [value])
    if not isinstance(value, (list, tuple)):
        return []
    return [v for v in value if isinstance(v, dict)]


def _bare_kind(kind) -> str:
    """The writer's slot key for a kind — DELEGATED, so there is no second copy."""
    from tortoise.commit_schema import _bare_kind as writer_bare_kind

    return writer_bare_kind(kind)


@functools.lru_cache(maxsize=1)
def _norm_fn():
    """`extractor_v2._norm`, resolved on first use and reused — the writer's own."""
    return _writer_population()["norm"]


def _fold(name: str) -> str:
    """The writer's own identity for an endpoint spelling — DELEGATED to `_norm`.

    ⛔ This used to carry a SECOND copy of the fold (`" ".join(str(s).split()).lower()`)
    whose docstring claimed it *was* `extractor_v2._norm`. The copy agreed on every
    `\\s`-equivalent spelling and DIVERGED on a falsy non-str input
    (``_fold(0) == "0"`` vs ``_norm(0) == ""``) — unreachable from today's call
    sites, but a second owner of the identity is drift waiting for a caller
    (round-16 review). Delegating also keeps the property the copy documented:
    `lower()`, not `casefold()` (``"straße".casefold() == "strasse".casefold()``
    while the writer keeps them DISTINCT nodes, and the extra collapse would drop an
    edge the graph carries).
    """
    return _norm_fn()(name)


def _about_entity_names(item: dict) -> tuple[set[str], list[str]]:
    """``about_entities`` in the shape the payload actually carries — RAW entries.

    ⛔ The reference is NOT stripped. The extractor builds it as
    ``[str(a) for a in (p.get("about_entities") or []) if isinstance(a, str) and a.strip()]``
    — a truthiness FILTER, but the string is kept as emitted — while Layer 1
    compares it by equality against the entity name, which the extractor DOES strip
    (``name = str(e.get("name", "")).strip()``). So ``"Retention "`` names no
    emitted entity and refuses the session. Stripping it here (round-2 review P1)
    credited a padded entry the graph never receives.

    ⛔ The value is ITERATED exactly as the extractor iterates it
    (``for a in (p.get("about_entities") or [])``), so a container that is not a
    list is NOT a one-element list: a bare STRING contributes its CHARACTERS and a
    bare MAPPING its KEYS, both of which Layer 1 then refuses one by one. Wrapping
    them modelled a container the writer never sees, and credited a session the
    graph refuses entirely (round-5 review).

    A non-string entry INSIDE the iterable is FILTERED by the extractor before the
    payload, so it names nothing and refuses nothing — it is returned as
    ``ignored`` rather than reported as a session refusal.
    """
    names: set[str] = set()
    ignored: list[str] = []
    raw = item.get("about_entities")
    if raw is None:
        return names, ignored
    try:
        entries = list(raw)
    except TypeError:
        # the writer raises here too (`for a in 5`); a probe must not, so treat an
        # uniterable value as naming nothing and refuse nothing.
        return names, ignored
    for entry in entries:
        if isinstance(entry, str):
            if entry.strip():
                names.add(entry)
        elif entry not in (None, ""):
            ignored.append(repr(entry)[:60])
    return names, ignored


def _bound_slot_keys(item: dict, bucket: str,
                     entity_keys: _SlotEntityIndex | None = None,
                     master: dict | None = None,
                     slot_targets: dict[tuple[str, str], str | None] | None = None
                     ) -> tuple[set[tuple[str, str]], list[str]]:
    """The slot references that become an EDGE — `bind_point_subjects`' own gates.

    The writer's gates on a fresh graph:

    * **POINTS ONLY.** `subject_binding._ROLE_TARGET` is subject/object and its only
      call site is `bind_point_subjects` (`sdk.py`), so an EVENT's slot refs are
      validated and then never bound — no edge (#15960 review).
    * **subject/object ONLY.** The `event` role is event-as-CONTENT (#1417 B2):
      `_resolve_slot_refs` passes it through untouched and NOTHING resolves it
      (#11021).
    * **`(name, bare kind)`**, the Layer 1 key (`commit_schema.entity_keys`) — its
      `SlotRef.kind` is a REQUIRED non-empty field, and `_resolve_slot_refs` DROPS a
      ref that does not match.
    * **THE BINDER'S OWN REFUSALS.** A `subject` whose kind the §5 vocabulary does
      not declare is refused (`is_subject_kind`, D2), and any role whose
      `confidence` is not ``bound`` (``decide_binding``: fail-closed below
      ``tau_lo``, bound from ``tau_hi``) is refused too. Both are pure functions,
      so they are CALLED, not re-implemented — a ref the binder refuses creates no
      edge, and crediting it would over-count by construction.
    * **THE TARGET'S LABEL.** `_ROLE_TARGET` maps `object` → ("Object", "aboutObject")
      and `_resolve_target` looks the node up by that LABEL
      (`MATCH (n:{label} {id:$id})`), while the write door creates a §5 Subject-kind
      entity as a `:Subject` (`is_subject_kind(_ekind)` → `create_entity("subject" |
      "object", …)`). So an `object`-role slot naming a Subject-kind entity can never
      bind — decidable statically, and the mirror of the `subject`-role gate above.
      The declared residual covers `_resolve_target` as an UNDER-count (store-gated);
      this is the other direction and is not store-dependent (round-7 review).
    * **STORED KIND.** The binder compares the resolved target's kind with
      the slot, treating only core and bare spellings as equivalent.

    Returns (keys, unbound) where ``unbound`` names the refs no edge will exist for.
    """
    from tortoise.extractor_v2 import _slot_identity
    from tortoise.subject_binding import BOUND, decide_binding, is_subject_kind

    keys: set[tuple[str, str]] = set()
    unbound: list[str] = []
    emitted = entity_keys.emitted if entity_keys else {}
    slot_targets = slot_targets or {}
    slots = _cleaned_slots(item, master, entity_keys)
    for role in ("subject", "object"):
        refs = slots.get(role) or []
        if bucket != "point":
            # ⛔ An EVENT's slots are cleaned and `_resolve_slot_refs`-filtered like
            # a Point's, and then NOTHING binds them (`bind_point_subjects` is the
            # only binder and it is point-only) — so each one buys no edge. Only the
            # ones naming no emitted entity are reported, because those are the ones
            # the write path takes something away from; a resolvable event slot is a
            # reference the model got right and the graph simply does not carry.
            unbound.extend(f"{r['name']} [{r['kind']}] (event slots bind nothing)"
                           for r in refs
                           if not any(_bare_kind(k) == _bare_kind(r["kind"])
                                      for k in emitted.get(r["name"], ())))
            continue
        for ref in refs:
            name, kind = ref["name"], ref["kind"]
            tag = f"{name} [{kind}]"
            if role == "subject" and not is_subject_kind(kind):
                unbound.append(f"{tag} (kind is not a Subject kind)")
                continue
            identity, normalized = _slot_identity(name, kind)
            # _clean_slots already required an exact kind for recovered actors.
            # Explicit references need only the bare kind until the binder runs.
            if not any(_bare_kind(k) == _bare_kind(kind) for k in emitted.get(name, ())):
                unbound.append(f"{name} [{normalized}] (slot does not resolve against emitted entities)")
                continue
            # The binder resolves by label and name, then compares the stored kind.
            target = (identity, role)
            if role == "subject" and target not in slot_targets:
                unbound.append(f"{tag} (the target LANDed as an :Object — the "
                               f"subject-role lookup is label-scoped to :Subject)")
                continue
            if role == "object" and target not in slot_targets:
                unbound.append(f"{tag} (the target is a :Subject node — the "
                               f"object-role lookup is label-scoped to :Object)")
                continue
            if decide_binding(ref.get("confidence")) != BOUND:
                unbound.append(f"{tag} (confidence does not bind)")
                continue
            if slot_targets.get(target) != normalized:
                unbound.append(f"{tag} (slot does not resolve against emitted entities)")
                continue
            keys.add((identity, normalized))
    return keys, unbound


def _cleaned_slots(item: dict, master: dict | None,
                   entity_keys: _SlotEntityIndex | None) -> dict:
    """The item's ``slots`` as the write path FIRST sees them — ASKED, not copied.

    `_clean_slots` is the writer's own deterministic pre-Layer-1 pass: it drops a
    non-list role, a non-dict ref and a blank name/kind, REPAIRS a minted kind
    against the master vocabulary, and coerces ``confidence`` with ``float()`` and a
    [0,1] clamp. ⛔ Copying that coercion is how ``"0.9"``, ``1.5`` and ``True`` came
    to be scored UNBOUND while the writer binds them (round-3 review): the gate read
    a string where the writer had already produced a float.

    ``master`` is threaded through from :func:`score` — pass the real list and the
    KIND REPAIR comes for free; pass nothing and an out-of-vocabulary slot kind is
    left unrepaired, which is the under-count residual stated at the module level
    (the writer repairs it and the slot then resolves).
    """
    from tortoise.extractor_v2 import _clean_slots

    raw = item.get("slots")
    if not isinstance(raw, dict):
        return {}
    return _clean_slots(raw, [], "", master, entity_keys=entity_keys) or {}


def _entity_payload_kind(item: dict) -> str:
    """An emitted entity's kind as the PAYLOAD carries it — stripped, never bare.

    ⛔ `kind` ONLY: `execute_embed` builds both the Layer-1 key and the payload from
    `e.get("kind")` and defaults anything else, so reading
    `objectKind`/`subjectKind` here would key a stored-row shape differently from the
    writer (round-4 review).

    ⛔ And the SPELLING is kept here: `is_subject_kind` is a RAW comparison
    (`kind_layers.declares_subject` rejects a case variant by design). A recognized
    variant is resolved to its DECLARED spelling by `_canonical_entity_kinds` when
    the caller supplies the master list, exactly as `execute_embed` resolves it
    before the writer computes labels, sibling conflicts and guards; lower-casing
    here instead would invent a spelling the writer never uses.
    """
    kind = item.get("kind")
    if not str(kind or "").strip():
        # ⛔ the writer DEFAULTS a missing entity kind before either use
        # (`execute_embed`: `kind = str(e.get("kind", "")).strip() or "core:other"`),
        # so a slot naming `core:other` resolves against it. Reading the raw absent
        # kind instead scored that slot unbound (round-3 review).
        from tortoise.extractor_v2 import _ENTITY_FALLBACK

        kind = _ENTITY_FALLBACK["kind"]
    # ⛔ the `unclassified` SENTINEL is repaired before the key, exactly as
    # `execute_embed` does (`elif kind.lower() == UNCLASSIFIED: kind = _ENTITY_FALLBACK`),
    # and it needs no vocabulary. Without it two emissions of ONE name — `unclassified`
    # and `core:other` — were two nodes here and one to the writer (round-11 review).
    from tortoise.extractor_v2 import _ENTITY_FALLBACK as _EF
    from tortoise.extractor_v2 import UNCLASSIFIED as _UNCLASSIFIED

    if str(kind).strip().lower() == _UNCLASSIFIED:
        kind = _EF["kind"]
    return str(kind).strip()


def _entity_slot_key(item: dict) -> tuple[str, str]:
    """Credit the same stored identity and namespace at both ends of a slot."""
    from tortoise.extractor_v2 import _slot_identity

    return _slot_identity(_item_name(item), _entity_payload_kind(item))


def _canonical_entity_kinds(embed_list: dict, master: dict | None) -> dict:
    """Resolve recognized entity-kind spellings as `execute_embed` does (#5202).

    The extractor repairs a recognized case variant to the master's declared
    spelling before Layer 1 and the SDK's label/conflict check, so a slot, a
    sibling declaration and a guard all see `core:naturalPerson` where the model
    emitted `core:naturalperson`. `_ObjectKindCanon.resolve` keys the full spelling,
    so a namespace boundary is preserved, and an unrecognized spelling is left
    untouched (the out-of-vocabulary repair is the stated residual).
    """
    if not master:
        return embed_list
    from tortoise.extractor_v2 import _object_kind_canonical

    entities = embed_list.get("entities")
    if not isinstance(entities, list):
        return embed_list
    canon = _object_kind_canonical(master)
    out: list = []
    changed = False
    for item in entities:
        if isinstance(item, dict):
            kind = _entity_payload_kind(item)
            resolved = canon.resolve(kind)
            if resolved is not None and resolved != kind:
                item = {**item, "kind": resolved}
                changed = True
        out.append(item)
    return {**embed_list, "entities": out} if changed else embed_list


def _payload_entities(items: list[dict], *, for_slots: bool = False) -> list[dict]:
    """Preserve exact relation endpoints while modelling the slot write order."""
    from tortoise.extractor_v2 import _merge_key
    from tortoise.subject_binding import _normalize_kind

    entities: dict[tuple, dict] = {}
    for item in items:
        name = _item_name(item)
        if not name:
            continue
        kind = _entity_payload_kind(item)
        if for_slots:
            # A correction keeps its first position. Punctuation variants
            # remain separate writes until the writer folds the name.
            entities[_merge_key("entities", {"name": name, "kind": kind})] = item
        else:
            entities.setdefault((name, _normalize_kind(kind)), item)
    return list(entities.values())


def _reconcile_slot_names(embed_list: dict, slot_entities: list[dict]) -> dict:
    """Vet participant spellings against the corrected entities, leaving other refs exact."""
    from tortoise.vet_gate import apply_vet

    carriers = {key: _as_dicts(embed_list.get(key), mapping_ok=False)
                for key in ("points", "events")}
    # Vet only slots so the probe still sees the original topic and relation endpoints.
    slots = {key: [{"slots": item.get("slots")} for item in items]
             for key, items in carriers.items()}
    vetted, _ = apply_vet({"entities": slot_entities, **slots}, {})
    return {**embed_list, **{
        key: [{**item, **refs} for item, refs in zip(items, vetted[key], strict=True)]
        for key, items in carriers.items()}}


def _payload_items(embed_list: dict, label: str, key: str) -> list[dict]:
    """The items `execute_embed` actually PUTS on the payload, in its own order.

    ⛔ A carrier the write path DROPS WHOLE contributes no reference, so crediting one
    through it invents an edge. FOUR of those drops are decidable on the emission and
    modelled here — all four are `execute_embed`'s own:

    * an item whose content is EMPTY after the writer's clamp is dropped whole — points
      through `_write_span`, events through a hard `[:_MAX_CONTENT]` cut, the two
      DIFFERING transform the dedupe key depends on — so the reference it carried dies
      with it (#9906);
    * a POINT whose ``_norm``-ed content already appeared EARLIER in the same list is an
      intra-batch duplicate and is SKIPPED (``point_ids`` keeps the first occurrence,
      and the duplicate's own refs are never forwarded);
    * an EVENT duplicate is skipped the same way, on the same key —
      ``event_contents`` (`extractor_v2`, `n = _norm(content); if n in
      event_contents: continue`), which is a `set`, not an id map, so the FIRST
      occurrence survives and the duplicate's refs die with it. (Modelling events as
      written twice credited an edge and raised a session-failure alarm for a
      reference Layer 1 never sees — round-6 review P1.); and
    * a POINT the #10360 value-fidelity rule REFUSES (its `quote` was rewritten) is
      dropped whole, and a NAMELESS entity is dropped whole — both before any payload
      reader sees them.

    ⛔ The content is read as ``str(item.get("content", ""))`` — with NO ``or ""`` —
    because that is the writer's own form (`_raw_content = str(p.get("content",
    "")).strip()`) and the #5060 contract depends on it: a falsy-but-PRESENT content
    (`None`, `0`, `False`, `[]`) is WRITABLE as its coerced text ("None", "0", …), so
    collapsing it to "" here dropped a carrier the graph receives (round-6 review P2).

    ⛔ This is the ONE population every reader uses — the CREDIT path (`_candidates`)
    and the reference/disclosure paths alike. Two populations is the module's stated
    sin: a row credited to an item the graph never receives reports a `kind_match` for
    an emission that does not exist (round-7 review).

    NOT modelled, and stated rather than hidden: a non-dict entry is skipped there
    (handled by ``_as_dicts`` here).
    """
    items = _as_dicts(embed_list.get(key) or [], mapping_ok=False)
    if label == "entity":
        return _payload_entities(items)
    W = _writer_population()
    out: list[dict] = []
    seen: set[str] = set()
    for item in items:
        # ⛔ the writer's OWN coercion and clamp, in its order: `_raw_content =
        # str(p.get("content", "")).strip()` then `content = _write_span(…, _MAX_CONTENT)`,
        # and the empty test is on the CLAMPED text. Read as `str(item.get("content",
        # ""))` with NO `or ""` — the #5060 contract makes a falsy-but-present content
        # (`None`, `0`, `False`) WRITABLE as its coerced text.
        raw = str(item.get("content", "")).strip()
        # ⛔ the two sections are CLAMPED DIFFERENTLY, and the difference is the dedupe
        # key: a POINT goes through `_write_span` (token-safe, so a split numeral is
        # dropped), an EVENT through a hard `[:_MAX_CONTENT]` cut (`extractor_v2`,
        # `content = str(ev.get("content", "")).strip()[:_MAX_CONTENT]`). Using the span
        # for both collapsed two long events that the writer keeps DISTINCT, called the
        # second a duplicate, and so reported a commit (and a score) for an emission
        # Layer 1 refuses — the false pass this module exists to remove (round-9 review).
        content = (W["write_span"](raw, W["MAX_CONTENT"]) if label == "point"
                   else raw[:W["MAX_CONTENT"]])
        if not content:
            continue
        # both sections dedupe intra-batch on `_norm(content)` — points via
        # `point_ids`, events via `event_contents`; the FIRST occurrence survives.
        folded = W["norm"](content)
        if folded in seen:
            continue
        if label == "point":
            # ⛔ the #10360 value-fidelity refusal drops the point WHOLE, and it is
            # ARM-guarded plus `elif`-gated on the hard cut (`_hard_cut` fail-opens the
            # judgement). Delegated to the writer's own pure predicate, in the writer's
            # own order — a point it refuses never reaches Layer 1, so neither its own
            # `about_entities` nor its slot refs buy an edge (round-7 review).
            quote = W["write_span"](str(item.get("quote") or "").strip(),
                                    W["MAX_QUOTE"])
            armed = W["state_value_verbatim_enforced"]()
            hard_cut = armed and (
                W["write_span_is_hard_cut"](raw, W["MAX_CONTENT"])
                or W["write_span_is_hard_cut"](
                    str(item.get("quote") or "").strip(), W["MAX_QUOTE"]))
            if not hard_cut and W["refuse_rewritten_value"](
                    content, quote, warnings=[], armed=armed):
                # ⛔ REGISTER AFTER the refusal, never before: the writer's
                # `point_ids[n] = pid` runs at the END of its loop body
                # (`extractor_v2`), so a REFUSED point never occupies the key — a
                # later same-content point is still emitted. Registering first made
                # that survivor look like a duplicate and scored its row
                # `matched=False` for a claim the graph holds (round-8 review P1).
                continue
        seen.add(folded)
        # ⛔ the LANDED content, not the emitted one: the writer stores the CLAMPED text
        # and keys `point_ids`/`event_ids` on `_norm` of THAT, so a credit or an operator
        # endpoint read against the unclamped field describes a string the graph does not
        # hold — in both directions (a row matching only past the cut scored a match; an
        # endpoint spelled as the clamped text credited nothing). (round-15 review)
        out.append({**item, "content": content})
    return out


def _entity_ref_keys(embed_list: dict,
                     entity_keys: _SlotEntityIndex | None = None,
                     master: dict | None = None,
                     subject_names: set[str] | None = None,
                     slot_targets: dict[tuple[str, str], str | None] | None = None
                     ) -> tuple[set[str], set[tuple[str, str]]]:
    """What the emission's claims REFERENCE, in the entity's two key spaces.

    An Object is connected when a Point/Event is ABOUT it — the product's most
    common Object linkage — and an entity carries neither field itself (#15960
    review). Returned as (``about_entities`` names, BOUND point-slot keys) so each
    is compared in the key the writer actually uses for it, and so a slot the binder
    refuses credits nothing.

    ⛔ ``subject_names`` (the emitted entities whose kind is a §5 Subject kind) are
    REMOVED from the name set: the writer skips the topic channel for them, so an
    ``about_entities`` entry naming one creates NO edge (see `_is_linked`).
    """
    names: set[str] = set()
    keys: set[tuple[str, str]] = set()
    for label, key, *_rest in BUCKETS:
        for item in _payload_items(embed_list, label, key):
            about, _ignored = _about_entity_names(item)
            # ⛔ the topic channel is points-only (#8653): an Event's `about_entities`
            # names nothing the graph connects.
            if label == "point":
                names |= about - (subject_names or set())
            slot_keys, _unbound = _bound_slot_keys(item, label, entity_keys, master,
                                                   slot_targets)
            keys |= slot_keys
    return names, keys


def _unresolved_about_refs(embed_list: dict, entity_names: set[str]) -> list[str]:
    """``about_entities`` entries that name no emitted entity — a SESSION refusal.

    Layer 1 checks these against the emitted entity names and
    `sdk.commit_session` folds a `not l1.ok` into `ok=False` WITHOUT POSTing, so ONE
    of them means the capture writes NOTHING. That is a property of the SESSION and
    cannot be expressed as one row's `linked`, which is why it is reported here,
    once, where a reader cannot miss it.

    ⛔ This is NOT the slot case and must never be read as one: `_resolve_slot_refs`
    DROPS an unresolvable slot BEFORE Layer 1 runs ("a stray slot must never sink the
    whole commit"), so those are reported by `_unbound_slot_refs` instead and cost
    connectivity only.
    """
    out: set[str] = set()
    # ⛔ only the carriers that reach the payload: a reference on a dropped item never
    # meets Layer 1, so reporting it as a session refusal would claim the graph
    # receives nothing when the session commits (round-5 review).
    # ⛔ and only the carriers Layer 1 READS it on — `commit_schema` iterates
    # `payload.events` and `payload.points` for referential integrity, and
    # `execute_embed` builds an entity as `{name, kind, passes_frequency_gate}` with no
    # `about_entities` at all. So an ENTITY's own `about_entities` can never refuse a
    # session, and reporting one as the loudest alarm was a false claim (round-8 review).
    for label, key, *_rest in BUCKETS:
        if label == "entity":
            continue
        for item in _payload_items(embed_list, label, key):
            about, _ignored = _about_entity_names(item)
            out |= {n for n in about if n not in entity_names}
    return sorted(out)


def _unbound_slot_refs(embed_list: dict, entity_keys: _SlotEntityIndex,
                       master: dict | None = None,
                       subject_names: set[str] | None = None,
                       slot_targets: dict[tuple[str, str], str | None] | None = None,
                       entity_names: set[str] | None = None) -> list[str]:
    """References that buy no edge but refuse nothing — the session still commits.

    Four arms, none of which refuses Layer 1 — each costs an edge and nothing else,
    which is why none of them may be reported as a session failure:

    * a slot whose ``(name, bare kind)`` no emitted entity carries — DROPPED by
      `_resolve_slot_refs` before Layer 1 runs;
    * a slot past that gate that the BINDER refuses (a `subject` whose kind is not a
      §5 Subject kind, or a confidence that does not bind) — journaled, not silent;
    * an EVENT's slot naming no emitted entity — the same filter applies to event
      slots, and nothing would bind them anyway;
    * a non-string ``about_entities`` entry — FILTERED by the extractor; and
    * an ``about_entities`` entry naming a §5 SUBJECT-kind entity — the writer skips
      the topic channel for those (the binder owns that edge and reads `slots`), so
      no `aboutObject` edge is created (#1370/#4934); and
    * any RESOLVING ``about_entities`` entry on an EVENT — the topic channel is
      points-only, so an event's entries materialize no `about*` edge at all (#8653).
      ⛔ only the RESOLVING ones: an entry that names no emitted entity is a Layer-1
      refusal and belongs to `_unresolved_about_refs` alone, and reporting it in BOTH
      lists put one reference in two mutually exclusive modes (round-8 review).
    """
    out: set[str] = set()
    for label, key, *_rest in BUCKETS:
        if label == "entity":
            # `execute_embed` carries no `about_entities` on an entity, so nothing
            # there can buy an edge — or refuse one (round-8 review).
            continue
        for item in _payload_items(embed_list, label, key):
            about, ignored = _about_entity_names(item)
            out |= {f"{repr(x)[:40]} (not a string — filtered before the payload)"
                    for x in ignored}
            if label != "point":
                # the topic channel is points-only (#8653) — disclosed, not silently
                # ignored, so a reader does not read the entry as connectivity.
                out |= {f"{n} (an EVENT's about_entities materializes no edge — the "
                        f"topic channel is points-only, #8653)"
                        for n in about if n in (entity_names or set())}
            else:
                out |= {f"{n} (subject-kind: the binder owns that edge and reads slots, "
                        f"not about_entities)"
                        for n in about if n in (subject_names or set())}
            _, unbound = _bound_slot_keys(item, label, entity_keys, master, slot_targets)
            out.update(unbound)
    return sorted(out)


def _resolver(names: list[str]):
    """Map an endpoint spelling to the EMITTED spelling it resolves to, or None.

    Exact first, then the case/whitespace fold — the writer's own order
    (`_resolve_relation_endpoint`). Returning the emitted spelling (not the raw
    one) is what lets the self-edge test below compare exactly, as the writer
    does: two entities whose names differ only in case are DISTINCT Objects, so a
    raw fold test would wrongly drop a real edge.
    """
    names = [n for n in names if n.strip()]
    exact = {n: n for n in names}
    folded: dict[str, list[str]] = {}
    for n in names:
        # ⛔ DEDUPE the bucket, exactly as the writer's ONE fold index does
        # (`_endpoint_fold_index`: `if name not in bucket: bucket.append(name)`).
        # Appending a repeated spelling made ONE name look like two fold hits, so
        # the ambiguity test below refused it — losing an edge the writer keeps.
        # Duplicates are the normal case here: the `raw` arm concatenates pieces
        # without dedupe, and the operator leg resolves through the writer's
        # `_norm`-deduped `point_ids`, which carries a repeat onto the earlier
        # occurrence.
        bucket = folded.setdefault(_fold(n), [])
        if n not in bucket:
            bucket.append(n)

    def resolve(name: str) -> str | None:
        if name in exact:
            return exact[name]
        hits = folded.get(_fold(name)) or []
        if not hits:
            return None
        # ⛔ NO ambiguity refusal here. This resolver serves the OPERATOR leg only
        # (the relations leg delegates to the writer's `_assemble_relations`), and
        # that leg resolves through the `point_ids`/`event_ids` DICTS, keyed on
        # `_norm` — two spellings that fold together are ONE node there and the
        # operator is wired. The relations leg's "two entities one fold apart resolve
        # to nothing" rule is the writer's, and the writer now applies it itself.
        return hits[0]

    return resolve


def _kept_relations(embed_list: dict, entity_names: list[str]) -> list[dict]:
    """The relations the WRITE PATH itself would keep — ASKED, not re-implemented.

    `_assemble_relations` is a pure function of the emission, so the probe calls it
    instead of mirroring its gates. A mirror is a second, worse copy of the design:
    the writer drops a relation for a missing side, an unresolved endpoint, a
    self-relation, a missing `predicate` AND an undeclared verb, and refuses a
    fold-ambiguous endpoint — every one of those arms is a chance for the copy to
    disagree, and the disagreement is invisible (it moves the headline number with
    no diagnostic).

    ⛔ RESIDUALS, stated rather than hidden. The call passes no store, so:
    * an edge whose endpoint resolves only against a STORED row (#15701) reads as
      dropped here — the probe measures one emission in isolation, which has no
      store to resolve against; and
    * the writer passes `payload_entities` — its FINAL create list, which is
      POST-`_entity_holds` (`extractor_v2`: an S3-held entity is withheld from the
      payload, #11653) — while this call passes every emitted entity name. So a
      relation naming an entity S3 HELD is dropped by the write path and counted
      KEPT here. The hold set is an identity verdict only a store can give, so the
      probe cannot narrow it; relation-derived connectivity is exact only up to
      that set.
    """
    from tortoise.extractor_v2 import _assemble_relations

    kept, _dropped = _assemble_relations(
        embed_list, [{"name": n} for n in entity_names if n], [])
    return [r for r in kept if isinstance(r, dict)]


def _relation_count(embed_list: dict) -> int:
    """How many relations the WRITE PATH would consider — its own reader, its units.

    `_relation_candidates` is the writer's ONE arrival rule (#11333): a mapping
    ITEM arriving beside a list expands into its entries, so a section a naive
    reader calls "1 relation" can be two. Counting with a second reader made the
    report contradict itself — `1 relations (2 the write path would keep)` — which
    reads as an arithmetic bug in the instrument rather than as a shape the writer
    recovers.
    """
    from tortoise.extractor_v2 import _relation_candidates

    raw = embed_list.get("relations")
    if raw is None:
        # ABSENT, not falsy — the same distinction the writer draws (#11333).
        return 0
    return len(_relation_candidates(raw))


def _ref_forms(ref: str) -> list[str]:
    """The spellings `_resolve` probes for ONE operator ref — the writer's own three.

    ⛔ `extractor_v2`'s `_resolve` asks `_norm(ref)`, `_norm(ref[:cap])` AND
    `_norm(_write_span(ref, cap))` against `point_ids`/`event_ids`, because those maps
    hold the CLAMPED text while the model's ref is the point's `content` verbatim (the
    output contract's operator shape). Probing only the landed spelling made an over-cap
    point's operator edge credit nothing, and probing only the raw one made an endpoint
    spelled as the clamped text credit nothing — the same rule answers both
    (round-16 review).
    """
    W = _writer_population()
    text = str(ref or "").strip()
    forms = [ref, text, text[:W["MAX_CONTENT"]],
             W["write_span"](text, W["MAX_CONTENT"])]
    seen: list[str] = []
    for form in forms:
        if isinstance(form, str) and form not in seen:
            seen.append(form)
    return seen


_EMIT_IDENTITY = collections.namedtuple(
    "_EMIT_IDENTITY",
    "atoms points resolve_ref ident canonical_pair")


def _op_ref(entry: dict, side: str) -> str:
    """The writer's OPERATOR-PASS coercion of a ref: `str(o.get(side, ""))`.

    ⛔ NO `or ""`. The #2552 mint PRE-PASS does use `or ""`
    (`str(_op.get(_side, "") or "")`), so the asymmetry is the writer's own: a
    falsy-but-present ref (`0`, `False`) IS coerced by the operator pass — and resolves
    when a point of that coerced text exists — while the pre-pass mints nothing for it,
    and a side that then resolves to nothing drops the operator. Collapsing the ref here
    (`or ""`) dropped an operator the payload receives: the same #5060 class
    `_item_content` models for content and names (#15960 round-22 review).
    """
    return str(entry.get(side, ""))


def _operator_refs(embed_list: dict):
    """Every ref the #2552 mint pre-pass walks, in the writer's own order.

    That pre-pass runs BEFORE the operator pass and reads `src`/`dst` of every
    operator, then a `MITIGATES`' `target`/`target_edge` sides — so a ref naming no
    emitted atom can still be MINTED, and the operator pass' `_resolve` can then find
    a node ANOTHER ref created.
    """
    for op in _as_dicts(embed_list.get("operators") or [], mapping_ok=False):
        for side in ("src", "dst"):
            yield str(op.get(side) or "")
        target = op.get("target") or op.get("target_edge") or {}
        if isinstance(target, dict):
            for side in ("src", "dst"):
                yield str(target.get(side) or "")


def _emit_identity(embed_list: dict,
                   edus: list[dict] | None = None) -> _EMIT_IDENTITY:
    """The writer's operator identity for a ref — ONE reader for the whole module.

    `extractor_v2._resolve` is bucket-ordered (`point_ids` first, then `event_ids`)
    and probes THREE spellings of a ref (see `_ref_forms`). A ref's identity is the
    node that search finds and — when it finds none — the fold the mint keys on. Two
    spellings of ONE node therefore have ONE identity, which is exactly what the
    writer compares: its self-edge gate is `src == dst` on RESOLVED ids
    (`extractor_v2.py`, `if not src or not dst or src == dst:`) and the pairs in
    `emitted_edges` are resolved too (#15960 round-17 review).

    `canonical_pair` adds the ONE transform the writer applies between resolving and
    recording a pair: a `NAND` whose endpoints carry known source turns is SWAPPED so
    the newer claim is `src`, and `emitted_edges.add` happens AFTER that swap
    (`extractor_v2.py`, `canon = _canonicalize_nand_direction(...)` → `src, dst = canon`
    → `emitted_edges.add((src, dst, mech))`). Keying the ledger on the pair as the model
    emitted it therefore missed an already-emitted NAND and invented an IMPL, or
    matched one it had not emitted (#15960 round-18 review). The predicate is the
    writer's own and is pure over any keyed mapping, so it is CALLED with the identity
    keys this helper already produces; `type(...) is int` is the writer's own gate (a
    JSON `true` is an int SUBCLASS).

    ⛔ Its TURNS come from `_resolve_source_turn`, the writer's own resolver, which
    anchors on the verbatim quote and treats the emission's `source_turn_id` as
    ADVISORY — so `edus` is the transcript the writer saw (it is the only way to
    reproduce `turn_by_point`). With `edus=None` the resolver yields no turns, which is
    exactly what the writer yields for an emission with no transcript (#15960 round-19
    review).

    ⛔ A MITIGATES' TARGET pair is NOT canonicalized: the writer only swaps a pass-1
    `NAND`/`IMPL`/`coherence` operator, and its `_target_emitted(t_src, t_dst, …)`
    reads the target exactly as resolved. Canonicalizing the target too would credit a
    materialised IMPL the writer appends.

    Every reader that asks "is this the same node" — the admission count, its
    materialised-target ledger and the endpoint leg — goes through this, so they
    cannot disagree about one emission.
    """
    points = _payload_items(embed_list, "point", "points")
    atoms = points + _payload_items(embed_list, "event", "events")
    # ⛔ `_name_of` answers `_item_content` for BOTH labels, so a bucket argument here
    # is a no-op carrying an O(n) dict-equality probe (`a in points`).
    atoms_resolve = _resolver([_name_of(a, "point") for a in atoms])
    W = _writer_population()

    def _resolves_to_atom(ref: str) -> bool:
        """Would `_resolve` find an EMITTED atom for this ref, in any of its 3 forms?"""
        return any(atoms_resolve(form) for form in _ref_forms(str(ref or "")))

    def _mint_key(ref: str) -> str:
        """The node key `_mint_endpoint` registers for a ref: its CLAMPED content."""
        return _fold(W["write_span"](str(ref or "").strip(), W["MAX_CONTENT"]))

    # ⛔ The writer's `_resolve` maps ALSO hold the #2552 MINT pre-pass' keys: it runs
    # BEFORE the operator pass and registers `_norm(_write_span(ref, _MAX_CONTENT))`
    # plus the `_norm(ref)` alias when truncation changed it. A ref naming no emitted
    # atom can therefore RESOLVE to a node ANOTHER ref minted — two refs the writer
    # folds onto one minted node are ONE side, and its `src == dst` gate drops the
    # operator. Interning each unresolved ref against its own key kept them two, so the
    # operator was counted and its endpoints credited (#15960 round-21 review).
    # The index is built in the writer's own walk order, `setdefault` mirrors its
    # first-wins registration, and a ref the mint would REFUSE (an entity name)
    # registers nothing — leaving it unresolved exactly as the writer leaves it.
    # The mint's ENTITY guard, keyed the writer's way: `_endpoint_keys(ref)` — the two
    # truncated/whitespace-collapsed spellings of the ref — against the same key set
    # built from every emitted entity name
    # (`emitted_entity_names = {k for name in … for k in _endpoint_keys(name)}`).
    # ⛔ A RAW fold of the ref is NOT that key: an over-cap ref that merely COINCIDES
    # with an entity name's truncated window is refused by the writer and was minted
    # here, which created a phantom node and credited an edge the graph never receives
    # while `_operator_count` (already widened) refused it — count 0, leg credits
    # (#15960 round-22 review).
    from tortoise.extractor_v2 import _endpoint_keys

    entity_keys = {k for e in _payload_items(embed_list, "entity", "entities")
                   for k in _endpoint_keys(_item_name(e))}

    def names_entity(ref: str) -> bool:
        """Would `_mint_endpoint`'s entity guard REFUSE to mint this ref?"""
        return bool(_endpoint_keys(str(ref or "")) & entity_keys)

    minted: dict[str, tuple[str, str]] = {}
    for ref in _operator_refs(embed_list):
        text = ref.strip()
        if not text or _resolves_to_atom(text) or names_entity(text):
            continue
        content = W["write_span"](text, W["MAX_CONTENT"])
        if not content:
            continue
        key = _fold(content)
        # ⛔ a minted node is a TOKEN, not a string carrying a content prefix: the
        # writer keys minted and emitted nodes in ONE `point_ids` map, so `"mint:"` is a
        # legal content prefix — a point whose text began with it was mis-read as a
        # mint, dropping a real operator (false BLOCK) and filing an event under the
        # point bucket (#15960 round-24 review).
        node = minted.get(key) or (_MINT_TOKEN, key)
        minted.setdefault(key, node)
        minted.setdefault(_fold(text), node)

    def resolve_ref(ref: str):
        """`_resolve`: the writer's three spellings, over the atoms THEN the mints.

        Returns an emitted atom's NAME (a `str`) or a minted node's TOKEN (a tuple).
        """
        for form in _ref_forms(str(ref or "")):
            hit = atoms_resolve(form)
            if hit:
                return hit
            node = minted.get(_fold(form))
            if node is not None:
                return node
        return None

    def ident(ref: str):
        """The node's identity: the resolved node, else the ref's own (never minted) key.

        Tokens are comparable and hashable, and a `str` (an emitted atom) can never equal
        a tuple (a minted node) — which is what makes the two identities distinct even
        when one node's content textually resembles the other's token.
        """
        hit = resolve_ref(ref)
        if hit is not None:
            return _fold(hit) if isinstance(hit, str) else hit
        return (_UNRESOLVED_TOKEN, _mint_key(ref))

    # the NAND-direction canonicalizer's input — the writer's OWN derivation, not the
    # emission's `source_turn_id`.
    #
    # ⛔ `pt_entry["source_turn_id"]` is NOT the model's field: `extractor_v2` writes
    # `turn_idx = _resolve_source_turn(p, edus, …)` there, where the verbatim QUOTE is
    # the anchor and the model's index is explicitly ADVISORY ("a wrong model index
    # must never win", with a logged contradiction warning) — and it is `None` for
    # every point when `edus` is empty. Reading `p.get("source_turn_id")` off the
    # EMISSION therefore built a different map from the writer's whenever the two
    # disagree, and the ledger then swapped a NAND the writer did not (counting an
    # IMPL the graph never receives) or missed one it did (#15960 round-19 review).
    # The resolver is the writer's own and is CALLED; a caller without the transcript
    # passes none, which yields exactly what the writer yields for that input.
    from tortoise.extractor_v2 import _resolve_source_turn

    turns: dict[str, int] = {}
    for p in points:
        turn = _resolve_source_turn(p, edus, warnings=[])
        if type(turn) is int:
            turns[_fold(_name_of(p, "point"))] = turn

    # ⛔ …and the MINTED endpoints, which the emission never carried as points.
    # The writer builds `turn_by_point` over `payload_points` AFTER the #2552 mint
    # pre-pass, and the mint stamps its own `source_turn_id` — anchored by the minted
    # node's CLAMPED content and its token-safe quote span — so a minted endpoint
    # participates in canonicalization. Leaving it out missed the swap for exactly the
    # endpoints the mint exists for: a NAND over two non-emitted refs that anchor to
    # ordered turns was not swapped, the target pair then looked "already emitted" and
    # an IMPL the payload receives was dropped (writer 3, probe 2; #15960 round-20
    # review).
    for ref in _operator_refs(embed_list):
        text = ref.strip()
        # ⛔ skip only a ref that resolves to an EMITTED ATOM: a ref the MINT creates is
        # exactly what this loop is for, and `resolve_ref` would count it as resolved.
        if not text or _resolves_to_atom(text):
            continue
        content = W["write_span"](text, W["MAX_CONTENT"])
        if not content:
            continue
        node = minted.get(_fold(content))
        if node is None or node in turns:
            continue
        quote = W["write_span"](content, W["MAX_QUOTE"],
                                hard_cut_single_token=False)
        turn = _resolve_source_turn({"content": content, "quote": quote},
                                    edus, warnings=[])
        if type(turn) is int:
            turns[node] = turn

    def canonical_pair(src: str, dst: str, op_type) -> tuple[str, str]:
        """The pair as `emitted_edges` records it: resolved, and NAND-canonicalized."""
        a, b = ident(src), ident(dst)
        if str(op_type or "").upper() != "NAND":
            return (a, b)
        from tortoise.extractor_v2 import _canonicalize_nand_direction
        return _canonicalize_nand_direction(a, b, turns) or (a, b)

    return _EMIT_IDENTITY(atoms, points, resolve_ref, ident, canonical_pair)


def _operator_admitted(op: dict, ID) -> bool:
    """Does `execute_embed` put this operator on the payload AT ALL?

    The writer's own gates, in its own order, asked through the ONE identity reader
    (`_emit_identity`) so the count and the endpoint leg beside it cannot disagree:

    * the mechanism must be one of `OPERATOR_TYPES` ("operator with unknown op_type …
      dropped");
    * both sides must be present after the OPERATOR PASS' coercion (`_op_ref`);
    * both sides must RESOLVE — to an emitted atom or to a node the #2552 mint pre-pass
      created (`ID.resolve_ref`), because the writer drops the operator when `_resolve`
      returns nothing (`if not src or not dst: continue`). This is what refuses an
      ENTITY-named side (the mint declines it) and a falsy ref the pre-pass never minted,
      and it is why `ident`'s own fallback can never fabricate a node here;
    * the two sides must be DISTINCT nodes (`src == dst` on resolved ids);
    * a `MITIGATES` additionally needs a target PAIR that is present, resolvable and
      distinct — an absent pair drops the whole operator.

    ⛔ Without this the count and the leg were two readers for one quantity: the report
    printed `1 operators` while every operator named was credited nothing (round-10
    review).
    """
    op_type = str(op.get("op_type") or "").upper()
    if op_type not in OPERATOR_TYPES:
        return False
    src = _op_ref(op, "src").strip()
    dst = _op_ref(op, "dst").strip()
    if not src or not dst:
        return False
    if ID.resolve_ref(src) is None or ID.resolve_ref(dst) is None:
        return False
    if ID.ident(src) == ID.ident(dst):
        return False
    if op_type == "MITIGATES":
        target = op.get("target") or op.get("target_edge") or {}
        if not isinstance(target, dict):
            return False
        t_src = _op_ref(target, "src").strip()
        t_dst = _op_ref(target, "dst").strip()
        if not t_src or not t_dst:
            return False
        if ID.resolve_ref(t_src) is None or ID.resolve_ref(t_dst) is None:
            return False
        if ID.ident(t_src) == ID.ident(t_dst):
            return False
    return True


def _operator_count(embed_list: dict, ID) -> int:
    """Operators the payload RECEIVES: the admitted run ops + materialised target IMPLs."""
    admitted = [op for op in _as_dicts(embed_list.get("operators") or [], mapping_ok=False)
                if _operator_admitted(op, ID)]
    # ⛔ `emitted_edges`' exact semantics, in two properties this ledger must share:
    #
    #   1. ONLY a TARGET-ELIGIBLE mechanism counts as "already emitted" — a MITIGATES
    #      is not one, so its own pair does not satisfy `_target_emitted` and the
    #      writer still appends the target IMPL. The writer also DEFERS every MITIGATES
    #      to a second pass, so by then `emitted_edges` holds every pass-1 operator
    #      regardless of list order — which is why a pre-collected set is right (round-16
    #      review);
    #   2. the pairs are RESOLVED IDS, and the set ACCUMULATES: the target IMPL
    #      materialised for one MITIGATES is added to `emitted_edges`, so a second
    #      MITIGATES over the same pair is NOT given a second IMPL, and a pair already
    #      spelled differently on both sides is the same pair. Counting each MITIGATES
    #      against a static folded set over-counted in both shapes (#15960 round-17
    #      review), and this module's whole job is not to print an operator the graph
    #      never receives.
    #   3. a NAND pair is recorded CANONICALIZED — the writer swaps a NAND whose
    #      endpoints carry ordered source turns BEFORE `emitted_edges.add`, so the
    #      pair the ledger holds must be the swapped one (#15960 round-18 review).
    #      A MITIGATES' target pair is NOT swapped (see `_emit_identity`).
    eligible = ("IMPL", "NAND", "COHERENCE")
    declared: set[tuple[str, str]] = {
        ID.canonical_pair(_op_ref(op, "src"), _op_ref(op, "dst"),
                          op.get("op_type"))
        for op in admitted
        if str(op.get("op_type") or "").upper() in eligible}
    extra = 0
    for op in admitted:
        if str(op.get("op_type") or "").upper() != "MITIGATES":
            continue
        target = op.get("target") or op.get("target_edge") or {}
        if not isinstance(target, dict):
            continue
        # ⛔ the OPERATOR PASS' coercion here, not the pre-pass': a falsy-but-present ref
        # lands in `emitted_edges` under its COERCED spelling (`str(o.get("src", ""))`),
        # and the target pair is read the same way (`str(target.get("src", ""))`) — so
        # `or ""` registered a pair the writer never records and missed the one it does
        # (#15960 round-23 review).
        pair = (ID.ident(_op_ref(target, "src")),
                ID.ident(_op_ref(target, "dst")))
        if pair in declared:
            continue
        extra += 1
        declared.add(pair)
    return len(admitted) + extra


def _operator_endpoints(embed_list: dict, ID) -> dict[str, set[str]]:
    """The emitted point/event names an operator wires — only the operators it keeps.

    The operator path has no pure writer-side predicate to call, so this is a
    deliberately SIMPLE reading that models the writer's drop arms it CAN decide
    statically, and states the residuals in BOTH directions:

    * an operator whose `op_type` is missing or outside `OPERATOR_TYPES` is skipped
      — the writer drops it before resolving anything;
    * only `src`/`dst` are read, plus a `MITIGATES` operator's `target`/
      `target_edge` pair (which the writer wires as its own edge). ⛔ NOT
      `premises`/`conclusion`/`targets`: those names appear nowhere in the operator
      path, so reading them can only invent connectivity;
    * ⛔ an operator with a side that resolves to NOTHING is skipped WHOLE, at any
      bucket: the writer's `if not src or not dst: continue` emits nothing, so nothing
      it names is wired and its resolvable side must not be credited. That covers the
      ENTITY-named side (the mint index refuses to mint it, which is what makes it
      resolve to nothing) and the falsy ref the pre-pass never minted while the
      operator pass coerced it (#15960 rounds 23-24);
    * an endpoint that names an emitted claim is wired even when it also folds to an
      entity: the writer resolves FIRST (`_resolve`, which consults `point_ids`/
      `event_ids`) and its entity guard lives in the mint, reached only when the ref
      did NOT resolve;
    * a resolved self-edge is skipped, as the writer skips it;
    * a `MITIGATES` whose target pair is ABSENT is skipped ENTIRELY — with nothing
      to mint, the writer drops the whole operator, its own edge included
      (`_mitigation_target_warning` returns the drop for `not (t_src and t_dst)`,
      then `continue`s before the payload append). A pair that is PRESENT and
      resolves is wired; a pair that is PRESENT but does not resolve is MINTED (see
      the under-count arm below); and two sides that name ONE node — a resolved
      self-pair, or ONE repeated spelling, which mints one node — are dropped;
    * ⛔ STORED ENTITY NAMES ARE INVISIBLE HERE: the writer's mint refusal also fires
      for an entity that already exists in the GRAPH but was not re-emitted this
      session (`graph_entity_names`, #4716), and it drops the WHOLE operator — this
      probe sees only `embed_list["entities"]`, so such an operator is kept and its
      resolved side credited. A single emission cannot decide it, so it is stated,
      not modelled.
    * ⛔ UNDER-COUNT: the writer MINTS an endpoint it cannot resolve (#2552
      mint-before-wire, including a `MITIGATES` `target_edge`'s src/dst), so an
      operator naming one emitted claim and one never-emitted claim IS kept by the
      product — this credits only the emitted side rather than modelling the mint
      (a minted name is not an emitted item, so it could not be credited as a row
      anyway);
    * ⛔ OVER-COUNT in the opposite LOOKUP state, which the mint bullet above does
      not cover: the mint is gated on the identity lookup RESOLVING — `_mint_endpoint`
      HOLDS on an `unresolved`/`partial` lookup ("operator endpoint HELD not minted
      (#10997 S3 HOLD): … held with its edge") and the operator then DROPS (measured
      on the writer: 0 payload operators). A store-less measurement cannot establish
      that state, so in it this credits a claim the graph does not wire. The same
      holds for the mint's `#10360` value-fidelity refusal. Its entity guard also
      reads the graph's entity rows (#4716), which one emission does not carry;
    * ⛔ OVER-COUNT: a `MITIGATES` whose target pair carries a mechanism a target
      cannot declare is ALSO dropped (`_mitigation_target_warning`'s second arm),
      and deciding that needs the whole `emitted_edges` set — so such an operator's
      endpoints are credited here;
    * ⛔ NOT MODELLED AT ALL: a `target`/`target_edge` that is not a mapping makes
      the writer RAISE (its `target.get` is unguarded) and the S5 wrapper then
      discards the WHOLE emission rather than one operator. Skipping that operator
      is a safe local default, not a model of that path — an emission in that shape
      is a `s5_failed` capture, and this instrument still scores the rest of it.
    """
    # ⛔ the ONE population (see `_payload_items`): a carrier the write path DROPS owns
    # no id, so it can neither resolve nor claim the bucket — building these from the
    # raw section let a `#10360`-refused point own a spelling the writer resolves to a
    # surviving EVENT, so the operator was credited to the wrong bucket and the row
    # read as unconnected (round-11 review).
    # ⛔ the RESOLVER is shared with the admission count and its materialised-target
    # ledger (`_emit_identity`), so this leg, that count and the writer's `src == dst`
    # / `emitted_edges` pairs are ONE decision about which node a ref addresses
    # (#15960 round-17 review).
    points, resolve_ref = ID.points, ID.resolve_ref
    # ⛔ BUCKET IDENTITY IS PART OF THE ANSWER. The writer's `_resolve` is
    # bucket-ORDERED (`point_ids` first, then `event_ids`) and the ids are distinct
    # nodes (`_content_id("pt", …)` vs `_content_id("ev", …)`), so one operator naming
    # a text that exists as BOTH a Point and an Event wires the POINT only. One merged
    # set of folded names credits whichever of the two the row happened to be credited
    # as — and dual emission is the NORMAL case here (a typed Object plus a
    # `statement` paraphrase). So each endpoint is recorded into the bucket it
    # actually resolves to.
    point_names = {_fold(_name_of(a, "point")) for a in points}
    out: dict[str, set[str]] = {"point": set(), "event": set()}

    def _node_key(node):
        """Comparable identity of a resolved node: a folded atom name, or the token."""
        return _fold(node) if isinstance(node, str) else node

    def _bucket_of(resolved: str) -> str:
        """Which bucket the writer resolved this ref into (point wins, then event)."""
        return "point" if _fold(resolved) in point_names else "event"
    for op in _as_dicts(embed_list.get("operators") or [], mapping_ok=False):
        op_type = str(op.get("op_type") or "").upper()
        if op_type not in OPERATOR_TYPES:
            continue
        src = _op_ref(op, "src").strip()
        dst = _op_ref(op, "dst").strip()
        if not src or not dst:
            continue
        left, right = resolve_ref(src), resolve_ref(dst)
        # ⛔ THE WRITER'S GATE, applied to the leg too: a side that resolves to nothing
        # makes the operator drop WHOLE (`if not src or not dst: continue`), so nothing
        # it names is wired. Crediting the resolvable side of a half-resolved operator
        # was a false PASS — the `#5060` falsy ref is the reachable shape, because the
        # pre-pass never mints it (`str(_op.get(_side, "") or "")`) while the operator
        # pass COERCES it (#15960 round-23 review). ⛔ A MINTED side is not None (the
        # mint index resolves it), so this drops only the shapes the writer drops.
        if left is None or right is None:
            continue
        # the writer's operator identity is `_norm` (`point_ids`/`event_ids` are keyed
        # on it), so two RESOLVED spellings that fold together are ONE node too and the
        # operator is dropped — comparing the resolved spellings exactly missed that
        # and credited an edge the graph does not carry
        if left is not None and right is not None \
                and _node_key(left) == _node_key(right):
            continue
        if op_type == "MITIGATES":
            target = op.get("target") or op.get("target_edge") or {}
            if not isinstance(target, dict):
                continue
            raw_src = _op_ref(target, "src").strip()
            raw_dst = _op_ref(target, "dst").strip()
            # an ABSENT pair leaves nothing to mint, so the writer drops the whole
            # operator; a present-but-unresolvable pair is MINTED (#2552 pre-pass),
            # so the operator and its own edge survive
            if not raw_src or not raw_dst:
                continue
            t_src = resolve_ref(raw_src)
            t_dst = resolve_ref(raw_dst)
            # ⛔ and the same whole-operator drop: `_mitigation_target_warning` refuses
            # a pair with an unresolved side ("target edge not emitted … dropped"), so
            # the MITIGATES — and the endpoints it would have wired — are not there.
            if t_src is None or t_dst is None:
                continue
            # ⛔ FOLD equality: the writer's identity here is `_norm`, and the pair is
            # compared by id. Two emitted spellings that fold together are ONE node, so
            # the pair is never in `emitted_edges` and `_mitigation_target_warning`
            # drops the WHOLE operator — its own edge included (#15960 review).
            if t_src is not None and t_dst is not None \
                    and _node_key(t_src) == _node_key(t_dst):
                continue
            for n in (t_src, t_dst):
                if isinstance(n, str) and n:
                    out[_bucket_of(n)].add(_fold(n))
        for n in (left, right):
            if isinstance(n, str) and n:
                out[_bucket_of(n)].add(_fold(n))
    return out


def _named_in_row(item: dict, row_text: str) -> bool:
    """Is this item's NAME fully present in the row, and specific enough to mean it?

    The rule the entity bucket's `name`-only text can answer (see the module
    docstring): every content word of the name must appear in the row, and the
    name must carry at least ``NAME_MATCH_MIN_WORDS`` of them. Containment is
    ALL-or-nothing on purpose — a ratio here would reintroduce the same
    "short thing cannot cover a long thing" defect on the other side.
    """
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        return False
    name_words = S.content_words(name)
    if len(name_words) < NAME_MATCH_MIN_WORDS:
        return False
    return set(name_words) <= set(S.content_words(row_text))


def _item_name(item: dict) -> str:
    """The writer's coercion of an item's NAME — `str(e.get("name", "")).strip()`.

    ⛔ NO `or ""`: a falsy-but-PRESENT name (`0`, `False`) is WRITABLE as its coerced
    text (#5060), and one module must not hold three forms of one attribute — the
    population (`_payload_items`) keeps `"0"` while `_name_of`/`_entity_slot_key`
    returned `""`, which reported a session refusal and `linked=False` for an emission
    the graph writes (round-13 review).
    """
    return str(item.get("name", "")).strip()


def _item_content(item: dict) -> str:
    """The writer's coercion of an item's CONTENT — the same `str(...)` with no `or ""`."""
    return str(item.get("content", "")).strip()


def _name_of(item: dict, bucket: str = "point") -> str:
    """The spelling another section uses to NAME this item — BUCKET-AWARE.

    ⛔ `name` for an ENTITY, `content` for a POINT/EVENT, because that is the writer's
    identity: `point_ids`/`event_ids` are keyed on `_norm(content)` and a payload
    point/event carries NO `name` key at all. Returning `name` first for every bucket
    let an un-landed `name` on a point claim an operator endpoint (or hide the real
    one) — measured in both directions (round-14 review).
    """
    return _item_name(item) if bucket == "entity" else _item_content(item)


def _exact_names(item: dict, bucket: str = "point") -> set[str]:
    """The item's OWN spellings, exactly as emitted.

    `name` for an entity, `content` for a point/event (which is what an
    operator's endpoints resolve against), and `id` when the list is id-keyed.
    Kept EXACT, not folded: a kept relation names its endpoints exactly as the
    writer resolved them, and two Objects differing only in case are distinct
    nodes (`execute_embed` dedupes on `(name, kind)`) — folding here would credit
    an Object the edge does not touch.
    """
    out: set[str] = set()
    v = item.get("id")
    if isinstance(v, str) and v.strip():
        out.add(v.strip())
    value = _name_of(item, bucket)
    if value:
        out.add(value)
    return out


def _is_linked(p: dict, bucket: str = "",
               relations: set[str] | None = None,
               operators: dict[str, set[str]] | None = None,
               referenced: tuple[set[str], set[tuple[str, str]]] | None = None,
               entity_names: set[str] | None = None,
               entity_keys: _SlotEntityIndex | None = None,
               master: dict | None = None,
               subject_names: set[str] | None = None,
               slot_targets: dict[tuple[str, str], str | None] | None = None) -> bool:
    """Is this item connected to the rest of the emitted operating model?

    Five ways, any of which is connectivity — and each is the reference the WRITE
    PATH actually creates, in the writer's own key space:

    * ``about_entities`` — a claim about an emitted entity by NAME, compared RAW as
      Layer 1 compares it (the extractor strips the entity name, not the reference).
      ⛔ A reference of this item's that does NOT resolve refuses the WHOLE session,
      so the item cannot be connected at all — it is not merely "one route short";
      ⛔ and a reference naming a §5 SUBJECT-kind entity is NOT an edge either: the
      writer skips the topic channel there (`sdk.py`: `if _n in
      subject_entity_names: continue`) because the BINDER owns that edge, and the
      binder reads the point's `slots`, not its `about_entities` (#1370/#4934);
    * ``subject``/``object`` slots on a POINT that `bind_point_subjects` actually
      BINDS — resolved by name and normalized kind AND past its subject-kind and
      confidence gates. ⛔ NOT an Event's slots (nothing binds them) and NOT the
      ``event`` role (event-as-CONTENT, nothing resolves it — #11021/#1417). A
      refused slot costs connectivity only, so it does not block the other routes;
    * ``referenced`` — the item IS one of those: an Object named by a claim is
      connected to it, though an entity carries neither field itself;
    * participation in ``relations`` — an entity that is an endpoint of a relation
      the write path KEEPS (see `_kept_relations`);
    * participation in ``operators`` — a point/event named by an IMPL/NAND/
      coherence edge. ⛔ This one errs in BOTH directions and is APPROXIMATE — see
      `_operator_endpoints` for the mint (#2552, under-count) and mechanism
      (over-count) arms.

    The sets are passed in pre-collected by :func:`score` so each section is
    walked once for the whole arm rather than once per row. The comparison is
    EXACT where the writer's is exact (Layer 1's entity references, relation
    endpoints) and FOLDED where the writer's is `_norm` (operator endpoints) — see
    each set's own note below.
    """
    about, _ignored = _about_entity_names(p) if bucket in ("point", "event") else (set(), [])
    names = entity_names or set()
    if about - names:
        # ⛔ The item names something the emission never produced. Layer 1 refuses the
        # session and nothing is POSTed, so neither this reference nor any other route
        # is an edge the graph holds — returning True here would be the false PASS
        # this module exists to remove. (A non-string entry is a different thing: the
        # extractor filters it, so it refuses nothing and credits nothing.)
        return False
    # ⛔ The `about_entities` TOPIC CHANNEL is POINTS-ONLY: it is written inside
    # `for pt in payload.get("points", …)` (`sdk.py`, `if dedup == DEDUP_NEW:` →
    # `for name in (pt.get("about_entities") or [])`), and the EVENTS loop says so
    # outright — "it is NOT materialized as an `about*` edge on this path (a
    # separate, pre-existing gap — #8653)". So an Event's `about_entities` buys no
    # edge at all, and applying the route to every bucket inflated the headline for
    # the WHOLE event bucket (round-7 review).
    # ⛔ A §5 SUBJECT-kind name buys NO edge on this route either: `sdk.py` skips the
    # topic channel for it (`if _n in subject_entity_names: continue`, #1370/#4934)
    # because the binder owns that edge — and the binder reads the point's `slots`,
    # which the slot arm below already covers. Crediting it here inflates the
    # headline on the COMMONEST Object kinds (team/organization/role/person), which
    # is the over-count this module exists to remove.
    if bucket == "point" and about & (names - (subject_names or set())):
        return True
    slot_keys, _unbound = _bound_slot_keys(p, bucket, entity_keys, master, slot_targets)
    if slot_keys:
        return True
    exact = _exact_names(p, bucket)
    if not exact:
        return False
    # ⛔ Each connectivity set is scoped to the buckets whose nodes it can actually
    # reach, and it is matched against the credited item's OWN bucket:
    #   * a kept relation wires ENTITY↔ENTITY, so it connects an entity and nothing
    #     else — a Point whose content happens to equal an entity endpoint is a
    #     different node;
    #   * `referenced` is a claim naming an Object, so it connects the ENTITY it
    #     names;
    #   * an operator wires points/events, bucket-keyed (its own id space), so a
    #     Point is credited only by a POINT endpoint and an Event only by an EVENT one.
    # Without this, a name that exists in two buckets credited whichever node the row
    # was credited as, inflating `matched_and_linked` — the epic's end-goal number.
    if bucket == "entity":
        # Relations and ABOUT use exact names. Bound slots address stored identities.
        ref_names, ref_keys = referenced or (set(), set())
        return bool(exact & (relations or set())
                    or exact & ref_names
                    or _entity_slot_key(p) in ref_keys)
    if bucket in ("point", "event"):
        # FOLDED: `_operator_endpoints` keys on the writer's `_norm`, because
        # `point_ids`/`event_ids` are `_norm`-keyed dicts — two spellings that fold
        # together ARE one node there, and the edge is wired.
        return bool({_fold(n) for n in exact} & ((operators or {}).get(bucket) or set()))
    return False


def _emitted_kind(item: dict, fields: tuple[str, ...], label: str = "",
                  master: dict | None = None) -> str:
    """The kind the WRITE PATH lands for this item — its own default and repair.

    ⛔ `execute_embed` never writes the declared spelling verbatim: a POINT lands as
    `pkind or "statement"`, with `unclassified` and any kind outside the vocabulary
    repaired to `_POINT_FALLBACK` ("statement"); an EVENT lands as
    `ekind or "core:occurrence"` with the same two repairs to `_EVENT_FALLBACK`. Reading
    the RAW field reported an EMPTY or `unclassified` kind for a graph that carries
    `statement` — a false MISS by construction on the 25 ladder rows declaring
    `core:statement`, which is the exact class #15960 exists to remove (round-10 review).

    The vocabulary half needs ``master``; without it the default + `unclassified`
    repair still applies and the OOV repair is NOT modelled — declared at the module
    level, exactly as the entity arm is.
    """
    raw = ""
    for field in fields:
        v = item.get(field)
        if isinstance(v, str) and v.strip():
            raw = v.strip()
            break
    if label == "entity":
        # ⛔ ONE reader for one quantity: `_entity_payload_kind` already applies the
        # writer's default (`or "core:other"`) AND its `unclassified` repair, which is
        # what the population/slot key uses — so reading the field again here reported
        # `emitted_kind=""` / `"unclassified"` for an entity the graph lands as a typed
        # Object (round-12 review).
        return _entity_payload_kind(item)
    if label not in ("point", "event"):
        return raw
    from tortoise.extractor_v2 import (
        _EVENT_FALLBACK,
        _POINT_FALLBACK,
        _event_kind_forms,
    )
    from tortoise.extractor_v2 import (
        UNCLASSIFIED as _UNCLASSIFIED,
    )

    if label == "point":
        kind = raw or _POINT_FALLBACK["kind"]
        if kind.lower() == _UNCLASSIFIED:
            return _POINT_FALLBACK["kind"]
        if master is not None and kind.lower() not in {k.lower()
                                                       for k in (master.get("points") or {})}:
            return _POINT_FALLBACK["kind"]
        return kind
    kind = raw or _EVENT_FALLBACK["kind"]
    if kind.lower() == _UNCLASSIFIED:
        return _EVENT_FALLBACK["kind"]
    if master is not None and kind.lower() not in _event_kind_forms(master):
        return _EVENT_FALLBACK["kind"]
    return kind


def _candidates(embed_list: dict) -> list[tuple[str, dict, str, tuple[str, ...], bool]]:
    """Every emitted operating-model item the graph would RECEIVE, with bucket and rule.

    ⛔ The same population the writer iterates (`_payload_items`), not the raw section:
    a row credited to an item `execute_embed` drops reports a `kind_match` for an
    emission that does not exist, which is the false pass this instrument exists to
    remove (round-7 review).
    """
    out: list[tuple[str, dict, str, tuple[str, ...], bool]] = []
    for label, key, text_fields, kind_fields, by_name in BUCKETS:
        for item in _payload_items(embed_list, label, key):
            text = " ".join(
                str(item[f]) for f in text_fields
                if isinstance(item.get(f), str) and item[f].strip()
            )
            if text.strip() or by_name:
                out.append((label, item, text, kind_fields, by_name))
    return out


def _resolve_gold(row: dict, menu: dict[str, str],
                  index: dict[str, list[str]]) -> tuple[str, str | None, str]:
    """``(cleaned spelling, resolved declared key, how)`` for a ladder row's kind.

    The ladder cell is written backticked (`` `agent-ops:rule` ``), so it is
    CLEANED before anything else — comparing an emission to the raw cell is what
    made ``kind_match`` structurally zero. An em dash (or an empty cell) is
    ``unrated``: neither a match nor a miss.
    """
    spelling = oracle.clean(row.get("kind") or "")
    if not spelling or spelling in oracle.UNRATED_KINDS:
        return spelling, None, "unrated"
    key, how = oracle.resolve_kind(spelling, menu, index)
    return spelling, key, how


def _population(gold_key: str | None, gold_how: str) -> str:
    """Which denominator a row belongs to — only ``choosable`` can be a miss."""
    if gold_how == "unrated":
        return "unrated"
    if gold_key is not None:
        return "choosable"
    return "ambiguous" if gold_how == "ambiguous" else "oov"


def _default_menu() -> dict[str, str]:
    import tortoise.extractor_v2 as v2

    return oracle.kind_menu(v2.build_master_list())


def _credited(hits: list, gold_key: str | None, menu: dict[str, str],
              index: dict[str, list[str]], master: dict | None = None):
    """The ONE item a row is credited to: the item carrying the gold kind first,
    then the best text overlap.

    That order is the #15960 review's finding. A row can be emitted both as a
    correctly-typed Event and as a `statement` point paraphrasing the same
    sentence better; crediting the point reported a kind match of FALSE for a
    kind that WAS emitted — a false zero of exactly the class this repair is for.
    """
    def key(hit):
        _ratio, _how, label, item, fields = hit
        k = oracle.resolve_kind(_emitted_kind(item, fields, label, master), menu, index)[0]
        return (1 if gold_key is not None and k == gold_key else 0, _ratio)

    return max(hits, key=key)


def score(rows: list[dict], embed_list: dict, threshold: float, *,
          master: dict | None = None,
          menu: dict[str, str] | None = None,
          edus: list[dict] | None = None) -> dict:
    """Score the gold rows against ONE arm's emit list.

    ``edus`` is the SOURCE TRANSCRIPT the writer saw. It is needed only for NAND
    direction canonicalization, whose turns the writer derives from the transcript
    (the quote is the anchor; the emission's `source_turn_id` is advisory) — pass the
    arm's own so the operator ledger reproduces `emitted_edges` exactly, or leave it
    out and get the writer's own answer for an emission with no transcript.

    ``menu`` is the declared claim-kind vocabulary (`kind_oracle.kind_menu`); it
    defaults to the live master list so the tool needs nothing passed in.

    A row is credited to ONE item, chosen from everything that matched it:
    first the item that CARRIES the gold kind, then the best text overlap. That
    order matters and is the #15960 review's finding — a row can be emitted both
    as a correctly-typed Event and as a `statement` point paraphrasing the same
    sentence better, and crediting the point scored a kind match of FALSE for a
    kind that WAS emitted. Every metric on the row (`bucket`, `emitted_kind`,
    `linked`) describes the credited item.
    """
    if menu is None:
        menu = _default_menu()
    index = oracle.kind_index(menu)
    embed_list = _canonical_entity_kinds(embed_list, master)
    # ⛔ the ONE population: nameless entities are dropped and duplicates collapse on
    # `(name, kind)`, so `entity_names` here is the set the writer's Layer 1 sees.
    entity_items = _payload_items(embed_list, "entity", "entities")
    entity_names = [_name_of(e, "entity") for e in entity_items]
    # The writer's two entity keys: Layer 1 resolves an `about_entities` entry by
    # NAME equality, and a slot reference by `(name, bare kind)`. Kept exact (only
    # stripped) — a case- or whitespace-folding comparison here would credit a
    # reference the write path refuses.
    emitted_names = {n.strip() for n in entity_names if n.strip()}
    # Actor recovery also needs the namespace that Layer 1 strips.
    from tortoise.entity_resolver import normalize_entity_name
    from tortoise.extractor_v2 import _slot_entity_index

    slot_entities = _payload_entities(
        _as_dicts(embed_list.get("entities") or [], mapping_ok=False), for_slots=True)
    embed_list = _reconcile_slot_names(embed_list, slot_entities)
    candidates = _candidates(embed_list)
    emitted_slot_keys = _slot_entity_index(
        (_item_name(e), _entity_payload_kind(e)) for e in slot_entities)
    # ⛔ The entities whose kind is a §5 SUBJECT kind. The writer routes their edge
    # through the BINDER (`is_subject_kind` → `subject_entity_names`, `sdk.py`), which
    # reads the point's `slots` — so an `about_entities` entry naming one creates NO
    # edge and must not credit connectivity (round-5 review). The predicate is fed the
    # PAYLOAD spelling, because `is_subject_kind` is a RAW comparison: the bare/lowered
    # form answered True for `Core:Team`, where both write doors answer False.
    from tortoise.kind_fallbacks import bare_kind, is_specific_kind
    from tortoise.kind_guards import resolve as _guard_resolve
    from tortoise.subject_binding import _normalize_kind
    from tortoise.subject_binding import is_subject_kind as _is_subject_kind

    # ⛔ The label a name ends up with is what LANDED, not what the payload declared:
    # `kind_guards.resolve` REDIRECTS (a repo-slug name declared `core:naturalPerson`
    # lands as an Object / `core:Project`), and `sdk.commit_session` re-derives
    # `subject_entity_names` from the landed layers — discarding a name whose only
    # write was redirected away from the subject label. Deciding from the payload kind
    # therefore claimed the binder owned an edge the topic channel DOES create, and
    # printed that false reason to the reader (round-8 review). `resolve` is pure on
    # the CORE path (no graph read); a pack guard whose premise needs the graph's
    # install set is a declared residual, taken here as ABSTAIN (which `resolve` yields
    # for an empty installed set: no redirect, the declared layer stands).
    @functools.cache
    def _landed_slot_target(name: str, payload_kind: str) -> tuple[str, str]:
        declared_layer = "subject" if _is_subject_kind(payload_kind) else "object"
        try:
            guard = _guard_resolve(name, declared_layer, payload_kind, installed=frozenset())
        except Exception:
            return declared_layer, _normalize_kind(payload_kind)
        kind = guard.kind if guard.changed and guard.kind else payload_kind
        return guard.layer, _normalize_kind(kind)

    # Capture checks siblings on the declared label before a guard can move
    # a Subject onto the same Object as an independent declaration.
    declarations = []
    sibling_kinds: dict[tuple[str, str], set[str]] = {}
    for entity in slot_entities:
        name, kind = _item_name(entity), _entity_payload_kind(entity)
        label = "subject" if _is_subject_kind(kind) else "object"
        declared = (normalize_entity_name(name) or name, label)
        declarations.append((name, kind, declared))
        if is_specific_kind(kind):
            sibling_kinds.setdefault(declared, set()).add(bare_kind(kind))

    # Surviving writes share the landed node in capture order. A fallback
    # carries no classification and cannot overwrite a stored kind.
    slot_targets: dict[tuple[str, str], str | None] = {}
    for name, payload_kind, declared in declarations:
        if len(sibling_kinds.get(declared, ())) > 1:
            slot_targets.setdefault(declared, None)
            continue
        role, kind = _landed_slot_target(name, payload_kind)
        target = (declared[0], role)
        if target not in slot_targets or is_specific_kind(kind):
            slot_targets[target] = kind
    subject_names = {
        _item_name(e) for e in entity_items
        if _landed_slot_target(_item_name(e), _entity_payload_kind(e))[0] == "subject"}
    referenced = _entity_ref_keys(embed_list, emitted_slot_keys, master, subject_names,
                                  slot_targets)
    dangling_refs = _unresolved_about_refs(embed_list, emitted_names)
    unbound_refs = _unbound_slot_refs(embed_list, emitted_slot_keys, master,
                                      subject_names, slot_targets, emitted_names)
    kept_relations = _kept_relations(embed_list, entity_names)
    # EXACT spellings — the writer resolved these against emitted entity names, and
    # folding them would credit a case-distinct Object the edge does not touch.
    relations = {str(rel.get(side) or "").strip()
                 for rel in kept_relations for side in ("src", "dst")} - {""}
    # ⛔ ONE identity reader for the operator count, its materialised-target ledger
    # and the endpoint leg, so they cannot disagree about which node a spelling
    # addresses, which ref is refused, nor the canonical NAND pair
    # (#15960 round-17/18/22 reviews).
    op_identity = _emit_identity(embed_list, edus)
    operators = _operator_endpoints(embed_list, op_identity)

    results = []
    for r in rows:
        spelling, gold_key, gold_how = _resolve_gold(r, menu, index)
        population = _population(gold_key, gold_how)

        hits: list[tuple[float, str, str, dict, tuple[str, ...]]] = []
        for label, item, text, kind_fields, by_name in candidates:
            ratio = S.overlap_ratio(r["text"], set(S.content_words(text)))
            how = "text" if ratio >= threshold else ""
            if not how and by_name and _named_in_row(item, r["text"]):
                how = "name"
            if how:
                hits.append((ratio, how, label, item, kind_fields))

        matched = bool(hits)
        bucket, emitted_kind, emitted_key, matched_by = "", "", None, ""
        overlap = 0.0
        linked = False
        if matched:
            overlap, matched_by, bucket, item, kind_fields = _credited(
                hits, gold_key, menu, index, master)
            emitted_kind = _emitted_kind(item, kind_fields, bucket, master)
            emitted_key = (oracle.resolve_kind(emitted_kind, menu, index)[0]
                           if emitted_kind else None)
            linked = _is_linked(item, bucket, relations, operators, referenced,
                                emitted_names, emitted_slot_keys, master, subject_names,
                                slot_targets)

        results.append(
            {
                "id": r["id"],
                "lane": r["lane"],
                "gold_kind": spelling,
                "gold_resolved_to": gold_key,
                "gold_resolution": gold_how,
                "population": population,
                "choosable": population == "choosable",
                "matched": matched,
                "matched_by": matched_by,
                "overlap": round(overlap, 4),
                "bucket": bucket,
                "kind_match": bool(matched and gold_key is not None and emitted_key == gold_key),
                "linked": bool(matched and linked),
                "emitted_kind": emitted_kind,
                "emitted_resolved_to": emitted_key,
            }
        )

    gated = [x for x in results if x["lane"] in S.GATED_LANES]

    def agg(sel: list[dict]) -> dict:
        choosable = [x for x in sel if x["choosable"]]
        buckets = collections.Counter(x["bucket"] for x in sel if x["matched"])
        return {
            "total": len(sel),
            "choosable": len(choosable),
            "unrated": sum(1 for x in sel if x["population"] == "unrated"),
            "oov": sum(1 for x in sel if x["population"] == "oov"),
            "ambiguous": sum(1 for x in sel if x["population"] == "ambiguous"),
            # the gold reached its declared kind through a spelling the vocabulary
            # does not own. It is a MATCH — and it is disclosed, because it is the
            # one population that RAISES the score by mapping the ladder onto a kind.
            "alias": sum(1 for x in sel if x["gold_resolution"] == "alias"),
            "matched": sum(1 for x in sel if x["matched"]),
            "matched_by_name": sum(1 for x in sel if x["matched_by"] == "name"),
            "matched_by_bucket": {label: buckets.get(label, 0) for label, *_ in BUCKETS},
            "kind_match": sum(1 for x in sel if x["kind_match"]),
            "kind_match_choosable": sum(1 for x in choosable if x["kind_match"]),
            "linked": sum(1 for x in sel if x["linked"]),
            "matched_and_linked": sum(1 for x in sel if x["matched"] and x["linked"]),
        }

    alias_gold = collections.Counter(
        f'{x["gold_kind"]} -> {x["gold_resolved_to"]}'
        for x in results if x["gold_resolution"] == "alias")

    oov_gold = collections.Counter(x["gold_kind"] for x in results if x["population"] == "oov")
    ambiguous_gold = collections.Counter(
        x["gold_kind"] for x in results if x["population"] == "ambiguous")
    return {
        "threshold": threshold,
        # ⛔ the ONE population, for the counts as well as the rows: a report that
        # says "2 points" while the graph receives 1 is two readers for one quantity,
        # which is the defect this module's docstring names (round-8 review).
        "emitted_points": len(_payload_items(embed_list, "point", "points")),
        "emitted_entities": len(_payload_items(embed_list, "entity", "entities")),
        "emitted_events": len(_payload_items(embed_list, "event", "events")),
        "emitted_relations": _relation_count(embed_list),
        # the writer's own answer, not the emission's claim: a relation it drops is
        # not an edge, so it cannot be what connects a row.
        "kept_relations": len(kept_relations),
        # ⛔ SESSION-level, not per row: Layer 1 refuses an unresolved
        # `about_entities`/slot reference and the capture then POSTs NOTHING, so a
        # reader must not read this emission's scores as what the graph holds.
        "dangling_entity_refs": dangling_refs,
        # ⛔ The OTHER failure mode, split out so neither is read as the other: these
        # buy no edge and refuse NOTHING — `_resolve_slot_refs` drops a stray slot
        # before Layer 1 runs ("a stray slot must never sink the whole commit"), and
        # the extractor filters a non-string `about_entities` entry. The session
        # still commits; the graph just does not get this edge.
        "unbound_refs": unbound_refs,
        # ⛔ the SAME predicate the operator leg applies: `execute_embed` drops an
        # operator whose `op_type` is not one of `OPERATOR_TYPES` BEFORE resolving an
        # endpoint ("operator with unknown op_type … dropped"), so counting the raw
        # section printed a mechanism the graph never receives — two readers for one
        # quantity on the very line whose other three counts mean "what is written"
        # (round-9 review).
        # ⛔ + the materialised TARGET IMPL: the writer appends it to the payload for
        # every MITIGATES whose target pair is not already an emitted operator, and the
        # output contract declares a MITIGATES as ONE entry carrying `target_edge` — so
        # on contract-compliant data this offset is SYSTEMATIC, not an edge case
        # (round-16 review).
        "emitted_operators": _operator_count(embed_list, op_identity),
        "oov_gold_kinds": dict(sorted(oov_gold.items())),
        "ambiguous_gold_kinds": dict(sorted(ambiguous_gold.items())),
        "alias_gold_kinds": dict(sorted(alias_gold.items())),
        "gated": agg(gated),
        "all": agg(results),
        "items": results,
    }


def render(arm: str, res: dict, label: str) -> str:
    g, a = res["gated"], res["all"]
    lines = [
        f"# Operating-model probe — {label} — **{arm}**",
        "",
        f"- emitted: **{res['emitted_points']}** points, **{res['emitted_entities']}** entities, "
        f"**{res['emitted_events']}** events, **{res['emitted_relations']}** relations "
        f"(**{res['kept_relations']}** the write path would keep), "
        f"**{res['emitted_operators']}** operators",
        f"- match threshold: {res['threshold']} content-word overlap",
        *([f"- ⚠️ **{len(res['dangling_entity_refs'])}** `about_entities` reference(s) "
           f"name no emitted entity ({', '.join(repr(x) for x in res['dangling_entity_refs'][:5])}"
           f"{'…' if len(res['dangling_entity_refs']) > 5 else ''}) — Layer 1 refuses the "
           f"WHOLE session (`commit_schema`) and `sdk.commit_session` returns before "
           f"the POST, so the graph receives NOTHING and every score below describes "
           f"an emission that was never written. Read this as a SESSION failure, not "
           f"a row miss — and read the per-row `linked` column as describing the "
           f"EMISSION, not the graph: only a row that itself carries one of these "
           f"references is zeroed item-side, so a `linked=True` below is this "
           f"session's unwritten edge and is 0 for every row."]
          if res.get("dangling_entity_refs") else []),
        *([f"- **{len(res['unbound_refs'])}** reference(s) buy no edge but refuse "
           f"nothing ({', '.join(repr(x) for x in res['unbound_refs'][:5])}"
           f"{'…' if len(res['unbound_refs']) > 5 else ''}) — a slot naming no emitted "
           f"entity is DROPPED by `_resolve_slot_refs`; a slot past that gate but "
           f"refused by `bind_point_subjects` (its kind or confidence band — the "
           f"refusal is JOURNALED, not silent) creates no edge; an EVENT's slot binds "
           f"nothing; and a non-string `about_entities` entry is filtered by the "
           f"extractor before the payload. The session commits — the graph just does "
           f"not get this edge."]
          if res.get("unbound_refs") else []),
        f"- kind populations (all rows): **{a['choosable']}** choosable · "
        f"{a['unrated']} unrated · {a['oov']} out-of-vocabulary · {a['ambiguous']} ambiguous "
        f"— {a['alias']} of the choosable rows reach their kind by a spelling the "
        f"vocabulary does not own (resolved, and disclosed here because it RAISES the "
        f"score); only a *choosable* row can be a model miss",
        "",
        "| population | rows | choosable | matched | kind match | kind match (choosable) "
        "| linked | matched **and** linked |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, sel in (("A/B (gated)", g), ("all", a)):
        lines.append(
            f"| {name} | {sel['total']} | {sel['choosable']} | {sel['matched']} | "
            f"{sel['kind_match']} | **{sel['kind_match_choosable']}** | {sel['linked']} | "
            f"**{sel['matched_and_linked']}** |"
        )
    lines += [
        "",
        "matched rows by bucket (point / entity / event): gated "
        + " / ".join(str(g["matched_by_bucket"][k]) for k, *_ in BUCKETS)
        + " · all "
        + " / ".join(str(a["matched_by_bucket"][k]) for k, *_ in BUCKETS)
        + f" — of which credited by NAME containment: gated {g['matched_by_name']} · "
        f"all {a['matched_by_name']}",
    ]
    if res["oov_gold_kinds"]:
        lines.append(
            "- out-of-vocabulary gold kinds (undeclared ladder labels — a vocabulary "
            f"question, NOT a model miss): `{res['oov_gold_kinds']}`"
        )
    if res["alias_gold_kinds"]:
        lines.append(
            "- gold kinds reached through an UNDECLARED spelling (resolved, so scored; "
            f"named so the mapping is visible): `{res['alias_gold_kinds']}`"
        )
    if res["ambiguous_gold_kinds"]:
        lines.append(
            "- ambiguous gold kinds (two declared kinds share the word — NOT a model "
            f"miss): `{res['ambiguous_gold_kinds']}`"
        )
    lines += [
        "",
        "**`matched and linked` is the end-goal number**: the row was recovered AND carried "
        "entities/relations/operators, i.e. it is connected operating model rather than a bare fact.",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--only-doc", required=True)
    ap.add_argument("--threshold", type=float, default=S.DEFAULT_THRESHOLD)
    ap.add_argument("--arms", default="narrative,raw")
    ap.add_argument("--piece-chars", type=int, default=6000,
                    help="length bound for the raw arm (chunk_transcript counts EDUs, not chars)")
    ap.add_argument("--out-dir", type=Path, default=_REPO / ".worktree-report" / "om-probe")
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    rows = [r for r in S.parse_ladder(args.ladder) if r["doc"] == args.only_doc]
    if not rows:
        raise SystemExit(f"no ladder rows belong to {args.only_doc}")
    master = v2.build_master_list()
    menu = oracle.kind_menu(master)
    model = S._provider_model()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    results = {}

    for arm in args.arms.split(","):
        print(f"\n=== arm: {arm} ===", file=sys.stderr)
        edus = v2._edus_from_conversation([{"role": "user", "content": args.source.read_text()}])
        if arm == "narrative":
            stories = [v2.run_s1(model, "\n".join(e["text"] for e in c), master=master)
                       for c in v2.chunk_transcript(edus)]
            story = v2.compile_stories(stories)
            embed = v2.run_s2(model, story, master, edus=edus)
            # the writer saw THIS transcript, so its quote anchors are recoverable
            score_edus = edus
        elif arm == "raw":
            # piece it, map EVERY piece, merge the emit lists (owner ruling:
            # discard no portion for length)
            # ⚠️ chunk_transcript counts EDUs, and a document ingested as ONE user
            # turn is ONE EDU -- so it does not split a document at all (measured:
            # an 81,145-char piece went to S2 and its output truncated at 32k
            # tokens). Pieces must be LENGTH-bounded, which is the owner's ruling.
            # ⛔ `relations` MUST be in this dict (#15960): a section the merge does
            # not name is a section every piece silently drops, and the probe then
            # scores an arm whose edges were thrown away before scoring.
            merged: dict[str, list] = {
                "entities": [], "events": [], "points": [], "relations": [], "operators": [],
            }
            full = "\n".join(e["text"] for e in edus)
            size = args.piece_chars
            pieces = [full[i:i + size] for i in range(0, len(full), size)]
            for i, text in enumerate(pieces, 1):
                chunk = [{"index": 0, "role": "user", "text": text}]
                print(f"  raw piece {i}: {len(text)} chars", file=sys.stderr)
                out = v2.run_s2(model, text, master, edus=chunk)
                for k in merged:
                    merged[k].extend(_as_dicts(out.get(k), mapping_ok=(k == "relations")))
            embed = merged
            # ⛔ every piece is ONE edu indexed 0, so the writer's `turn_by_point` is
            # all-ties there and it never swaps a NAND — passing no transcript yields
            # the same answer, and a merged re-indexing would invent an order the
            # writer never saw.
            score_edus = None
        else:
            raise SystemExit(f"unknown arm {arm}")

        res = score(rows, embed, args.threshold, menu=menu, master=master,
                    edus=score_edus)
        res["arm"] = arm
        results[arm] = res
        (args.out_dir / f"{arm}.json").write_text(json.dumps(res, indent=2) + "\n")
        print(render(arm, res, args.source.name))

    (args.out_dir / "probe.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"\nartifacts: {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
