"""Entity resolution for ``:Object`` / ``:Subject`` — chain, queue, honest empty (#12047).

Why this module exists
----------------------
``TortoiseSDK.list_dedup_candidates(candidate_type='entity')`` — now the private
``_list_dedup_candidates``, retired into ``review_link_candidates`` — answered from a
hard-coded ``return []`` (#783's stub). ``tortoise_list_dedup_candidates`` is a
live MCP tool, so **"are there duplicate entities?"** answered *"none"* when the
truth was *"cannot answer"*. That is the fail-open shape this codebase refuses
elsewhere: ``record-reconcile`` exists so *"could not compare"* (exit 2) can
never be read as *"clean"* (exit 0). ``#12047`` measured the damage on the hosted
graphs — one person under five names, one role under three spellings, documents
filed as roles — with no queue to review even by hand.

The one thing this module must never do is answer an empty list it did not
measure. A scan that cannot run raises :class:`EntityScanUnavailable`; it never
degrades to ``[]``. ⚠️ Precisely: that holds for the ENTITY READ. A similarity
rung that cannot run (no numpy, no encoder, a short row count) degrades to the
rungs below it and logs — a missing model must not make the queue refuse, and
the exact rung still measures. A semantic-only pair is therefore invisible on a
degraded box, which is the declared cost of the degrade chain.

Identity — what is recorded, and what is refused
------------------------------------------------
``#3590`` (acceptance: ``tests/test_3590_minted_identity_acceptance.py``) made an
entity's durable identity an **opaque id minted once**, with ``name`` a mutable
natural key. That decision **supersedes** the 2026-08 plan's ``obj-`` + sha256
canonical id (``docs/epics/2026-08-09-insight-mining-p2p4/04-plan.md`` §4.4) and
``#783``'s "``create_object(id=canonical)``" indicator:

* ⛔ **Nothing here derives an id from a name.** ``ids.py`` states it — the
  ``obj-<sha26(name)>`` spelling is RECOGNISED (pre-change graphs) but never
  MINTED, because a rename minted a second entity and a delete+re-create
  resurrected the first.
* ✅ **A near-duplicate resolves onto the existing entity by returning that
  entity's existing opaque id** — never by writing a name-derived id. The
  deterministic rungs do this at create time (``entity_identity.resolve_or_mint``
  consults the folded name); the similarity rungs surface a pair for review.

The ladder — and why only the deterministic rungs auto-resolve
--------------------------------------------------------------
``docs/research/2026-09-24-2730-entity-attachment/research-brief.md`` §6 pins the
ladder (scoped exact → alias → embedding/similarity → adjudication → review
queue) and §6.7 pins the constraint that an alias attaches to the **opaque id**
and never re-derives identity from the name. Its adjudication row is explicit
that a false merge is *invisible and hard to undo* while a false split is
*visible and cheap to repair*, and that external practice ("X-series" rows) is
**precision-first**.

This module therefore auto-resolves on the **deterministic** rungs only:

===========  ==================================================  ================
rung         mechanism                                           action
===========  ==================================================  ================
``exact``    ``normalize_entity_name`` equality                   auto-resolve
``alias``    a folded name recorded by an approved merge         auto-resolve
``fuzzy``    ``difflib.SequenceMatcher`` ratio ≥ REVIEW 0.60      **review queue**
``semantic`` embedding cosine ≥ ``embeddings.DEFAULT_THRESHOLD``  **review queue**
``new``      nothing on the ladder matched                       mint (unchanged)
===========  ==================================================  ================

⚠️ The thresholds are not invented here. ``REVIEW_THRESHOLD`` (0.60) and
``AUTO_MERGE_THRESHOLD`` (0.92) are the constants the #783 plan preamble pins
for its DE2E-2 fixture (``04-plan.md`` §7); the semantic rung reuses
``tortoise.embeddings.DEFAULT_THRESHOLD`` because the #2730 brief REFUSED a
second similarity constant ("Do not invent a second constant; reuse the existing
one"). ``AUTO_MERGE_THRESHOLD`` is *reported* on each row (``auto_mergeable``) so
a caller can see the band; the merge itself is still a review decision.

Blocking, not all-pairs
-----------------------
Pairwise comparison is `n(n-1)/2`: 872 Subjects is ~380k comparisons per scan,
and naive transitive closure compounds a single false positive across a whole
cluster (the #2730 brief's named production failures). Candidate generation is
therefore **blocked** — the standard record-linkage reduction — on the MULTI-KEY
union :func:`tortoise.entity_blocking.block_keys` yields, partitioned per
``(label, key)``: ``E`` the folded name, ``B`` a path basename, ``P`` the
``MIN_BLOCK_CHARS`` prefix, one ``T`` per word-prefix, and 8 ``S`` minhash bands.
Equal folded names always share ``E``, so the exact rung can never be missed by
blocking. ⛔ The bound the prefix ALONE imposed is gone for names whose tokens clear the `T`
key's own floor (#12295): a pair whose folded names share no 3-character prefix is no longer
excluded by that fact — the ``T`` (word order / transposition) and ``S`` (typo and separator
classes) keys reach it. ⚠️ That is a relief, NOT a universal: ``T`` is emitted per token matched
by ``_WORD = re.compile(r"[a-z0-9']+")`` that is also at least ``MIN_BLOCK_CHARS`` (3)
characters long, so (i) a transposition whose tokens are shorter than 3 characters shares no
``T`` key (``'ab cd'`` / ``'cd ab'`` share NOTHING), and (ii) ``T`` is ASCII-gated, so a
non-ASCII transposition is reached only where an ``S`` band happens to collide — measured:
``'привет клиент'`` / ``'клиент привет'`` share ``S:(20,…)``, while the shorter
``'привет мир'`` / ``'мир привет'`` share NOTHING. ``_WORD`` is the reach limit, not
non-ASCII: do NOT read this arm as "non-ASCII transpositions are never compared".
``test_every_key_namespace_in_the_union_is_pinned_by_a_pair_that_REQUIRES_it``
pins each of ``P``/``T``/``S`` with a pair whose own namespace its arm REQUIRES (not
"shares alone" — measured, only the ``P`` witness shares ``P`` by itself; the ``T``
witness shares ``T`` and ``S``, the ``S`` witness all three). ⚠️ And the arms do NOT all
assert the same shape, which is the point: the ``P`` arm asserts set EQUALITY (its
intersection is exactly ``{"P:ab "}``, so it is the exclusive pin), while the ``T`` and
``S`` arms assert MEMBERSHIP of their own namespace in an intersection that also holds
others.
⚠️ The
transposition test (`test_the_scan_finds_a_transposition_the_single_prefix_key_could_not`)
does NOT pin the namespace: its pair shares ``T`` *and* ``S``, so deleting either
generator leaves it green. ``E`` is always present; ``P`` is added only where the fold is at least
``MIN_BLOCK_CHARS`` long, and there it is byte-identical to the pre-#12295 single
key, so the block
set is a strict superset of `main`'s. The scan applies NO size cap
(:data:`tortoise.entity_blocking.MAX_BLOCK_SIZE` bounds one QUERY's candidate list
only, and an oversized block is skipped and REPORTED there).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from difflib import SequenceMatcher
from operator import methodcaller

from .entity_visibility import (
    ALIAS_SOURCE_PROP,
    EXTERNAL_ID_SOURCE_PROP,
    alias_key,
    alias_source_map,
    collect_entity_scope_ids,
    encode_alias_sources,
    encode_external_id_sources,
    external_id_source_map,
    filter_scoped_entity_payload,
    filter_scoped_merge_guard,
    filter_scoped_merge_receipt,
    internal_entity_provenance_write_scope,
    merge_alias_source_map,
    merge_external_id_source_map,
    parse_alias_sources,
    parse_external_id_sources,
    receipt_visible,
    sources_visible,
)
from .ep_visibility import internal_entity_write_scope

_logger = logging.getLogger(__name__)


def _resolve_entity_visibility(visible_ids: object = None) -> frozenset[str] | None:
    """Resolve the caller-visibility scope fail-closed (#17495)."""
    try:
        from .ep_visibility import resolve_visible_ids

        explicit = None
        if visible_ids is not None:
            explicit = frozenset(visible_ids)  # type: ignore[arg-type]
        return resolve_visible_ids(explicit)
    except Exception:
        return frozenset()


def _entity_visible(node_id: object, vis: frozenset[str] | None) -> bool:
    if vis is None:
        return True
    return isinstance(node_id, str) and bool(node_id) and node_id in vis

#: Similarity floor for a ``fuzzy`` pair to enter the review queue. Pinned by
#: the #783 plan preamble (DE2E-2: "REVIEW 0.60 ≤ sim < AUTO 0.92").
REVIEW_THRESHOLD = 0.60

#: The top of the fuzzy band. Reported as ``auto_mergeable``; NOT applied
#: automatically — a similarity score alone never merges (#2730 §6.7 gate).
AUTO_MERGE_THRESHOLD = 0.92

#: Folding: a leading article carries no identity ("the owner" IS "owner").
_ARTICLES = frozenset({"the", "a", "an"})

#: Blocking width for the ``P:`` key. ``MIN_BLOCK_CHARS`` folded characters is the
#: shortest PREFIX that keeps pair completeness for the damage classes measured on
#: #12047; since #12295 it is ONE key among the multi-key union
#: (:func:`tortoise.entity_blocking.block_keys`) rather than the whole scan's
#: blocking rule, so the reduction it provides is additive — it is no longer the
#: bound on which pairs are scored. The ~3-orders-of-magnitude figure was measured
#: for the prefix key against all-pairs, not as the scan's own cost.
MIN_BLOCK_CHARS = 3

#: The block-size at which the SCAN reports its largest block. Not a cap: the
#: scan compares every block (a cap would drop pairs a smaller graph showed), and
#: an emerging giant block is the over-merge signal the report exists for.
LARGE_BLOCK_WARN = 200

#: The two labels an entity identity lives on (``entity_identity._IDENTITY_LABELS``).
ENTITY_LABELS = ("Object", "Subject")

#: label → the kind property ONTOLOGY §4.1/§4.2 declares for it.
_KIND_PROP = {"Object": "objectKind", "Subject": "subjectKind"}

#: Above this many scanned entities the semantic rung is skipped (logged), because
#: encoding every name on a read path is unbounded work. The fuzzy + exact rungs
#: still run; the skip is named rather than silent.
SEMANTIC_MAX_ENTITIES = 2000

#: Merge provenance receipt properties persisted as compact JSON scalars on
#: entity nodes so unmerge survives ``rebuild_all`` without relying on FalkorDB
#: map-array support (#16644, #7369).
_MERGE_RECEIPT_PROP = "merge_receipt"
_MERGE_HISTORY_PROP = "merge_history"
_MAX_MERGE_HISTORY = 64

#: Per-node 1-to-1 ontology kind edges that stay anchored to their own carrier
#: during an entity merge (repointing them would corrupt a survivor's kind).
_MERGE_SKIP_REPOINT_RELS = frozenset({"HAS_KIND", "HAS_GENRE"})

#: Deterministic canonical peer label preference for addressable incident edges
#: captured in a merge provenance receipt (#16644).
_PEER_LABEL_PREFERENCE: tuple[str, ...] = (
    "Point", "Object", "Subject", "Event", "Source", "Document", "Concept",
    "Session",
)
_PEER_ADDRESS_PROPS: dict[str, tuple[str, ...]] = {
    "Event": ("id", "eventId"),
    "Source": ("id", "url"),
}
_VALID_PEER_ID_PROPS = frozenset({"id", "eventId", "url"})

#: The pre-#17487 fold's non-word split, kept ONLY by
#: :func:`_pre_17487_fold` to recognise a stored ``canonical_name`` that an older
#: release wrote with the lossy fold (#17487).
_NON_ALNUM = re.compile(r"[^\w]+", re.UNICODE)

#: Benign spelling separators — punctuation that carries NO identity and folds
#: to a space. This is the complement of the identity-bearing set (#17487):
#: ``+``, ``#``, ``%``, ``$``, ``*``, ``=``, ``~``, ``^``, a leading ``.`` and an
#: edge ``-``/``+`` stay in the key so ``C++`` / ``C#`` / ``C``, ``.NET`` /
#: ``NET``, ``A-`` / ``A`` and ``50%`` / ``50`` cannot collide.
_BENIGN_SEPARATORS = frozenset("_\\/,;:|&'\"()[]{}<>@!?")
#: Hyphens/dashes: a separator BETWEEN tokens (``a-b`` == ``a b``), preserved at
#: an edge beside a word char so ``A-`` differs from ``A``.
_DASHES = frozenset("-\u2013\u2014\u2212")

#: A leading article at a WORD boundary (space or the underscore that stands for
#: internal whitespace) — never a bare prefix, so `a-b`/`the-owner` keep their
#: first token (#12047 round-4 finding 5).
_LEADING_ARTICLE = re.compile(r"^(?:the|an|a)(?=[\s_])", re.IGNORECASE)

#: Inter-word spelling separators that carry no distinct entity identity
#: (spaces, underscores, hyphens/dashes between word characters). Trailing or
#: leading symbols like ``C++``, ``C#``, ``A-``, ``.NET``, ``50%`` are NOT
#: matched here, so destructive fold collisions stay distinct (#16607).
_SPELLING_SEP = re.compile(r"(?<=\w)[\s_\-\u2013\u2014]+(?=\w)")
#: Abbreviation periods (``Inc.``, ``Dr.``) and clause commas (``Acme, Inc.``)
#: following a letter before whitespace or end-of-string (#16607).
_SPELLING_SOFT_PUNCT = re.compile(r"(?<=[^\W\d_])[.,](?=\s|$)")
#: #16812: typographic apostrophes (macOS/iOS smart punctuation, U+2018 /
#: U+2019 / U+02BC) are the same apostrophe as ASCII U+0027 for spelling
#: equivalence — NFKC does NOT fold them.
_SPELLING_APOSTROPHES = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u02bc": "'",
})
_WHITESPACE = re.compile(r"\s+")


class EntityScanUnavailable(RuntimeError):
    """The entity scan could not run — never reported as "no duplicates".

    #12047: the stub this module replaces returned ``[]`` unconditionally, which
    a caller had to read as *"no duplicate entities"*. An empty queue is only
    honest when it is the RESULT of a scan; a scan that cannot run raises this so
    the caller sees *"could not compare"* instead of *"clean"*.
    """


# ── Folding ──────────────────────────────────────────────────────────────


def normalize_entity_name(name: object) -> str:
    """The deterministic matching key for an entity name — NEVER the stored name.

    ``#1026`` ruled *"no name patterns; nothing is dropped at mint"*, so this
    value is used for MATCHING only: the node keeps the caller's surface form in
    ``name`` and this folded form rides ``canonical_name`` (the second spelling
    ``entity_identity._NAME_PROPERTIES`` already treats as an addressable name
    key, and the slot the #783 plan §4.1 names for exactly this purpose).

    The fold is: NFKC → casefold → drop a leading article → fold benign
    separators to a space → collapse whitespace, **preserving identity-bearing
    punctuation**. It is deliberately conservative. It does NOT strip legal
    suffixes or honorifics, and it does NOT expand initials: the #2730 brief
    (§6.7) requires those to read the per-kind surface forms from
    ``ontology.kindDefs.<kind>.synonyms`` rather than carry a competing list here
    — a second source of truth for one value is the defect that decision refuses.

    ⛔ IDENTITY-BEARING PUNCTUATION IS KEPT (#17487). The pre-#17487 fold replaced
    every non-word RUN with a space, so ``C++``, ``C#`` and ``C`` all folded to
    ``c`` (likewise ``.NET``/``NET``, ``50%``/``50``, ``A-``/``A``) — a capture
    holding one collider bound the other, and the dedupe scan reported the pair as
    ``exact``/``auto_mergeable``. Only :data:`_BENIGN_SEPARATORS`, the dashes
    between tokens, a period AFTER a word char (``node.js``, ``Inc.``), and a
    LEADING ``#`` before a word token (the ``#12295`` reference class, DROPPED
    rather than spaced) are folded away; every other non-word character stays in
    the key. Benign spelling variants (``plan-doc`` /
    ``plan doc`` / ``the plan doc``, ``daniel-ospina/agent-infra`` /
    ``daniel ospina agent infra``, ``#12295`` / ``12295``) still fold together.

    A name with no word characters at all (``"..."``, ``"!!!"``, ``"#"``) keeps
    its whitespace-collapsed casefolded form instead of folding to ``""`` — so an
    empty key can never match every entity in the graph — and the fold never
    collapses two different symbol-only names (:func:`key_of` / the tests pin
    ``"#"``, ``"###"`` and ``"#!!!"`` stay distinct). Whitespace-only input is
    the only empty result.
    """
    raw = "" if name is None else str(name)
    # `.strip()` first: the article anchor is `^`, so a padded name ("  The Owner")
    # would otherwise keep its article and fold differently from the same name
    # written unpadded. Typographic apostrophes fold to ASCII first (#16812), so
    # they land in the same benign-separator branch as `'` instead of surviving as
    # an identity-bearing symbol.
    folded = unicodedata.normalize(
        "NFKC", raw.translate(_SPELLING_APOSTROPHES)).casefold().strip()
    # ⛔ THE ARTICLE IS A WORD, NOT A PREFIX (#12047 round-4 finding 5). The fold
    # used to split on every punctuation run and then drop a leading
    # ``the``/``an``/``a`` TOKEN — so ``normalize("a-b")`` was ``"b"``, a
    # different key from ``_legacy_fold("a-b") == "ab"``. The create path unions
    # both arms, so a write of "a-b" resolved onto an unrelated `"AB"` node: a
    # merge the queue can never show, because the two spellings do not compare
    # equal under EITHER fold. Stripping is therefore anchored on a real SPACE (or
    # the ``_`` written for internal whitespace): "the owner" → "owner",
    # "a-b" → "a b".
    while True:
        stripped = _LEADING_ARTICLE.sub("", folded, count=1)
        if stripped == folded:
            break
        # The article lookahead does not consume its separating space; strip it
        # so a following leading `#` is still seen as leading ("the #12295").
        folded = stripped.strip()
    # A LEADING `#` marks a numeric reference (`#12295` == `12295`, the #11901
    # hash-dropped class) and is identity-free ONLY when a word token follows it —
    # a bare `#` / `###` / `#!!!` keeps its symbol so the key is never empty.
    pre_hash = folded
    if folded.startswith("#"):
        after_hash = folded.lstrip("#")
        if after_hash and (after_hash[0].isalnum() or after_hash[0] == "_"):
            folded = after_hash
    out: list[str] = []
    last = len(folded) - 1
    for index, char in enumerate(folded):
        if char.isspace() or char in _BENIGN_SEPARATORS:
            out.append(" ")
        elif char in _DASHES:
            at_edge = index == 0 or index == last
            beside_word = (
                (index > 0 and folded[index - 1].isalnum())
                or (index < last and folded[index + 1].isalnum())
            )
            out.append(char if (at_edge and beside_word) else " ")
        elif char == ".":
            # A period AFTER a word char is a separator or an abbreviation period
            # (`node.js`, `Acme, Inc.`); a leading dot (`.NET`) is identity.
            after_word = index > 0 and (folded[index - 1].isalnum()
                                        or folded[index - 1] == "_")
            out.append(" " if after_word else char)
        else:
            out.append(char)
    out_text = _WHITESPACE.sub(" ", "".join(out)).strip()
    if out_text and any(ch.isalnum() or ch == "_" for ch in out_text):
        return out_text
    if out_text:
        # Symbol-only output (no word char): keep the original symbol-only
        # surface (whitespace-collapsed) so `#!!!` and `#` stay distinct and
        # nothing reduces to a bare separator.
        return _WHITESPACE.sub(" ", pre_hash).strip() or out_text
    # Everything folded away (whitespace-only input). Keep a stable, non-empty
    # key rather than a value that would collide with every other such name.
    return " ".join(t for t in re.split(r"\s+", folded.strip()) if t) or folded.strip()


def _pre_17487_fold(name: object) -> str:
    """The pre-#17487 fold, used ONLY to recognise a stale stored ``canonical_name``.

    An older release wrote ``canonical_name`` with :func:`normalize_entity_name` as
    it was before #17487 — every non-word run became a space, so ``C++`` was stored
    as ``c``. Re-folding ``c`` cannot recover the destroyed punctuation, so a row
    whose stored key equals THIS fold of its name is read with the current fold of
    its name (:func:`_stored_or_name_fold`). Never a comparison key.
    """
    raw = "" if name is None else str(name)
    folded = unicodedata.normalize("NFKC", raw).casefold().strip()
    while True:
        stripped = _LEADING_ARTICLE.sub("", folded, count=1)
        if stripped == folded:
            break
        folded = stripped
    tokens = [t for t in _NON_ALNUM.split(folded.replace("_", " ")) if t]
    out = " ".join(tokens)
    if out:
        return out
    return " ".join(t for t in re.split(r"\s+", folded.strip()) if t) or folded.strip()


def _is_stale_canonical_name(name: object, canonical: object) -> bool:
    """Was ``canonical`` written by the pre-#17487 fold of ``name`` (#17487)?

    True only when the STORED key equals :func:`_pre_17487_fold` of the name AND
    the current fold differs — i.e. the stored key lost identity-bearing
    punctuation the current fold keeps (``C++`` stored as ``c``). A stored key
    that already equals the current fold is never stale; a caller-supplied key
    that is not the legacy value is not stale either.
    """
    if not canonical:
        return False
    canon = str(canonical)
    current = normalize_entity_name(name)
    if canon == current:
        return False
    return canon == _pre_17487_fold(name)


def _stored_or_name_fold(name: object, canonical: object) -> str:
    """Comparison key for a stored ``:Object``/``:Subject`` row (#17487).

    * no stored key → the name's fold;
    * the stored key already IS the current fold → return it unchanged (the fold
      is not idempotent for an article+separator name, so re-folding ``"a b"``
      would drop the article again and read ``"a-b"`` as ``"b"`` — ``#12047``);
    * the stored key is the pre-#17487 fold → the name's current fold (the lossy
      fold destroyed identity-bearing punctuation: ``C++`` stored as ``c``);
    * otherwise a caller-supplied key → folded (the pre-#12047 shape is repaired
      by re-folding, as before).
    """
    current = normalize_entity_name(name)
    canon = "" if canonical is None else str(canonical)
    if not canon:
        return current
    if canon == current:
        return canon
    if _is_stale_canonical_name(name, canon):
        return current
    return normalize_entity_name(canon)


def _spelling_equivalence_key(name: object) -> str:
    """Lossless spelling-variant key for disambiguating tied clusters (#16607).

    Collapses only benign cross-tool spelling differences (NFKC, case, leading
    article, whitespace, inter-word ``_``/``-``/dash separators, and trailing
    abbreviation periods / clause commas like ``Acme, Inc.`` vs ``Acme Inc``)
    while preserving identity-bearing punctuation (``C++`` vs ``C#`` vs ``C``,
    ``.NET`` vs ``NET``, ``A+`` vs ``A-``, ``50%`` vs ``50``). Typographic
    apostrophes fold to ASCII ``'`` (#16812).
    """
    raw = "" if name is None else str(name)
    s = unicodedata.normalize("NFKC", raw.translate(_SPELLING_APOSTROPHES)).casefold().strip()
    stripped = _LEADING_ARTICLE.sub("", s, count=1)
    if stripped != s:
        s = stripped.lstrip(" \t\n\r_")
    s = _SPELLING_SOFT_PUNCT.sub("", s)
    s = _SPELLING_SEP.sub(" ", s)
    return _WHITESPACE.sub(" ", s).strip()


def _mutually_equivalent_spellings(a: dict, b: dict) -> bool:
    """True when ``a`` and ``b`` are benign spelling variants of ONE entity (#16607).

    Distinguishes a 3+ spelling cluster (``plan_doc`` / ``plan-doc`` /
    ``the plan doc`` — where tied targets are themselves duplicates of one
    entity) from genuinely competing entities (fuzzy/semantic rivals such as
    ``Acme Hardware`` vs ``Acme Software``, conflicting declared kinds, carriers
    whose equal folds are spelled with separators the spelling key distinguishes,
    or pairs a reviewer already rejected). ``C++`` / ``C#`` / ``C`` no longer
    reach this check: ``#17487`` tightened the fold so they have distinct keys.
    """
    if a["id"] == b["id"]:
        return True
    if a.get("label") != b.get("label"):
        return False
    if not a.get("folded") or a["folded"] != b.get("folded"):
        return False
    if a.get("kind") and b.get("kind") and a["kind"] != b["kind"]:
        return False
    if _pair_reviewed(a, b) or _pair_reviewed(b, a):
        return False
    key_a = _spelling_equivalence_key(a.get("name"))
    return bool(key_a) and key_a == _spelling_equivalence_key(b.get("name"))


def _decode_external_ids(raw: object) -> list[dict]:
    """Decode an entity's ``externalIds`` from JSON string or record list (#16632).

    Reuses :func:`tortoise.projection.entities.normalize_external_ids` so graph
    reads (compact JSON scalar) and in-memory/test dicts (list of records) share
    one lenient decoder that skips blank/malformed entries without failing.
    """
    if raw is None:
        return []
    from .projection.entities import normalize_external_ids

    return normalize_external_ids(raw) or []


def _external_id_keys(raw: object) -> list[tuple[str, str]]:
    """Normalized ``(provider.lower(), id)`` match keys for an entity (#16632)."""
    records = _decode_external_ids(raw)
    if not records:
        return []
    return sorted({
        (rec["provider"].strip().lower(), rec["id"].strip())
        for rec in records
        if rec.get("provider") and rec.get("id")
    })


def _union_external_ids(survivor_raw: object, candidate_raw: object) -> list[dict]:
    """Deduplicated union of ``externalIds`` for merge preservation (#16632).

    Survivor handles take precedence at the ``EXTERNAL_ID_MAX_ENTRIES`` bound so
    existing cross-tool provenance on the canonical survivor is never evicted.
    Deduplication keys on normalized ``(provider.lower(), id)``; when both carry
    the same handle and the survivor lacks ``permanence``, the candidate's
    declared ``permanence`` is preserved.
    """
    from .projection.entities import EXTERNAL_ID_MAX_ENTRIES

    survivor_records = _decode_external_ids(survivor_raw)
    candidate_records = _decode_external_ids(candidate_raw)
    if not survivor_records and not candidate_records:
        return []

    by_key: dict[tuple[str, str], dict] = {}
    ordered: list[dict] = []
    for rec in survivor_records:
        key = (rec["provider"].strip().lower(), rec["id"].strip())
        if key in by_key:
            continue
        copy = dict(rec)
        by_key[key] = copy
        ordered.append(copy)
        if len(ordered) >= EXTERNAL_ID_MAX_ENTRIES:
            break

    for rec in candidate_records:
        key = (rec["provider"].strip().lower(), rec["id"].strip())
        existing = by_key.get(key)
        if existing is not None:
            if "permanence" not in existing and "permanence" in rec:
                existing["permanence"] = rec["permanence"]
            continue
        if len(ordered) >= EXTERNAL_ID_MAX_ENTRIES:
            break
        copy = dict(rec)
        by_key[key] = copy
        ordered.append(copy)

    ordered.sort(key=lambda r: (r["provider"], r["id"]))
    return ordered


def _mutually_equivalent_external_ids(
    a: dict,
    b: dict,
    ext_keys_by_id: dict[str, set[tuple[str, str]]],
) -> bool:
    """True when ``a`` and ``b`` belong to ONE shared-``externalIds`` cluster (#16632).

    Mirrors :func:`_mutually_equivalent_spellings` (#16607) for the deterministic
    ``external_id`` rung: 3+ entities carrying the same ``(provider, id)`` resolve
    cleanly to the oldest canonical survivor, while conflicting declared kinds,
    previously rejected pairs, or two genuinely distinct non-matching entities
    linked only through a multi-handle candidate stay ``ambiguous`` / ``tied_with``.
    """
    if a["id"] == b["id"]:
        return True
    if a.get("label") != b.get("label"):
        return False
    if a.get("kind") and b.get("kind") and a["kind"] != b["kind"]:
        return False
    if _pair_reviewed(a, b) or _pair_reviewed(b, a):
        return False
    keys_a = ext_keys_by_id.get(str(a["id"]))
    keys_b = ext_keys_by_id.get(str(b["id"]))
    return bool(keys_a and keys_b and (keys_a & keys_b))


def block_key(folded: str) -> str:
    """The record-linkage blocking key: the first ``MIN_BLOCK_CHARS`` characters."""
    return folded[:MIN_BLOCK_CHARS]


def similarity(a: str, b: str) -> float:
    """Deterministic string similarity over FOLDED names (``difflib`` ratio)."""
    return SequenceMatcher(None, a, b).ratio()


# ── Scan ─────────────────────────────────────────────────────────────────


def _terminal_entity_predicate(label: str) -> str:
    """The layer's OWN terminal predicate, over both lifecycle and position axes.

    Delegates to :mod:`entity_reads` (which picks the Object/Subject status
    family rather than the Point default) and is imported locally to keep this
    module's import graph acyclic.
    """
    from .entity_reads import _layer_terminal_predicate

    return _layer_terminal_predicate(label)


#: The entity-universe read. ``status`` is a derived cache (§2.6); a terminal
#: entity is a different incarnation (#3590 R5) and is never a merge candidate.
_ENTITY_READ = (
    "MATCH (n:{label}) "
    "WHERE n.id IS NOT NULL "
    # A merge records that this id and its survivor are ONE entity
    # (`resolved_from`), so the retired carrier must not be elected as a
    # SURVIVOR or re-offered as a duplicate — otherwise a re-run writes the
    # alias onto a node the system itself says is no longer the entity, and the
    # real survivor never learns the variant (review F3).
    "AND n.resolved_from IS NULL "
    "AND {terminal} "
    "RETURN n.id, n.name, n.canonical_name, n.{kind}, n.createdAt, "
    "       coalesce(n.dedup_reviewed, ''), n.dedup_target_id, "
    "       n.dedup_rejected_targets, n.externalIds, n.never_merge_with, "
    "       n.aliasSources, n.externalIdSources, n.merge_history, n.merge_receipt"
)


def _pair_reviewed(survivor: dict, candidate: dict) -> bool:
    """True when this exact pair already carries a review verdict.

    * ``merge`` — the candidate was folded into a survivor, so it must never be
      offered again (its new writes are redirected by ``resolved_from``).
    * ``reject`` — the PAIR was refused. The entities stay separate and may each
      still pair with a THIRD entity; only the reviewed combination is suppressed,
      which is why the rejected verdict names the survivor it was decided against
      (``dedup_target_id``).
    """
    # #17488: the explicit symmetric never-merge guard (Keep Separate / Unmerge)
    # suppresses the pair in BOTH directions, regardless of which side carries
    # the rejection verdict.
    cand_id = str(candidate.get("id"))
    surv_id = str(survivor.get("id"))
    for side, other in ((candidate, surv_id), (survivor, cand_id)):
        guarded = side.get("never_merge_with")
        if isinstance(guarded, str):
            guarded = [guarded]
        if isinstance(guarded, (list, tuple, set)) and any(
            str(t) == other for t in guarded if t is not None
        ):
            return True
    verdict = candidate.get("dedup_reviewed") or ""
    if verdict == "merge":
        return True
    if verdict == "reject":
        # ⛔ The verdict is SET-VALUED (#12047 review F1): `dedup_rejected_targets`
        # is the authoritative list, because one scalar slot could not hold two
        # rejections and overwriting it un-suppressed the pair the reviewer had
        # already answered. The scalar `dedup_target_id` stays as the legacy /
        # single-verdict fallback for rows written before the list existed.
        targets = candidate.get("dedup_rejected_targets")
        wanted = str(survivor.get("id"))
        if targets:
            if any(str(t) == wanted for t in targets if t is not None):
                return True
        else:
            target = candidate.get("dedup_target_id")
            # A rejection that recorded NO target was decided against an ambiguous
            # set (`approve_merge` cannot name one survivor), so it suppresses the
            # candidate outright — re-offering it against a different survivor would
            # re-ask a question the reviewer already answered.
            if target is None or str(target) == wanted:
                return True
    # #16644: pair rejection is symmetric when an explicit target list names the
    # counterpart (e.g. a user-forced merge of an older entity into a newer one
    # that was later reversed). Never apply the legacy `target is None` catch-all
    # in the reverse direction so an unrelated survivor stays visible.
    if (survivor.get("dedup_reviewed") or "") == "reject":
        s_targets = survivor.get("dedup_rejected_targets")
        cand_id = str(candidate.get("id"))
        if s_targets and any(
            str(t) == cand_id for t in s_targets if t is not None
        ):
            return True
    return False


def _read_entities(
    graph, label: str, *, visible_ids: object = None,
    vis: frozenset[str] | None = None,
) -> list[dict]:
    """Read every live ``label`` entity the scan can compare. Raises on failure."""
    if vis is None and visible_ids is not None:
        vis = _resolve_entity_visibility(visible_ids)
    if vis is None:
        vis = _resolve_entity_visibility()
    if vis is not None and len(vis) == 0:
        return []
    try:
        rows = graph.query(
            _ENTITY_READ.format(
                label=label,
                kind=_KIND_PROP[label],
                terminal=_terminal_entity_predicate(label),
            )
        ).result_set
    except Exception as exc:
        raise EntityScanUnavailable(
            f"entity scan could not read :{label} — refusing to report an "
            f"empty queue ({type(exc).__name__}: {exc})") from exc
    out = []
    for row in rows:
        (node_id, name, canonical, kind, created_at, reviewed, reviewed_target,
         rejected_targets) = row[:8]
        raw_external_ids = row[8] if len(row) > 8 else None
        raw_never_merge = row[9] if len(row) > 9 else None
        if not name:
            continue
        if not _entity_visible(node_id, vis):
            continue
        folded = _stored_or_name_fold(name, canonical)
        if isinstance(raw_never_merge, str):
            _raw_nm = raw_never_merge
            try:
                _parsed_nm = json.loads(_raw_nm)
                raw_never_merge = (
                    _parsed_nm if isinstance(_parsed_nm, list)
                    else ([_raw_nm] if _raw_nm else [])
                )
            except Exception:
                raw_never_merge = [_raw_nm] if _raw_nm else []
        elif not isinstance(raw_never_merge, (list, tuple, set, frozenset)):
            raw_never_merge = []
        else:
            raw_never_merge = list(raw_never_merge)
        probe = {
            "id": str(node_id),
            "externalIds": raw_external_ids,
            "never_merge_with": raw_never_merge,
            "dedup_target_id": reviewed_target,
            "dedup_rejected_targets": rejected_targets,
            "dedup_reviewed": reviewed or "",
        }
        if len(row) > 10:
            probe[ALIAS_SOURCE_PROP] = row[10]
        if len(row) > 11:
            probe[EXTERNAL_ID_SOURCE_PROP] = row[11]
        if len(row) > 12:
            probe["merge_history"] = row[12]
        if len(row) > 13:
            probe["merge_receipt"] = row[13]
        filtered = filter_scoped_entity_payload(probe, visible_ids=vis, entity=True)
        decoded_ext = _decode_external_ids(filtered.get("externalIds"))
        never_merge = filtered.get("never_merge_with")
        out.append({
            "id": str(node_id),
            "label": label,
            "name": str(name),
            "canonical_name": canonical,
            "folded": folded,
            "kind": kind,
            "createdAt": created_at,
            "dedup_reviewed": filtered.get("dedup_reviewed") or "",
            "dedup_target_id": filtered.get("dedup_target_id"),
            "dedup_rejected_targets": filtered.get("dedup_rejected_targets"),
            "never_merge_with": list(never_merge or []) if isinstance(never_merge, (list, tuple, set)) else [],
            "externalIds": decoded_ext or None,
        })
    return out


def scan_entities(
    graph, *, labels=ENTITY_LABELS, visible_ids: object = None,
) -> list[dict]:
    """Every live entity the resolver can compare, across ``labels``."""
    if not labels:
        raise ValueError(
            "entity scan needs at least one label — an empty label set would "
            "report an empty queue that never read the graph (#12047)")
    vis = _resolve_entity_visibility(visible_ids)
    if vis is not None and len(vis) == 0:
        return []
    entities: list[dict] = []
    for label in labels:
        if label not in ENTITY_LABELS:
            raise ValueError(
                f"entity resolution covers {ENTITY_LABELS}, got {label!r}")
        entities.extend(_read_entities(graph, label, vis=vis))
    return entities


def _semantic_matrix(entities: list[dict], encode_fn) -> dict:
    """Cosine similarity per (id, id) over the FOLDED names — bounded, degrade-safe.

    The rung is not a second identity authority: it only proposes pairs the
    deterministic + fuzzy rungs could not see. ⚠️ It is scoped by the SAME block
    SET as every other rung — since #12295 that is the multi-key union, not one
    prefix — so a pair that shares NO block with this mention is not proposed.
    (It is NOT scoped by a 3-character prefix: a semantically-close pair whose
    folded names share no prefix is compared whenever any key of the union — a
    token, a shingle band — puts them in one block, and the union is a superset of
    the old prefix key, so the semantic pool is WIDER than it was.) That is
    deliberate: cross-block all-pairs is the pair explosion the ladder forbids,
    and a bounded rung that says so is better than an unbounded one. (The semantic
    test therefore places its pair inside one block.) ⛔ It is NOT scoped by any other rung's arithmetic:
    the fuzzy rung's length prune is a LEXICAL bound, so `entity_candidates` only
    applies it to a pair the vectors cannot answer for (#12047 round-3 P2) — a
    lexical omission must never cap the vector pool's recall. The threshold it
    compares against
    is ``embeddings.DEFAULT_THRESHOLD`` — reused, never re-invented (#2730 §5: a
    second similarity constant was REFUSED).

    Returns ``{(id_a, id_b): cosine}`` for every pair ``i < j``; empty on any
    degrade (numpy/model/math failure) — and says so in the log, because a
    silently skipped rung reads as "nothing found".
    """
    if len(entities) < 2:
        return {}
    try:
        import numpy as np
    except Exception as exc:
        _logger.warning("entity semantic rung skipped — numpy unavailable: %s", exc)
        return {}
    ids = [e["id"] for e in entities]
    texts = [e["folded"] for e in entities]
    if encode_fn is None:
        from .embeddings import _encode as encode_fn  # local: heavy import
    try:
        vectors, _degraded = encode_fn(texts)
    except Exception as exc:
        _logger.warning("entity semantic rung skipped — encoder failed: %s", exc)
        return {}
    if vectors is None or len(vectors) != len(texts):
        _logger.warning(
            "entity semantic rung skipped — encoder returned %s rows for %s names",
            None if vectors is None else len(vectors), len(texts))
        return {}
    try:
        mat = np.asarray(vectors, dtype=float)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        unit = mat / norms
        sims = unit @ unit.T
    except Exception as exc:
        # ⛔ The MATH is a degrade path too, not just the encoder call. A
        # length-matching but non-2-D encoder result (e.g. `[1.0, 1.0]`) passed
        # the row check above and then raised `numpy.AxisError` from
        # `np.linalg.norm` OUTSIDE this guard — and because `AxisError` subclasses
        # `ValueError`, `entity_candidates`' caller-error clause re-raised it
        # verbatim, so the whole queue refused with a bare numpy error where this
        # docstring promised a logged degrade.
        _logger.warning(
            "entity semantic rung skipped — similarity math failed %s: %s",
            type(exc).__name__, exc)
        return {}
    return {(ids[i], ids[j]): float(sims[i][j])
            for i in range(len(ids)) for j in range(i + 1, len(ids))}


def entity_candidates(graph, *, limit: int | None = 50,
                      review_threshold: float = REVIEW_THRESHOLD,
                      include_semantic: bool = True,
                      encode_fn=None,
                      labels=ENTITY_LABELS,
                      visible_ids: object = None) -> list[dict]:
    """Ambiguity pairs over live ``:Object`` / ``:Subject`` — blocked, deterministic.

    Each row is shaped like a content-dedup row so the same review surface and the
    same ``approve_merge`` contract apply:
    ``{id, existing_id, target_id, name, existing_name, label, kind, method,
    similarity, candidate_type: 'entity', status: 'pending', auto_mergeable}``.

    ``id`` is the DUPLICATE (the node a merge would fold away) and ``existing_id``
    the survivor. The pairing is deterministic: within a block the OLDER entity
    survives (``createdAt`` then ``id``), so re-running the scan yields the same
    pair, which is what lets ``approve_merge`` recompute the thing it reviewed.

    Rows whose two kinds are both declared and DIFFER are kept (a wrong kind is
    part of the measured damage) but are never ``auto_mergeable``: mismatched
    kinds are evidence against identity, so they always take a human decision.

    ``limit=None`` means NO truncation. The review surface passes a limit (it is a
    paged read); :func:`entity_pair_for` passes ``None`` because it must be able
    to find the row the surface displayed for ANY limit the caller used.
    """
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")
    try:
        vis = _resolve_entity_visibility(visible_ids)
        if vis is not None and len(vis) == 0:
            return []
        entities = (
            scan_entities(graph, labels=labels)
            if vis is None
            else scan_entities(graph, labels=labels, visible_ids=vis)
        )
        if not entities:
            return []
        by_id = {str(ent["id"]): ent for ent in entities}
        emitted: set[tuple[str, str]] = set()
        pairs: list[dict] = []

        # ── Rung 0: Deterministic externalIds index FIRST (#16632) ───────
        # Consult normalized `(provider.strip().lower(), id.strip())` handles
        # BEFORE name/alias/blocking/fuzzy/semantic rungs so cross-tool entities
        # sharing an exact external handle match at score 1.0 even when their
        # display names share zero lexical or blocking overlap.
        ext_keys_by_id: dict[str, set[tuple[str, str]]] = {}
        ext_buckets: dict[tuple[str, str, str], list[dict]] = {}
        for ent in entities:
            keys = _external_id_keys(ent.get("externalIds"))
            if not keys:
                continue
            eid = str(ent["id"])
            ext_keys_by_id[eid] = set(keys)
            ent_label = ent["label"]
            for prov, ext_id in keys:
                ext_buckets.setdefault((ent_label, prov, ext_id), []).append(ent)

        ext_pair_matches: dict[tuple[str, str], list[dict[str, str]]] = {}
        for (_ent_label, prov, ext_id), bucket_members in sorted(ext_buckets.items()):
            if len(bucket_members) < 2:
                continue
            ordered = sorted(
                bucket_members,
                key=lambda e: (str(e["createdAt"] or ""), e["id"]),
            )
            ref = {"provider": prov, "id": ext_id}
            for i, left in enumerate(ordered):
                for right in ordered[i + 1:]:
                    if left["id"] == right["id"]:
                        continue
                    ext_pair_matches.setdefault(
                        (left["id"], right["id"]), []).append(ref)

        for (survivor_id, candidate_id), matched_refs in ext_pair_matches.items():
            survivor = by_id[survivor_id]
            candidate = by_id[candidate_id]
            # Respect #2730 §6.7 previously rejected pairs (in either direction).
            if _pair_reviewed(survivor, candidate) or _pair_reviewed(candidate, survivor):
                continue
            emitted.add((survivor_id, candidate_id))
            kind_mismatch = bool(
                survivor["kind"] and candidate["kind"]
                and survivor["kind"] != candidate["kind"])
            fuzzy_sim = (1.0 if survivor["folded"] == candidate["folded"]
                         else similarity(survivor["folded"], candidate["folded"]))
            deduped_refs = sorted(
                {(r["provider"], r["id"]) for r in matched_refs})
            pairs.append({
                "id": candidate["id"],
                "candidate_id": candidate["id"],
                "existing_id": survivor["id"],
                "target_id": survivor["id"],
                "name": candidate["name"],
                "existing_name": survivor["name"],
                "label": survivor["label"],
                "kind": candidate["kind"],
                "existing_kind": survivor["kind"],
                "kind_mismatch": kind_mismatch,
                "method": "external_id",
                "match_reason": "external_id",
                "matched_external_ids": [
                    {"provider": prov, "id": ext_id}
                    for prov, ext_id in deduped_refs
                ],
                "similarity": 1.0,
                "fuzzy_similarity": round(float(fuzzy_sim), 4),
                "semantic_similarity": None,
                # Conflicting declared kinds are evidence AGAINST identity
                # (#2730 §6.7): never auto_mergeable even on shared externalId.
                "auto_mergeable": bool(not kind_mismatch),
                "candidate_type": "entity",
                "status": "pending",
            })

        # ⛔ #12295 — MULTI-KEY BLOCKING. This used to group on ONE key,
        # ``block_key(folded)`` = the first ``MIN_BLOCK_CHARS`` folded
        # characters, so ``the project alpha`` and ``alpha project`` — a
        # transposition, and one of the classes `#11901` measured at a 0.0 %
        # attach rate — landed in different blocks and the pair was never
        # compared, at ANY similarity. The block set is now the union of the
        # folded key, the folded prefix (KEPT: it is the key main blocked on, so
        # keeping it preserves main's pairing set), per-token prefixes and LSH
        # shingle bands (``entity_blocking``, Zep's shape,
        # ``dedup_helpers.py``). Candidate generation only: every rung below
        # still decides, and nothing here can auto-merge on a similarity.
        # ⛔ NO SIZE CAP on this path. A cap would drop pairs main compared, which
        # is a behaviour change disguised as a bound; the block-size distribution
        # is reported instead, because an emerging giant block is the over-merge
        # signal a cap would merely hide.
        from .entity_blocking import BlockIndex

        index = BlockIndex.from_rows(entities)
        blocks = index.blocks()
        _stats = index.stats()
        if _stats["max_block_size"] >= LARGE_BLOCK_WARN:
            _logger.warning(
                "entity blocking: largest block holds %d of %d %s entities "
                "(%d blocks) — an emerging giant block is the over-merge signal "
                "(#12295); the scan compared it in full rather than dropping it",
                _stats["max_block_size"], _stats["members"],
                "/".join(sorted({e["label"] for e in entities})),
                _stats["blocks"])
        #: Pairs already compared. A union of keys puts one PAIR in several blocks
        #: (up to ~12: ``E``, ``B``, ``P``, one ``T`` per token, 8 ``S`` bands), and
        #: a pair's ROW is identical in every one of them — `fuzzy_sim`, `sem_sim`,
        #: `kind_mismatch` and the survivor/candidate assignment are pure functions
        #: of the pair. ``settled`` stays per block so a candidate that ties
        #: with TWO genuinely distinct carriers (e.g. two kind-conflicting rows
        #: sharing a folded name) still sees both carriers across blocks and
        #: surfaces as ``ambiguous`` / ``tied_with`` rather than silently merging
        #: (#2730 §6.7). Meanwhile, the ``best`` reduction below collapses tied
        #: survivors that are *mutually equivalent spelling variants* of ONE entity
        #: (``plan_doc`` / ``plan-doc`` / ``the plan doc``) or *mutually equivalent
        #: shared-externalId clusters* (#16632) to their deterministic canonical
        #: survivor (oldest ``createdAt``, then ``id``) so 3+ clusters no longer
        #: trigger permanent ``approve_merge`` lockout (#16607).
        #: ⛔ The dedupe is checked at the TOP of the pair loop, before the vector
        #: lookup, the length prune and ``similarity``: a dedupe placed after them
        #: skips only the append, and the repeated comparison it was added to avoid
        #: still happens (a pair in 6 blocks measured 6 ``similarity`` calls, and a
        #: never-emitted transposition 3 — #12295 round-2 B4).

        sem: dict = {}
        if include_semantic and len(entities) <= SEMANTIC_MAX_ENTITIES:
            sem = _semantic_matrix(entities, encode_fn)
        elif include_semantic:
            _logger.warning(
                "entity semantic rung skipped — %d entities exceeds the bounded "
                "scan of %d; the exact and fuzzy rungs still ran",
                len(entities), SEMANTIC_MAX_ENTITIES)
        if sem:
            from .embeddings import DEFAULT_THRESHOLD as _SEM_FLOOR
        else:
            _SEM_FLOOR = 1.0

        for member_ids in blocks:
            members = [by_id[i] for i in member_ids if i in by_id]
            if len(members) < 2:
                continue
            members.sort(key=lambda e: (str(e["createdAt"] or ""), e["id"]))
            settled: set[str] = set()
            for i, left in enumerate(members):
                for right in members[i + 1:]:
                    if right["id"] in settled:
                        continue
                    # Already COMPARED from another block this pair shares — the
                    # verdict, not just the row, is a pure function of the pair,
                    # so it is recorded here rather than at the emit path. (At the
                    # emit path a pair that is NOT emitted — a transposition whose
                    # similarity stays under the review floor — was recorded
                    # nowhere and re-compared once per shared block: measured 3
                    # `similarity` calls for one pair, #12295 round-2 B4.)
                    _pair_key = (left["id"], right["id"])
                    if _pair_key in emitted:
                        continue
                    emitted.add(_pair_key)
                    # #17488: the blocker itself refuses a never-merge pair.
                    if index.pair_excluded(left["id"], right["id"]):
                        continue
                    # ⛔ TWO rungs, TWO candidate pools (#12047 round-3 P2). The
                    # length bound below is a LEXICAL one: difflib's ratio is
                    # <= 2*min/(sum), so a pair that cannot reach the review
                    # floor needs no comparison. Applying it BEFORE the vector
                    # lookup let one rung's arithmetic prune another rung's pool —
                    # 'abc corp' vs 'abc corporation international holdings' is
                    # scored by the vectors and was dropped unlooked-at, an
                    # undeclared bound and exactly the under-report this module
                    # exists to remove. So the vector is read FIRST (a dict hit),
                    # and the prune applies only when the semantic rung cannot
                    # answer for this pair — `_SEM_FLOOR` is 1.0 when `sem` is
                    # empty, so an off/absent rung prunes exactly as before.
                    _la, _lb = len(left["folded"]), len(right["folded"])
                    sem_sim = sem.get((left["id"], right["id"]))
                    if sem_sim is None:
                        sem_sim = sem.get((right["id"], left["id"]))
                    _sem_can_answer = sem_sim is not None and sem_sim >= _SEM_FLOOR
                    if (not _sem_can_answer and _la and _lb
                            and 2 * min(_la, _lb) < review_threshold * (_la + _lb)):
                        continue
                    fuzzy_sim = (1.0 if left["folded"] == right["folded"]
                                 else similarity(left["folded"], right["folded"]))
                    if fuzzy_sim >= 1.0:
                        method, sim = "exact", 1.0
                    elif fuzzy_sim >= review_threshold:
                        method, sim = "fuzzy", fuzzy_sim
                    elif sem_sim is not None and sem_sim >= _SEM_FLOOR:
                        # Only the vector rung sees this pair. It is a PROPOSAL,
                        # never an auto-merge: a raw cosine is not calibrated
                        # against this graph's names (#2730).
                        method, sim = "semantic", sem_sim
                    else:
                        continue
                    # Older survives; the newer is the candidate (deterministic).
                    survivor, candidate = left, right
                    if _pair_reviewed(survivor, candidate):
                        continue
                    if fuzzy_sim >= 1.0:
                        # Only an EMITTED 1.0 row settles its candidate. Doing
                        # this before the reviewed-pair filter (as this did) hid
                        # two things: after a REJECTED exact pair the candidate
                        # matched no other survivor for the rest of the scan (a
                        # genuine duplicate silently vanished from the queue,
                        # contradicting `_pair_reviewed`'s "only the reviewed
                        # combination is suppressed"), and a candidate that is an
                        # exact twin of TWO survivors lost the tie, so the queue
                        # elected the older one instead of showing `ambiguous`
                        # and `entity_pair_for` would merge a pair the reviewer
                        # was never told was a tie.
                        settled.add(right["id"])
                    kind_mismatch = bool(
                        survivor["kind"] and candidate["kind"]
                        and survivor["kind"] != candidate["kind"])
                    pairs.append({
                        "id": candidate["id"],
                        "candidate_id": candidate["id"],
                        "existing_id": survivor["id"],
                        "target_id": survivor["id"],
                        "name": candidate["name"],
                        "existing_name": survivor["name"],
                        "label": survivor["label"],
                        "kind": candidate["kind"],
                        "existing_kind": survivor["kind"],
                        "kind_mismatch": kind_mismatch,
                        "method": method,
                        "similarity": round(float(sim), 4),
                        "fuzzy_similarity": round(float(fuzzy_sim), 4),
                        "semantic_similarity": (None if sem_sim is None
                                                else round(float(sem_sim), 4)),
                        # Advisory for a write-path caller. A merge still takes a
                        # review verdict, and a mismatched-kind pair never
                        # qualifies (the kinds are evidence AGAINST identity).
                        "auto_mergeable": bool(
                            method in ("exact", "fuzzy")
                            and sim >= AUTO_MERGE_THRESHOLD
                            and not kind_mismatch),
                        "candidate_type": "entity",
                        "status": "pending",
                    })

        # One row per duplicate: a node with several plausible twins is reviewed
        # against its best match only, so a merge cannot silently fold two
        # different entities into one (the transitive-closure failure).
        def _survivor_order(pair: dict) -> tuple[str, str]:
            ent = by_id.get(pair["existing_id"])
            return (str((ent or {}).get("createdAt") or ""), pair["existing_id"])

        grouped: dict[str, list[dict]] = {}
        for pair in pairs:
            grouped.setdefault(pair["candidate_id"], []).append(pair)
        best: dict[str, dict] = {}
        for cid, group in grouped.items():
            # Deterministic rung precedence: `external_id` outranks name rungs
            # at equal similarity (#16632), and within a rung oldest `(createdAt,
            # id)` is the canonical survivor (#16607).
            group.sort(key=lambda p: (
                -p["similarity"],
                0 if p["method"] == "external_id" else 1,
                *_survivor_order(p),
            ))
            top_sim = group[0]["similarity"]
            top_is_ext = group[0]["method"] == "external_id"
            # Deduplicate top-scoring rows by survivor id while preserving
            # deterministic canonical survivor order (oldest createdAt, then id).
            tied_rows: list[dict] = []
            seen_survivors: set[str] = set()
            for p in group:
                if abs(p["similarity"] - top_sim) >= 1e-9:
                    break
                if top_is_ext and p["method"] != "external_id":
                    break
                sid = p["existing_id"]
                if sid in seen_survivors:
                    continue
                seen_survivors.add(sid)
                tied_rows.append(p)

            # Collapse tied survivors that are mutually equivalent (shared
            # externalIds cluster under #16632, or benign spelling variants under
            # #16607) onto their canonical survivor (oldest createdAt, then id),
            # while preserving `ambiguous` / `tied_with` whenever two tied
            # survivors are genuinely distinct entities (fuzzy/semantic rivals,
            # two distinct external targets linked only through a multi-handle
            # candidate, conflicting declared kinds, or previously rejected
            # pairs).
            clusters: list[list[dict]] = []
            for p in tied_rows:
                p_ent = by_id.get(p["existing_id"])
                placed = False
                if p_ent is not None:
                    for cluster in clusters:
                        if all(
                            (m_ent := by_id.get(m["existing_id"])) is not None
                            and (
                                _mutually_equivalent_external_ids(
                                    p_ent, m_ent, ext_keys_by_id)
                                if top_is_ext
                                else _mutually_equivalent_spellings(p_ent, m_ent)
                            )
                            for m in cluster
                        ):
                            cluster.append(p)
                            placed = True
                            break
                if not placed:
                    clusters.append([p])

            top = dict(clusters[0][0])
            tied = [c[0]["existing_id"] for c in clusters[1:]]
            # A candidate with two genuinely distinct equally-good survivors is
            # NOT resolved here. The queue shows the tie so a reviewer sees it,
            # and `approve_merge` refuses on it (route-then-refuse, #3590 R8) —
            # the read surface must not pick a survivor on the reviewer's behalf.
            top["ambiguous"] = bool(tied)
            if tied:
                top["tied_with"] = tied
            best[cid] = top
        rows = sorted(best.values(),
                      key=lambda p: (-p["similarity"], p["candidate_id"]))
        return rows if limit is None else rows[:limit]
    except (EntityScanUnavailable, ValueError):
        # A caller error (an empty label set) is not a scan failure and must not
        # be relabelled as one — nor swallowed into an empty queue.
        raise
    except Exception as exc:
        raise EntityScanUnavailable(
            f"entity scan failed — refusing to report an empty queue "
            f"({type(exc).__name__}: {exc})") from exc


# ── Resolution for a single name ─────────────────────────────────────────


def follow_resolved_from(graph, label: str, node_id: str) -> str:
    """Follow a recorded merge pointer to the entity that SURVIVED.

    A merged-away node keeps its id and its surface form (#2730 §6.7.3 — the
    original is evidence, never deleted or rewritten), so a later write of that
    spelling resolves to the OLD node first. It must not: the merge said these
    are one entity, and a write landing on the retired carrier would grow a third
    node the next time the merge is re-run. ``resolved_from`` is the reversible
    mapping that makes the id hop safe — the same shape record-linkage practice
    calls a redirect from a duplicate to the canonical entity.

    A single hop, cycle-guarded by the ``seen`` set: a chain longer than the graph
    allows is a corrupt record, and following it forever on a WRITE path would
    hang the write. Returns ``node_id`` unchanged when there is no pointer.
    """
    current = str(node_id)
    seen = {current}
    if label not in ENTITY_LABELS:
        raise ValueError(
            f"entity resolution covers {ENTITY_LABELS}, got {label!r}")
    while True:
        try:
            row = graph.query(
                f"MATCH (n:{label} {{id:$id}}) RETURN n.resolved_from",
                params={"id": current},
            ).result_set
        except Exception as exc:
            # ⛔ NOT swallowed (review): returning the PRE-hop id on a failed read
            # is the one outcome this hop exists to prevent — a write resolved
            # onto a carrier the merge already retired — and it looked like a
            # successful resolve. Sibling reads here (`_read_entities`,
            # `find_live_holder`) raise for the same reason: the module's contract
            # is "cannot answer" ≠ "no answer".
            raise EntityScanUnavailable(
                f"could not follow resolved_from for {node_id!r} — refusing to "
                f"resolve onto a possibly-retired carrier "
                f"({type(exc).__name__}: {exc})") from exc
        target = row[0][0] if row else None
        if not target or str(target) in seen:
            return current
        current = str(target)
        seen.add(current)


def find_live_holder(
    graph, label: str, folded: str, *, legacy: str | None = None,
    visible_ids: object = None,
) -> list[tuple[str, str]]:
    """Live ``label`` entities matching ``folded`` — as ``(id, rung)`` pairs.

    ``rung`` is ``"exact"`` when the folded key is the entity's own
    ``canonical_name`` and ``"alias"`` when it was recorded by an approved merge
    (``aliases[]``). Both resolve deterministically; the caller reports which
    rung fired.

    ``legacy`` is the pre-#17487 fold spelling of the name being resolved. When
    supplied, the query also matches a stored ``canonical_name`` equal to it and
    post-filters every hit against the row's CURRENT fold
    (:func:`_stored_or_name_fold`), so a legacy row is found for its current-fold
    variant and never for a different entity (``C`` must not match a legacy
    ``C++`` stored as ``c``).

    ⛔ A merged-away carrier is followed to its survivor **before**
    de-duplication (review F8). The candidate keeps its own ``canonical_name``
    (its surface form is evidence), so a merged variant matches BOTH the
    survivor's alias and the retired carrier's key — reporting that as
    ``ambiguous`` would make "these are one entity" turn the read surface into
    "there are two", inviting a review of a settled merge.
    """
    if label not in ENTITY_LABELS:
        # The label reaches a Cypher label position, so it is validated here
        # exactly as `scan_entities` validates it: `entity_identity`'s
        # `_require_identity_label` is the repo's allowlist guard for this, and
        # the projection states the rule (a label is never interpolated from an
        # unvalidated source). `resolve_entity_name` is a public entry point that
        # passes its label straight here.
        raise ValueError(
            f"entity resolution covers {ENTITY_LABELS}, got {label!r}")
    vis = _resolve_entity_visibility(visible_ids)
    if vis is not None and len(vis) == 0:
        return []
    try:
        legacy_clause = "n.canonical_name = $l OR " if legacy else ""
        params: dict = {"k": folded}
        if legacy:
            params["l"] = legacy
        rows = graph.query(
            f"MATCH (n:{label}) "
            "WHERE n.id IS NOT NULL "
            f"AND {_terminal_entity_predicate(label)} "
            "AND (n.canonical_name = $k OR "
            f"     {legacy_clause}"
            "     (typeof(n.aliases) = 'List' AND $k IN n.aliases)) "
            "RETURN n.id, n.name, n.canonical_name, "
            "       (typeof(n.aliases) = 'List' AND $k IN n.aliases), "
            "       n.aliases, n.aliasSources",
            params=params,
        ).result_set
    except Exception as exc:
        raise EntityScanUnavailable(
            f"entity resolution could not read :{label} — refusing to guess "
            f"({type(exc).__name__}: {exc})") from exc
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        node_id = row[0] if row else None
        node_name = row[1] if row and len(row) > 1 else None
        node_canonical = row[2] if row and len(row) > 2 else None
        alias_hit = row[3] if row and len(row) > 3 else False
        aliases = row[4] if row and len(row) > 4 else None
        alias_sources = row[5] if row and len(row) > 5 else None
        if not node_id or not _entity_visible(node_id, vis):
            continue
        # #17487: the legacy key matched only because the old fold destroyed
        # identity-bearing punctuation (`C++` stored as `c`). The row's CURRENT
        # fold is the truth, so a request for `C` is not this row and a request
        # for `c++` is (the `legacy` arm above is what finds it).
        exact = _stored_or_name_fold(node_name, node_canonical) == folded
        if not exact and not alias_hit:
            continue
        resolved = follow_resolved_from(graph, label, str(node_id))
        if resolved in seen:
            continue
        if vis is not None:
            if not _entity_visible(resolved, vis):
                continue
            if not exact:
                source_map = alias_source_map(alias_sources)
                matched = [
                    a for a in (aliases if isinstance(aliases, (list, tuple)) else [])
                    if isinstance(a, str) and (
                        a == folded or alias_key(a) == alias_key(folded)
                    )
                ]
                if not any(
                    sources_visible(source_map.get(alias_key(a)), vis)
                    for a in matched
                ):
                    continue
        seen.add(resolved)
        out.append((resolved, "exact" if exact else "alias"))
    return out

def resolve_entity_name(graph, label: str, name: str, *,
                        include_semantic: bool = False,
                        encode_fn=None,
                        external_ids: object = None,
                        visible_ids: object = None) -> dict:
    """Run the ladder for ONE name and say what it found — never silently "new".

    Returns ``{name, folded, resolution, entity_id, similarity, requires_review,
    candidates}`` where ``resolution`` is ``external_id`` | ``exact`` |
    ``alias`` | ``fuzzy`` | ``semantic`` | ``new`` | ``ambiguous``.

    ``external_id``/``exact``/``alias`` are deterministic and safe to write onto
    (``requires_review=False``). ``fuzzy``/``semantic`` are PROPOSALS:
    ``requires_review=True`` always, because similarity alone is not evidence
    enough to merge (#2730 §6.7 gate). ``ambiguous`` — more than one live entity
    matching the supplied external handle or folded key — is returned with every
    holder id and ``entity_id=None``, never collapsed to one: route-then-refuse
    (#3590 R8).
    """
    folded = normalize_entity_name(name)
    entities: list[dict] | None = None
    vis = _resolve_entity_visibility(visible_ids)

    def _scan():
        if vis is None:
            return scan_entities(graph, labels=(label,))
        return scan_entities(graph, labels=(label,), visible_ids=vis)

    # Rung 0 (#16632): consult supplied `externalIds` FIRST before name/alias.
    wanted_ext_keys = set(_external_id_keys(external_ids))
    if wanted_ext_keys:
        entities = _scan()
        ext_matches = [
            ent for ent in entities
            if set(_external_id_keys(ent.get("externalIds"))) & wanted_ext_keys
        ]
        if len(ext_matches) == 1:
            return {"name": name, "folded": folded, "label": label,
                    "resolution": "external_id", "entity_id": ext_matches[0]["id"],
                    "similarity": 1.0, "requires_review": False, "candidates": []}
        if len(ext_matches) > 1:
            return {"name": name, "folded": folded, "label": label,
                    "resolution": "ambiguous", "entity_id": None,
                    "similarity": 1.0, "requires_review": True,
                    "candidates": [ent["id"] for ent in ext_matches]}

    holders = find_live_holder(
        graph, label, folded,
        legacy=_pre_17487_fold(name),
        visible_ids=vis)
    if len(holders) == 1:
        entity_id, rung = holders[0]
        return {"name": name, "folded": folded, "label": label,
                "resolution": rung, "entity_id": entity_id,
                "similarity": 1.0, "requires_review": False, "candidates": []}
    if len(holders) > 1:
        return {"name": name, "folded": folded, "label": label,
                "resolution": "ambiguous", "entity_id": None,
                "similarity": 1.0, "requires_review": True,
                "candidates": [h[0] for h in holders]}

    if entities is None:
        entities = _scan()
    # ⛔ DETERMINISTIC EQUALITY COMES FIRST, and it is a GROUP, not a winner.
    # `find_live_holder` above answers from the STORED keys (`canonical_name`,
    # `aliases`). An entity written before #12047 carries neither — the exact
    # shape of the damage #12047 measured on the hosted graphs — so the folded
    # rung below would have called a fold-EQUAL match "fuzzy, requires_review"
    # (a deterministic identity mis-reported as a proposal, while the queue
    # reports the same pair as `exact`). Worse, when TWO such legacy rows fold
    # to one key, picking the best-scored one returned a SINGLE id for a pair of
    # live twins: a resolver answering "this is the entity" where the truth is
    # "ambiguous", which is the fail-open shape route-then-refuse (#3590 R8)
    # exists to prevent. Group first, then decide.
    ties = [ent for ent in entities if ent["folded"] == folded]
    if len(ties) == 1:
        return {"name": name, "folded": folded, "label": label,
                "resolution": "exact", "entity_id": ties[0]["id"],
                "similarity": 1.0, "requires_review": False, "candidates": []}
    if len(ties) > 1:
        return {"name": name, "folded": folded, "label": label,
                "resolution": "ambiguous", "entity_id": None,
                "similarity": 1.0, "requires_review": True,
                "candidates": [ent["id"] for ent in ties]}
    scored = []
    for ent in entities:
        # ⛔ Only a MERGE verdict removes an entity from the ladder. It was a
        # blanket `if ent["dedup_reviewed"]: continue`, which also skipped a
        # REJECT — and `_pair_reviewed` is explicit that a rejection suppresses
        # only the reviewed COMBINATION, so a candidate rejected against one
        # survivor must still be visible against the next name queried. Skipping
        # it reported `resolution="new"`, `similarity=0.0` beside a live
        # 0.8-similar node: the caller was told "nothing similar exists" about an
        # entity the scan had just read, and with `requires_review=False`.
        if (ent.get("dedup_reviewed") or "") == "merge":
            continue
        sim = similarity(folded, ent["folded"])
        scored.append((sim, ent))
    scored.sort(key=lambda s: (-s[0], s[1]["id"]))
    if scored and scored[0][0] >= REVIEW_THRESHOLD:
        sim, ent = scored[0]
        return {"name": name, "folded": folded, "label": label,
                "resolution": "fuzzy", "entity_id": ent["id"],
                "similarity": round(float(sim), 4), "requires_review": True,
                "candidates": [e["id"] for _s, e in scored[:5]]}
    return {"name": name, "folded": folded, "label": label,
            "resolution": "new", "entity_id": None, "similarity": 0.0,
            "requires_review": False, "candidates": []}


# ── Applying a review verdict (non-destructive) ──────────────────────────


def _identity_row(graph, node_id: str, var: str, projection: str):
    """``projection`` over the ONE identity label that carries ``node_id``.

    Both identity labels are tried in a fixed order — never an unlabelled
    `MATCH (n) WHERE n.id = $id`, which full-scans every label in the graph.
    """
    for label in ("Object", "Subject"):
        rows = graph.query(
            f"MATCH ({var}:{label} {{id:$id}}) " + projection,
            params={"id": node_id}).result_set
        if rows:
            return rows[0]
    return None


def _entity_label(graph, node_id: str) -> str | None:
    """Which identity label carries ``node_id`` — the fixed two-label probe.

    Needed because ``follow_resolved_from`` is LABEL-scoped and a merge caller
    supplies only an id. The order is ``("Object", "Subject")``, the same one
    ``_identity_row`` uses, so the two cannot disagree about which node a
    projection read.
    """
    for label in ("Object", "Subject"):
        rows = graph.query(
            f"MATCH (n:{label} {{id:$id}}) RETURN n.id",
            params={"id": node_id}).result_set
        if rows:
            return label
    return None


def _survivor_fixpoint(graph, survivor_id: str) -> tuple[str, bool]:
    """``(id, hopped)`` — the entity ``survivor_id`` finally names (#12296, M-4).

    ``apply_entity_merge`` must write the redirect onto an entity that is not
    itself retired. Writing ``candidate -> survivor`` where the survivor already
    carries ``resolved_from`` creates a CHAIN — ``candidate -> survivor ->
    fixpoint`` — which ``follow_resolved_from`` then collapses silently
    (``entity_resolver.py:556-577``), so a second hop the reviewer never saw is
    applied by every identity read from then on. `#12186` round 2 measured the
    consequence: nothing in this tree bounds or reports chain length.

    Hopping the survivor first makes the invariant hold BY CONSTRUCTION — after
    this, no merge can create a chain of length >= 2 — which is also what makes
    ``entity_verdict.group_join``'s ``dependents >= 1`` a reliable reading of
    "this target is a group".

    ⛔ **Hopping the SURVIVOR is only one of the two legs — and the other was
    missing (measured: `N0 -> N1`, then `N1 -> N2` left `N0 -> N1 -> N2`, length
    3 after one more).** A group survivor is a perfectly eligible CANDIDATE
    (`scan_entities` keeps live nodes; its only filter is `resolved_from IS
    NULL`), so the chain is created by retiring the *candidate*:

    * a candidate that is ALREADY retired is refused — its entity is the fixpoint,
      and merging it would write a second hop the reviewer never saw;
    * the candidate's DEPENDENTS are re-pointed at the final survivor in the same
      merge (path-shortening), so every edge stays one hop deep;
    * the candidate's ``aliases[]`` are unioned into the survivor's, so a spelling
      the group folded earlier is not stranded on a retired node — which is what
      keeps ``entity_verdict``'s alias escape working after a group merge.

    ``hopped`` is returned rather than only applied: it is the evidence that a
    chain existed (`#12186` M-10's *reporting* half), and a caller that expected a
    live survivor learns it was redirected rather than discovering it from a
    later read. It is a BOOLEAN, not a hop count, on purpose:
    ``follow_resolved_from`` already walks to a fixpoint, so counting here would
    report the length of a chain this function deliberately does not walk. A
    lookup that cannot resolve the label returns ``(survivor_id, False)`` — the
    caller's own ``_identity_row`` read then raises ``No entity``, which is the
    honest answer for an id that is not an entity.
    """
    label = _entity_label(graph, survivor_id)
    if label is None:
        return str(survivor_id), False
    fixed = follow_resolved_from(graph, label, survivor_id)
    # ⛔ `follow_resolved_from` STOPS on a cycle and returns `current` (its own
    # cycle guard) — so on a cyclic `resolved_from` record the "fixpoint" it hands
    # back is still retired, and writing `candidate -> fixed` would create the
    # 2-hop chain this function exists to make impossible. Cannot-answer is the
    # honest response, and `EntityScanUnavailable` is this module's contract for
    # it. Reachable only from an out-of-band/legacy cycle: this verb cannot create
    # one.
    row = graph.query(
        f"MATCH (n:{label} {{id:$id}}) RETURN n.resolved_from",
        params={"id": str(fixed)}).result_set
    if row and row[0] and row[0][0]:
        raise EntityScanUnavailable(
            f"the fixpoint for {survivor_id!r} is itself retired ({fixed!r}) — a "
            "cyclic resolved_from record; refusing to write a 2-hop chain")
    return str(fixed), str(fixed) != str(survivor_id)


def _dependents_of(graph, node_id: str) -> list[str]:
    """Ids whose ``resolved_from`` names ``node_id`` — the group it stands for.

    Label-scoped on the two identity labels (this module's own rule: an unlabelled
    ``MATCH (n) WHERE n.resolved_from = $id`` full-scans every label in the graph).
    """
    out: list[str] = []
    for label in ("Object", "Subject"):
        rows = graph.query(
            f"MATCH (d:{label}) WHERE d.resolved_from = $id RETURN d.id",
            params={"id": node_id}).result_set
        out.extend(str(r[0]) for r in rows if r and r[0] is not None)
    return out


def _make_merge_id(survivor_id: str, merged_id: str, merged_at: str) -> str:
    """Deterministic, timestamped unique identifier for one entity merge (#16644)."""
    digest = hashlib.sha256(
        f"{survivor_id}\x00{merged_id}\x00{merged_at}".encode()
    ).hexdigest()[:16]
    return f"em_{digest}"


def _encode_json_scalar(value: object) -> str:
    """Compact deterministic JSON scalar safe for FalkorDB node storage (#7369)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _never_merge_ids(raw: object) -> list[str]:
    """Normalise a stored ``never_merge_with`` id-list property."""
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return [text]
        raw = parsed if isinstance(parsed, list) else ([parsed] if parsed else [])
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if x is not None and str(x).strip()]
    s = str(raw).strip()
    return [s] if s else []


def _decode_merge_receipt(raw: object) -> dict | None:
    """Decode one merge provenance receipt from a compact JSON scalar or dict."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        return dict(raw) if raw.get("merge_id") else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except Exception:
            return None
        if isinstance(parsed, dict) and parsed.get("merge_id"):
            return parsed
    return None


def _decode_merge_history(raw: object) -> list[dict]:
    """Decode ``merge_history`` (list of provenance receipts) from JSON or list."""
    if raw is None:
        return []
    parsed: object = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return []
    if not isinstance(parsed, list):
        return []
    out: list[dict] = []
    for item in parsed:
        rec = _decode_merge_receipt(item)
        if rec is not None:
            out.append(rec)
    return out


def _extract_peer_address(
    peer_labels: object,
    peer_id: object,
    peer_event_id: object,
    peer_url: object,
) -> tuple[str, str, str] | None:
    """Resolve one canonical ``(label, id_prop, id_val)`` for an incident peer."""
    labels = {str(lbl) for lbl in (peer_labels or ()) if lbl}
    for label in _PEER_LABEL_PREFERENCE:
        if label not in labels:
            continue
        candidates = _PEER_ADDRESS_PROPS.get(label, ("id",))
        values = {"id": peer_id, "eventId": peer_event_id, "url": peer_url}
        for prop in candidates:
            val = values.get(prop)
            if isinstance(val, str) and val.strip():
                return (label, prop, val)
    return None


def _sanitize_edge_props(raw_props: object) -> dict:
    """Retain FalkorDB-persistable edge properties in deterministic key order."""
    if not isinstance(raw_props, dict) or not raw_props:
        return {}
    from .projection.entities import _is_persistable_prop_value

    return {
        str(k): v
        for k, v in sorted(raw_props.items())
        if isinstance(k, str) and k and v is not None
        and _is_persistable_prop_value(v)
    }


def _collect_candidate_incident_edges(
    graph,
    label: str,
    candidate_id: str,
    survivor_id: str,
) -> list[dict]:
    """Snapshot every addressable incident edge of ``candidate_id`` before merge.

    Excludes 1-to-1 ontology kind edges (``HAS_KIND`` / ``HAS_GENRE``) and any
    edge whose peer is ``candidate_id`` or ``survivor_id`` (never minting a
    self-edge). For each edge, records ``created_on_survivor`` (whether
    ``survivor_id`` did NOT already carry the identical ``(direction, rel_type,
    peer)`` edge) so reversal never deletes an edge that originally belonged to
    ``survivor_id``.
    """
    if label not in ENTITY_LABELS:
        raise ValueError(
            f"entity resolution covers {ENTITY_LABELS}, got {label!r}")
    from .security import validate_rel_type

    out_rows = graph.ro_query(
        f"MATCH (c:{label} {{id:$cid}})-[r]->(peer) "
        "RETURN type(r), properties(r), labels(peer), peer.id, peer.eventId, peer.url",
        params={"cid": candidate_id},
    ).result_set
    in_rows = graph.ro_query(
        f"MATCH (peer)-[r]->(c:{label} {{id:$cid}}) "
        "RETURN type(r), properties(r), labels(peer), peer.id, peer.eventId, peer.url",
        params={"cid": candidate_id},
    ).result_set

    collected: list[dict] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    for direction, rows in (("out", out_rows), ("in", in_rows)):
        for row in rows:
            rel_type, raw_props, peer_labels, peer_id, peer_event_id, peer_url = row[:6]
            if not isinstance(rel_type, str) or not rel_type:
                continue
            if rel_type in _MERGE_SKIP_REPOINT_RELS:
                continue
            try:
                validate_rel_type(rel_type)
            except ValueError:
                continue
            addr = _extract_peer_address(
                peer_labels, peer_id, peer_event_id, peer_url)
            if addr is None:
                continue
            peer_label, peer_id_prop, peer_val = addr
            if peer_val in (candidate_id, survivor_id):
                continue
            dedupe_key = (direction, rel_type, peer_label, peer_id_prop, peer_val)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            if direction == "out":
                exists_rows = graph.ro_query(
                    f"MATCH (s:{label} {{id:$sid}})-[r:{rel_type}]->"
                    f"(p:{peer_label} {{{peer_id_prop}:$pid}}) RETURN count(r)",
                    params={"sid": survivor_id, "pid": peer_val},
                ).result_set
            else:
                exists_rows = graph.ro_query(
                    f"MATCH (p:{peer_label} {{{peer_id_prop}:$pid}})-[r:{rel_type}]->"
                    f"(s:{label} {{id:$sid}}) RETURN count(r)",
                    params={"sid": survivor_id, "pid": peer_val},
                ).result_set
            survivor_already_has = bool(
                exists_rows and exists_rows[0] and int(exists_rows[0][0] or 0) > 0
            )
            collected.append({
                "direction": direction,
                "rel_type": rel_type,
                "peer_id": peer_val,
                "peer_label": peer_label,
                "peer_id_prop": peer_id_prop,
                "edge_props": _sanitize_edge_props(raw_props),
                "created_on_survivor": not survivor_already_has,
            })
    collected.sort(
        key=lambda e: (e["direction"], e["rel_type"], e["peer_label"], e["peer_id"])
    )
    return collected


def _repoint_entity_edges(
    graph,
    label: str,
    from_id: str,
    to_id: str,
    repointed_edges: list[dict],
    *,
    reverse: bool = False,
) -> int:
    """Move or restore recorded incident edges between ``from_id`` and ``to_id``.

    Shared by live merge/unmerge and journal replay (``EntityMerged`` /
    ``EntityMergeReversed``) so live state and ``rebuild_all`` stay identical.

    * ``reverse=False`` (merge): delete the edge on ``from_id`` (``merged_id``),
      and MERGE it onto ``to_id`` (``survivor_id``) when ``created_on_survivor``
      is True.
    * ``reverse=True`` (unmerge): delete the edge on ``from_id`` (``survivor_id``)
      ONLY when ``created_on_survivor`` is True (preserving edges ``survivor_id``
      already owned pre-merge), and MERGE it back onto ``to_id`` (``merged_id``)
      with its recorded ``edge_props``.
    """
    from .projection import _canonical_entity_label
    from .security import validate_rel_type

    # Validate the same plain strings that both Cypher statements interpolate.
    label = _canonical_entity_label(label)
    if label not in ENTITY_LABELS or not repointed_edges:
        return 0

    moved = 0
    for entry in repointed_edges:
        if not isinstance(entry, dict):
            continue
        direction = entry.get("direction")
        rel_type = entry.get("rel_type")
        peer_id = entry.get("peer_id")
        peer_label = entry.get("peer_label")
        peer_id_prop = entry.get("peer_id_prop")
        if peer_id_prop is None:
            peer_id_prop = "id"
        if (direction not in ("in", "out")
                or not isinstance(rel_type, str)
                or not isinstance(peer_id, str) or not peer_id
                or not isinstance(peer_label, str)
                or not isinstance(peer_id_prop, str)):
            continue
        rel_type = str.__str__(rel_type)
        peer_label = str.__str__(peer_label)
        peer_id_prop = str.__str__(peer_id_prop) or "id"
        if (peer_label not in _PEER_LABEL_PREFERENCE
                or peer_id_prop not in _VALID_PEER_ID_PROPS):
            continue
        try:
            validate_rel_type(rel_type)
        except ValueError:
            continue
        created_on_survivor = bool(entry.get("created_on_survivor", True))
        edge_props = _sanitize_edge_props(entry.get("edge_props"))
        should_delete_from = (not reverse) or created_on_survivor
        should_create_to = reverse or created_on_survivor

        if should_delete_from:
            del_cypher = (
                f"MATCH (a:{label} {{id:$aid}})-[r:{rel_type}]->"
                f"(p:{peer_label} {{{peer_id_prop}:$pid}}) DELETE r"
                if direction == "out"
                else f"MATCH (p:{peer_label} {{{peer_id_prop}:$pid}})-[r:{rel_type}]->"
                f"(a:{label} {{id:$aid}}) DELETE r"
            )
            methodcaller("query", del_cypher, params={"aid": from_id, "pid": peer_id})(
                graph
            )

        if should_create_to:
            params: dict = {"aid": to_id, "pid": peer_id}
            on_create = ""
            if edge_props:
                on_create = " ON CREATE SET r += $props"
                params["props"] = edge_props
            create_cypher = (
                f"MATCH (a:{label} {{id:$aid}}), "
                f"(p:{peer_label} {{{peer_id_prop}:$pid}}) "
                f"MERGE (a)-[r:{rel_type}]->(p){on_create}"
                if direction == "out"
                else f"MATCH (p:{peer_label} {{{peer_id_prop}:$pid}}), "
                f"(a:{label} {{id:$aid}}) "
                f"MERGE (p)-[r:{rel_type}]->(a){on_create}"
            )
            methodcaller("query", create_cypher, params=params)(graph)
        moved += 1
    return moved


def merge_receipt_is_anchored(graph, receipt: dict) -> bool:
    """True when ``receipt`` is recorded on the merged node or survivor history.

    A ``merge_receipt`` is an ordinary writable property; a receipt found by a
    graph-wide ``merge_id`` scan is only trustworthy when the merged entity's
    own receipt or the survivor's merge_history carries the same merge_id and
    merged_id (#17488).
    """
    rec_merge_id = str(receipt.get("merge_id") or "")
    rec_merged_id = str(receipt.get("merged_id") or "")
    rec_survivor_id = str(receipt.get("survivor_id") or "")
    if not rec_merge_id or not rec_merged_id:
        return False
    row = _identity_row(
        graph, rec_merged_id, "m",
        "RETURN m.merge_receipt, m.resolved_from")
    if row is None:
        return False
    own = _decode_merge_receipt(row[0])
    if (own is not None
            and str(own.get("merge_id")) == rec_merge_id
            and str(own.get("merged_id")) == rec_merged_id
            and str(own.get("survivor_id")) == rec_survivor_id):
        return True
    actual_survivor = str(row[1] or "")
    if actual_survivor and rec_survivor_id and actual_survivor != rec_survivor_id:
        return False
    for sid in {actual_survivor, rec_survivor_id}:
        if not sid:
            continue
        s_row = _identity_row(graph, sid, "s", "RETURN s.merge_history")
        if s_row is None:
            continue
        for item in _decode_merge_history(s_row[0]):
            if (str(item.get("merge_id")) == rec_merge_id
                    and str(item.get("merged_id")) == rec_merged_id
                    and str(item.get("survivor_id")) == rec_survivor_id):
                return True
    return False


def get_merge_receipt(
    graph,
    *,
    merged_id: str | None = None,
    merge_id: str | None = None,
    visible_ids: object = None,
    _unfiltered: bool = False,
) -> dict | None:
    """Look up a recorded merge provenance receipt by ``merged_id`` and/or ``merge_id``.

    ``_unfiltered`` is internal mutation-only: a caller must authorize through the
    scoped read first (``reverse_entity_merge`` does) before loading the raw
    receipt to reverse it faithfully.
    """
    vis = None if _unfiltered else _resolve_entity_visibility(visible_ids)

    def _visible(rec: dict | None) -> dict | None:
        if rec is None:
            return None
        if vis is None:
            return rec
        if not receipt_visible(rec, vis):
            return None
        alias_records: list[dict] = []
        ext_records: list[dict] = []
        for role, rid in (
            ("s", rec.get("survivor_id")), ("c", rec.get("merged_id")),
        ):
            if not isinstance(rid, str) or not rid:
                continue
            if not _entity_visible(rid, vis):
                continue
            try:
                prow = _identity_row(
                    graph, rid, role,
                    f"RETURN {role}.aliasSources, {role}.externalIdSources")
            except Exception:
                prow = None
            if prow is None:
                continue
            for a_rec in parse_alias_sources(prow[0]):
                alias_records = merge_alias_source_map(
                    alias_records, {a_rec["alias"]: a_rec.get("sources") or []})
            for e_rec in parse_external_id_sources(prow[1]):
                ext_records = merge_external_id_source_map(
                    ext_records,
                    {(e_rec["provider"], e_rec["id"]):
                     e_rec.get("sources") or []})
        return filter_scoped_merge_receipt(
            rec, vis,
            alias_sources=encode_alias_sources(alias_records) if alias_records else None,
            external_id_sources=(
                encode_external_id_sources(ext_records) if ext_records else None),
        )

    if merged_id is not None:
        if vis is not None and not _entity_visible(str(merged_id), vis):
            return None
        row = _identity_row(
            graph, str(merged_id), "m",
            "RETURN m.merge_receipt, m.resolved_from")
        if row is None:
            return None
        receipt = _decode_merge_receipt(row[0])
        if receipt is not None and (
            str(receipt.get("merged_id")) == str(merged_id)
            and (merge_id is None or receipt.get("merge_id") == merge_id)
        ):
            return _visible(receipt)
        resolved_from = row[1]
        if resolved_from:
            if vis is not None and not _entity_visible(str(resolved_from), vis):
                return None
            s_row = _identity_row(
                graph, str(resolved_from), "s", "RETURN s.merge_history")
            if s_row is not None:
                for item in reversed(_decode_merge_history(s_row[0])):
                    if str(item.get("merged_id")) != str(merged_id):
                        continue
                    if merge_id is None or item.get("merge_id") == merge_id:
                        return _visible(item)
        if merge_id is None:
            return None

    if merge_id is not None:
        for label in ENTITY_LABELS:
            rows = graph.ro_query(
                f"MATCH (n:{label}) "
                "WHERE n.merge_receipt IS NOT NULL OR n.merge_history IS NOT NULL "
                "RETURN coalesce(n.id, n.eventId, n.url), "
                "n.merge_receipt, n.merge_history",
            ).result_set
            for node_id, raw_rec, raw_hist in rows:
                rec = _decode_merge_receipt(raw_rec)
                if (rec is not None and rec.get("merge_id") == merge_id
                        and str(node_id) == str(rec.get("merged_id"))
                        and (merged_id is None
                             or str(rec.get("merged_id")) == str(merged_id))
                        and merge_receipt_is_anchored(graph, rec)):
                    return _visible(rec)
                for item in reversed(_decode_merge_history(raw_hist)):
                    if (item.get("merge_id") == merge_id
                            and str(node_id) == str(item.get("survivor_id"))
                            and (merged_id is None
                                 or str(item.get("merged_id")) == str(merged_id))
                            and merge_receipt_is_anchored(graph, item)):
                        return _visible(item)
    return None


def _internal_entity_update(sdk, entity_id: str, **props) -> dict:
    """Internal graph-maintenance write that may target a hidden entity."""
    with internal_entity_write_scope():
        return sdk.update_knowledge(entity_id, **props)


def _write_merge_provenance(sdk, entity_id: str, **props) -> dict:
    """Write server-managed merge_receipt/merge_history through the internal door."""
    with internal_entity_write_scope(), internal_entity_provenance_write_scope():
        writer = getattr(sdk, "_update_merge_provenance", None)
        if writer is not None:
            return writer(entity_id, **props)
        return sdk.update_knowledge(entity_id, **props)


def _active_guard_contributions(graph, survivor_id: str, *, exclude: str = "") -> tuple[set[str], set[str]]:
    """Read active contributors from their own receipts, even past the history cap.

    A partner can be required by multiple merges. Track separately whether
    the survivor already owned that guard independently of the merges.
    """
    required: set[str] = set()
    transferred: set[str] = set()
    for label in ("Object", "Subject"):
        rows = graph.ro_query(
            f"MATCH (m:{label}) WHERE m.resolved_from = $sid "
            "AND m.merge_receipt IS NOT NULL RETURN m.id, m.merge_receipt",
            params={"sid": survivor_id},
        ).result_set
        for mid, raw in rows:
            rec = _decode_merge_receipt(raw)
            if (not rec or rec.get("reversed") or rec.get("merge_id") == exclude
                    or rec.get("merged_id") != mid or rec.get("survivor_id") != survivor_id):
                continue
            transferred.update(rec.get("propagated_guard_ids") or [])
            required.update(entry["id"] for entry in rec.get("guard_partner_prior") or [])
    return required | transferred, transferred


def apply_entity_merge(sdk, candidate_id: str, survivor_id: str, *,
                       method: str, similarity: float,
                       filter_generic: bool = False,
                       hold_item_id: str | None = None,
                       accepted_kind: str | None = None) -> dict:
    """Fold ``candidate_id`` onto ``survivor_id`` WITHOUT deleting either node.

    The merge is recorded, not performed destructively (#2730 §6.7.3 — "record
    the alias, do not collapse it"; #783's J-2 edge case: never a destructive
    merge), and tagged with a reversible provenance receipt (#16644):

    * the SURVIVOR gains the candidate's folded name in ``aliases`` (the folded
      spelling ``entity_identity._NAME_PROPERTIES`` already treats as addressable),
      the union of ``externalIds`` (#16632), the candidate's repointed incident
      edges, and an entry in ``merge_history``;
    * the CANDIDATE is stamped ``resolved_from``/``dedup_reviewed='merge'`` and
      ``merge_receipt`` so it leaves the queue and keeps full reversal provenance;
    * an ``EntityMerged`` journal event carries the provenance receipt so both
      the merge and a subsequent ``reverse_entity_merge`` replay identically
      across ``rebuild_all``.

    ⛔ **Node property writes go through ``update_knowledge``, not raw ``SET``.**
    That is the path that journals an ``EntityMutated`` record with the applied
    map as ``state`` (``_journal_entity_mutation``), so ``derived == replay(journal)``
    holds for the merge: a rebuild restores the alias, ``externalIds``,
    resolution pointer, and merge provenance receipt instead of silently dropping
    them. A bare property write here would be the #7951 class (live-only state a
    rebuild loses).
    """
    if candidate_id == survivor_id:
        raise ValueError("a merge needs two distinct entities")
    graph = sdk._get_proj().g
    _vis = _resolve_entity_visibility()
    _orig_survivor_id = survivor_id
    _orig_candidate_id = candidate_id
    if _vis is not None and (
        not _entity_visible(str(_orig_survivor_id), _vis)
        or not _entity_visible(str(_orig_candidate_id), _vis)
    ):
        raise ValueError(f"No entity {candidate_id!r}")
    # #12296 (M-4's positive half): a merge must not CREATE a chain. Detected by
    # hopping the survivor to its fixpoint BEFORE any write, so the redirect this
    # function records always points at an entity that is not itself retired.
    try:
        survivor_id, survivor_hops = _survivor_fixpoint(graph, survivor_id)
        candidate_fixpoint, candidate_hops = _survivor_fixpoint(
            graph, candidate_id)
    except EntityScanUnavailable:
        if _vis is not None:
            raise ValueError(f"No entity {candidate_id!r}") from None
        raise
    # The CANDIDATE side of the same invariant (see the docstring): merging a node
    # that is already retired would write `fixpoint -> survivor` on top of the
    # existing hop. The fixpoint is the entity; the caller's id is stale.
    # #17495: the visibility guard checks the FINAL resolved endpoints before any
    # error text names a fixpoint, so a hidden carrier/survivor id never leaks.
    if _vis is not None and not all(
        _entity_visible(str(x), _vis)
        for x in (_orig_survivor_id, _orig_candidate_id,
                  survivor_id, candidate_fixpoint)
    ):
        raise ValueError(f"No entity {candidate_id!r}")
    if str(candidate_id) == str(survivor_id):
        raise ValueError(
            "a merge needs two distinct entities — the requested survivor was "
            f"itself retired and resolves onto the candidate {survivor_id!r}")
    if candidate_hops or str(candidate_fixpoint) != str(candidate_id):
        raise ValueError(
            f"a merge needs a LIVE candidate — {candidate_id!r} was already "
            f"retired and resolves onto {candidate_fixpoint!r}")
    # LABEL-SCOPED probes, never `MATCH (n) WHERE n.id = $id` (this module's own
    # rule — an unlabelled id probe full-scans every label in the graph, and
    # `id` is a natural key on exactly two of them).
    survivor_label = _entity_label(graph, survivor_id)
    survivor = _identity_row(
        graph, survivor_id, "s",
        "RETURN s.name, coalesce(s.aliases, []), s.canonical_name, "
        "s.externalIds, s.merge_history, s.aliasSources, s.externalIdSources, "
        "s.never_merge_with, s.acceptedMentionKinds")
    if survivor is None or survivor_label is None:
        raise ValueError(f"No entity {survivor_id!r}")
    survivor_name, aliases, survivor_canonical = survivor[:3]
    survivor_external_ids_raw = survivor[3] if len(survivor) > 3 else None
    survivor_merge_history_raw = survivor[4] if len(survivor) > 4 else None
    survivor_alias_sources_raw = survivor[5] if len(survivor) > 5 else None
    survivor_external_sources_raw = survivor[6] if len(survivor) > 6 else None
    survivor_never_merge = survivor[7] if len(survivor) > 7 else None
    survivor_accepted_raw = survivor[8] if len(survivor) > 8 else None
    # `aliases` is an undeclared-but-writable property, so a caller may have
    # stored a bare string (`update_entity(id, aliases="foo")` is reachable).
    # Iterating it would then manufacture one "alias" PER CHARACTER — silently
    # dropping the real one and writing junk keys onto the survivor.
    if isinstance(aliases, str):
        aliases = [aliases]
    elif not isinstance(aliases, (list, tuple)):
        aliases = []
    candidate_label = _entity_label(graph, candidate_id)
    candidate = _identity_row(
        graph, candidate_id, "c",
        "RETURN c.name, c.canonical_name, c.aliases, c.externalIds, c.status, "
        "c.aliasSources, c.externalIdSources, "
        "c.never_merge_with, c.acceptedMentionKinds")
    if candidate is None or candidate_label is None:
        raise ValueError(f"No entity {candidate_id!r}")
    candidate_name, candidate_canonical, candidate_aliases = candidate[:3]
    candidate_external_ids_raw = candidate[3] if len(candidate) > 3 else None
    candidate_status = candidate[4] if len(candidate) > 4 else None
    candidate_alias_sources_raw = candidate[5] if len(candidate) > 5 else None
    candidate_external_sources_raw = candidate[6] if len(candidate) > 6 else None
    candidate_never_merge = candidate[7] if len(candidate) > 7 else None
    candidate_accepted_raw = candidate[8] if len(candidate) > 8 else None
    # #17488: the explicit symmetric never-merge guard (Keep Separate / Unmerge)
    # is a reviewer's decision — merge EXECUTION must refuse the pair too, not
    # only the candidate-proposal surfaces.
    if (str(candidate_id) in _never_merge_ids(survivor_never_merge)
            or str(survivor_id) in _never_merge_ids(candidate_never_merge)):
        raise ValueError(
            f"never-merge guard refuses merging {candidate_id!r} into "
            f"{survivor_id!r} — a reviewer recorded these as distinct "
            "(Keep Separate / Unmerge)")
    folded = _stored_or_name_fold(candidate_name, candidate_canonical)
    # The candidate's own aliases travel with it: a group that already folded
    # `the team` into THIS node keeps that spelling after the node itself is
    # folded, so `entity_verdict`'s alias escape (and the by-name resolver's
    # `$k IN n.aliases`) still answers for it.
    if isinstance(candidate_aliases, str):
        candidate_aliases = [candidate_aliases]
    elif not isinstance(candidate_aliases, (list, tuple, set)):
        candidate_aliases = []
    # ⛔ ONE alias policy (#15708): the union, the caps and the admission rule all
    # come from `alias_policy`, the same module the extraction-time capture path
    # uses — so a spelling this merge records and a spelling capture records are
    # judged by ONE rule, not two.
    #
    # `filter_generic=False` by DEFAULT and that is deliberate: this function only
    # runs for a CONFIRMED merge (a reviewer-approved pair, or a user-forced
    # `target_id`), and the owner ruling on #14910 is that the wording a user
    # merged away is preserved. Refusing `"the team"` here would delete the alias
    # `#12296`'s alias escape depends on. The generic-description rule governs
    # AUTOMATIC capture-time aliasing, where no human asserted an equivalence.
    #
    # ⛔ THE SURVIVOR'S STORED ALIASES ARE NEVER RE-JUDGED (#15708 review, P0).
    # `union_entity_aliases` normalises BOTH sides, so a `filter_generic=True`
    # here would run the capture-time admission rule over aliases the tree has
    # ALREADY accepted — measured: a survivor carrying `aliases=["the team"]`
    # (written by an earlier merge, and exactly what `#12296`'s alias escape
    # reads) lost it on the next queued merge, with no warning and no record.
    # Stored state is preserved; only genuinely NEW spellings are admitted under
    # the caller's rule.
    from .alias_policy import (
        MAX_ENTITY_ALIASES,
        entity_alias_key,
        union_entity_aliases,
    )

    # ⛔ FILTER THE INCOMING SIDE ON ITS OWN, THEN UNION — never hand the stored
    # side back to `union_entity_aliases` with a filter turned on. That function
    # normalises BOTH of its arguments, so the earlier two-call shape (union the
    # survivor in, then union the candidate in "with the caller's rule") re-judged
    # the survivor's stored aliases anyway and the invariant held only because
    # every caller happened to pass `False` — a latent P0 for the next caller.
    # Now the rule can only ever see the candidate's spellings.
    pre_aliases = union_entity_aliases(
        list(aliases or []),
        [],
        canonical_name=survivor_name,
        filter_generic=False)
    incoming_admitted = union_entity_aliases(
        [],
        list(candidate_aliases or []),
        canonical_name=survivor_name,
        filter_generic=filter_generic)
    alias_list = union_entity_aliases(
        pre_aliases,
        incoming_admitted,
        canonical_name=survivor_name,
        filter_generic=False)
    # ⛔ The CANDIDATE's fold is unioned UNCONDITIONALLY — including when it equals
    # the survivor's own spelling. A merge of two same-fold rows legitimately
    # leaves the survivor's own fold in `aliases[]`, and `#12296` pins that as a
    # REVIEWER'S RECORD the readers narrow (`mention_is_own_name`), never a value
    # the writer drops. So the canonical-name exclusion applies to the CALLER's
    # aliases only, and the fold is added after it — under the same cap, but with
    # a slot RESERVED for it (see the block below: it is the contract spelling).
    if hold_item_id:
        # Clarify accepts the literal mention. A same-name kind decision
        # adds only the preference, never an alias of the canonical name.
        alias_list = union_entity_aliases(
            alias_list, [candidate_name], canonical_name=survivor_name,
            filter_generic=False)
    elif folded:
        # ⛔ THE FOLD OWNS A SLOT AT THE CAP (#15708 review P2-D). `alias_list` is
        # already capped at `MAX_ENTITY_ALIASES` by every union above, and its
        # rule is "existing spellings first" — so on a survivor already holding
        # 16 aliases the fold landed at position 17 and was cut, and the survivor
        # gained NEITHER the candidate's aliases NOR its folded name. The fold is
        # the `#12296` CONTRACT spelling (it is what makes a later write of the
        # variant resolve instead of minting a twin), so it outranks a 16th stored
        # variant: reserve one slot for it, exactly when it is not already there.
        if (len(alias_list) >= MAX_ENTITY_ALIASES
                and entity_alias_key(folded)
                not in {entity_alias_key(a) for a in alias_list}):
            alias_list = alias_list[:MAX_ENTITY_ALIASES - 1]
        alias_list = union_entity_aliases(
            alias_list, [folded], filter_generic=False)

    # #16644: capture exact delta contributed exclusively by `candidate_id` so
    # reversal removes ONLY these additions and never touches pre-merge or
    # independently acquired survivor state.
    pre_alias_keys = {entity_alias_key(a) for a in pre_aliases}
    added_aliases = [
        a for a in alias_list if entity_alias_key(a) not in pre_alias_keys
    ]
    survivor_ext_before = _decode_external_ids(survivor_external_ids_raw)
    survivor_ext_keys = {
        (rec["provider"].strip().lower(), rec["id"].strip())
        for rec in survivor_ext_before
        if rec.get("provider") and rec.get("id")
    }
    merged_external_ids = _union_external_ids(
        survivor_external_ids_raw, candidate_external_ids_raw)
    added_external_ids = [
        dict(rec)
        for rec in merged_external_ids
        if (rec["provider"].strip().lower(), rec["id"].strip())
        not in survivor_ext_keys
    ]
    # #17495: tag every alias / external id contributed by this merge with the
    # source identities that anchor the contributing entities, so a restricted
    # caller reading the shared survivor sees only entries backed by sources
    # they can also read. Unreadable provenance yields no sources -> the entry
    # fails closed under an active scope.
    survivor_scope_ids = collect_entity_scope_ids(
        graph, label=survivor_label, node_id=survivor_id)
    candidate_scope_ids = collect_entity_scope_ids(
        graph, label=candidate_label, node_id=candidate_id)
    _existing_alias_sources = alias_source_map(survivor_alias_sources_raw)
    _existing_ext_sources = external_id_source_map(survivor_external_sources_raw)
    _candidate_alias_sources = alias_source_map(candidate_alias_sources_raw)
    _candidate_ext_sources = external_id_source_map(candidate_external_sources_raw)
    alias_updates: dict[str, list[str]] = {}
    # Only genuinely NEW merge contributions get the contributing scope. Entries
    # that already existed on either side without provenance must keep that
    # absence (fail-closed withholding), never inherit a visible scope (#17495).
    _candidate_alias_keys = {
        alias_key(a) for a in candidate_aliases
        if isinstance(a, str) and a
    }
    for alias in added_aliases:
        _ak = alias_key(alias)
        if (_ak in _existing_alias_sources or _ak in _candidate_alias_sources
                or _ak in pre_alias_keys):
            continue
        if _ak in _candidate_alias_keys:
            continue
        alias_updates[alias] = candidate_scope_ids
    ext_updates: dict[tuple[str, str], list[str]] = {}
    _candidate_ext_keys = {
        (str(r.get("provider")).strip().lower(), str(r.get("id")).strip())
        for r in _decode_external_ids(candidate_external_ids_raw)
        if isinstance(r, dict) and r.get("provider") and r.get("id")
    }
    for rec in added_external_ids:
        _provider, _ext_id = rec.get("provider"), rec.get("id")
        if not isinstance(_provider, str) or not isinstance(_ext_id, str):
            continue
        _ek = (_provider.strip().lower(), _ext_id.strip())
        if (_ek in survivor_ext_keys or _ek in _candidate_ext_sources
                or _ek in _candidate_ext_keys):
            continue
        ext_updates[(_provider, _ext_id)] = candidate_scope_ids
    survivor_alias_sources = merge_alias_source_map(
        survivor_alias_sources_raw, alias_updates)
    # Carry candidate-entry provenance for entries the candidate contributes.
    _kept_alias_keys = {alias_key(a) for a in alias_list if isinstance(a, str)}
    for rec in parse_alias_sources(candidate_alias_sources_raw):
        _ak = alias_key(rec.get("alias"))
        if (_ak in _kept_alias_keys and _ak not in _existing_alias_sources
                and _ak not in pre_alias_keys):
            survivor_alias_sources = merge_alias_source_map(
                survivor_alias_sources, {rec["alias"]: rec["sources"]})
    survivor_external_sources = merge_external_id_source_map(
        survivor_external_sources_raw, ext_updates)
    _existing_ext_records = {
        (str(r.get("provider")).strip().lower(), str(r.get("id")).strip())
        for r in survivor_external_sources
    }
    for rec in parse_external_id_sources(candidate_external_sources_raw):
        _rk = (str(rec.get("provider")).strip().lower(), str(rec.get("id")).strip())
        if (_rk not in _existing_ext_records
                and _rk not in survivor_ext_keys):
            survivor_external_sources = merge_external_id_source_map(
                survivor_external_sources, {(rec["provider"], rec["id"]): rec["sources"]})
    repointed_edges = (
        _collect_candidate_incident_edges(
            graph, candidate_label, candidate_id, survivor_id)
        if candidate_label == survivor_label
        else []
    )
    from .live import ending_axes

    prior_merged_status = (
        str(candidate_status)
        if candidate_status
        and not ending_axes(str(candidate_status))
        else "live"
    )
    # Reviewer spelling preferences and never-merge guards travel with the
    # candidate onto the live survivor so neither is silently dropped (#17488).
    survivor_accepted_before = _never_merge_ids(survivor_accepted_raw)
    merged_accepted = list(dict.fromkeys([
        *survivor_accepted_before,
        *_never_merge_ids(candidate_accepted_raw),
        *([accepted_kind] if accepted_kind else []),
    ]))
    added_accepted_mentions = [
        key for key in merged_accepted
        if key not in set(survivor_accepted_before)
    ]
    survivor_guards_before = [
        gid for gid in _never_merge_ids(survivor_never_merge)
        if gid not in (str(survivor_id), str(candidate_id))
    ]
    candidate_guards = [
        gid for gid in _never_merge_ids(candidate_never_merge)
        if gid not in (str(survivor_id), str(candidate_id))
    ]
    # Each contributor inherits responsibility for a transferred guard.
    # Otherwise only the first receipt could ever remove it.
    inherited = set()
    if set(candidate_guards).intersection(survivor_guards_before):
        _, inherited = _active_guard_contributions(graph, survivor_id)
    propagated_guard_ids = [
        gid for gid in candidate_guards
        if gid not in survivor_guards_before or gid in inherited
    ]
    merged_guard_ids = list(dict.fromkeys([
        *survivor_guards_before, *candidate_guards,
    ]))
    guard_partner_prior: list[dict] = []
    for gid in candidate_guards:
        glabel = _entity_label(graph, gid)
        if glabel is None:
            continue
        grow = _identity_row(
            graph, gid, "g", "RETURN g.never_merge_with")
        if grow is None:
            continue
        guard_partner_prior.append({
            "id": gid,
            "prior_never_merge_with": _never_merge_ids(grow[0] if grow else None),
        })
    dependents = _dependents_of(graph, candidate_id)
    merged_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    merge_id = _make_merge_id(survivor_id, candidate_id, merged_at)
    receipt = {
        "merge_id": merge_id,
        "survivor_id": survivor_id,
        "merged_id": candidate_id,
        "merged_label": candidate_label,
        "merged_at": merged_at,
        "method": method,
        "similarity": round(float(similarity), 4),
        "added_aliases": added_aliases,
        "added_external_ids": added_external_ids,
        "added_accepted_mentions": added_accepted_mentions,
        "prior_survivor_never_merge": survivor_guards_before,
        "propagated_guard_ids": propagated_guard_ids,
        "guard_partner_prior": guard_partner_prior,
        "repointed_edges": repointed_edges,
        "prior_merged_status": prior_merged_status,
        "repointed_dependents": list(dependents),
        "sourceScope": sorted(set(candidate_scope_ids) | set(survivor_scope_ids)),
        "reversed": False,
    }
    if hold_item_id:
        receipt["hold_item_id"] = hold_item_id
    history = _decode_merge_history(survivor_merge_history_raw)
    history.append(receipt)
    if len(history) > _MAX_MERGE_HISTORY:
        history = history[-_MAX_MERGE_HISTORY:]

    # The survivor's folded key is only FILLED or REPAIRED when stale: a caller
    # may have supplied its own `canonical_name` (`_with_folded_entity_name`
    # setdefaults), and a merge has no business overwriting that. But a key left
    # by the pre-#17487 lossy fold (`C++` stored as `c`) is not a caller
    # spelling — repair it so the collision is not preserved forever (#17487).
    if not survivor_canonical or _is_stale_canonical_name(
            survivor_name, survivor_canonical):
        _internal_entity_update(
            sdk, survivor_id,
            canonical_name=normalize_entity_name(survivor_name))
    survivor_props: dict = {
        "aliases": alias_list,
        _MERGE_HISTORY_PROP: _encode_json_scalar(history),
    }
    if survivor_alias_sources:
        survivor_props[ALIAS_SOURCE_PROP] = encode_alias_sources(survivor_alias_sources)
    if survivor_external_sources:
        survivor_props[EXTERNAL_ID_SOURCE_PROP] = encode_external_id_sources(
            survivor_external_sources)
    if merged_external_ids:
        survivor_props["externalIds"] = merged_external_ids
    if added_accepted_mentions:
        survivor_props["acceptedMentionKinds"] = merged_accepted
    if propagated_guard_ids:
        survivor_props["never_merge_with"] = merged_guard_ids
    _write_merge_provenance(sdk, survivor_id, **survivor_props)
    for entry in guard_partner_prior:
        gid = str(entry["id"])
        prior_guard = list(entry["prior_never_merge_with"])
        new_guard: list[str] = []
        for g in prior_guard:
            mapped = str(survivor_id) if g == str(candidate_id) else g
            if mapped not in new_guard:
                new_guard.append(mapped)
        if str(survivor_id) not in new_guard:
            new_guard.append(str(survivor_id))
        if new_guard != prior_guard:
            _internal_entity_update(sdk, gid, never_merge_with=new_guard)
    if repointed_edges:
        _repoint_entity_edges(
            graph, candidate_label, candidate_id, survivor_id,
            repointed_edges, reverse=False)
    # ⛔ The candidate's `canonical_name` is only FILLED or REPAIRED when stale —
    # the same rule as the survivor arm above. A caller-supplied value is a real
    # addressable spelling (`_with_folded_entity_name` setdefaults, and
    # `find_live_holder` states that "the candidate keeps its own
    # canonical_name (its surface form is evidence)"); overwriting that with the
    # fold deletes a key `resolve_entity_id(name_props=...)` answered for, which
    # is exactly what a NON-destructive merge must not do. A stale pre-#17487 key
    # is not a caller spelling and IS rewritten (#17487).
    _candidate_props: dict = {
        "resolved_from": survivor_id,
        "dedup_reviewed": "merge",
        "reviewed": True,
        _MERGE_RECEIPT_PROP: _encode_json_scalar(receipt),
    }
    if not candidate_canonical or _is_stale_canonical_name(
            candidate_name, candidate_canonical):
        _candidate_props["canonical_name"] = folded
    # ⛔ Path-shortening runs BEFORE the candidate is retired, and the order is
    # load-bearing: `update_entity` is a heavy call (per-node sanitize + money/
    # value probes + its own reads), so a transient failure mid-loop is realistic.
    # Re-pointing FIRST leaves an intermediate that is harmless and idempotent on
    # a retry (dependents pointing at a live survivor); the reverse order leaves
    # the candidate already retired while its dependents still point at it — the
    # 2-hop chain this function exists to make impossible — and reports a landed
    # merge as failed. The wording is exact about what is guaranteed: no chain
    # THIS verb creates exceeds one hop (a pre-existing legacy chain is left to
    # the fold's bounded walk, which grades cannot-answer).
    for dependent_id in dependents:
        _internal_entity_update(sdk, dependent_id, resolved_from=survivor_id)
    _write_merge_provenance(sdk, candidate_id, **_candidate_props)
    if hasattr(sdk, "_emit_event"):
        sdk._emit_event("EntityMerged", id=merge_id, **receipt)
    out = {"survivor_id": survivor_id, "candidate_id": candidate_id,
           "merge_id": merge_id, "merge_receipt": receipt,
           "aliases": alias_list, "method": method,
           "similarity": round(float(similarity), 4)}
    if merged_external_ids:
        out["externalIds"] = merged_external_ids
    if repointed_edges:
        out["repointed_edges"] = len(repointed_edges)
    if survivor_hops:
        # Evidence, not a warning: the merge LANDED, on the entity the graph says
        # survives. A caller comparing this id with the one it passed can see the
        # redirect; nothing here is silent.
        out["survivor_hopped"] = True
    if dependents:
        # The group the candidate stood for moved with it. Reported for the same
        # reason: a reviewer who merged `N1` into `N2` should be able to see that
        # its earlier members now point at `N2`.
        out["dependents_repointed"] = len(dependents)
    if _vis is not None:
        _encoded_alias_sources = encode_alias_sources(survivor_alias_sources)
        _encoded_ext_sources = encode_external_id_sources(survivor_external_sources)
        probe = {
            **out,
            "aliases": list(alias_list),
            "externalIds": list(merged_external_ids or []),
            ALIAS_SOURCE_PROP: _encoded_alias_sources,
            EXTERNAL_ID_SOURCE_PROP: _encoded_ext_sources,
            _MERGE_RECEIPT_PROP: _encode_json_scalar(receipt),
        }
        filtered = filter_scoped_entity_payload(probe, visible_ids=_vis, entity=True)
        out["aliases"] = filtered.get("aliases", [])
        if "externalIds" in out:
            out["externalIds"] = filtered.get("externalIds", [])
            if not out["externalIds"]:
                out.pop("externalIds", None)
        _f_receipt = filter_scoped_merge_receipt(
            receipt, _vis, alias_sources=_encoded_alias_sources,
            external_id_sources=_encoded_ext_sources,
        )
        if _f_receipt is None:
            out.pop("merge_receipt", None)
        else:
            out["merge_receipt"] = _f_receipt
        if "repointed_edges" in out:
            _n_edges = len((_f_receipt or {}).get("repointed_edges") or [])
            if _n_edges:
                out["repointed_edges"] = _n_edges
            else:
                out.pop("repointed_edges", None)
        if "dependents_repointed" in out:
            _n_deps = len((_f_receipt or {}).get("repointed_dependents") or [])
            if _n_deps:
                out["dependents_repointed"] = _n_deps
            else:
                out.pop("dependents_repointed", None)
    return out


def reverse_entity_merge(
    sdk,
    merged_id: str | None = None,
    *,
    merge_id: str | None = None,
) -> dict:
    """Cleanly reverse a provenance-tagged entity merge (#16644).

    Fails closed (raises ``ValueError`` without mutating the graph) when:
    * neither ``merged_id`` nor ``merge_id`` is supplied;
    * no recorded merge provenance receipt exists for the target;
    * the merge was already reversed (safe/idempotent refusal);
    * the merged entity is no longer linked to the receipt's survivor, or the
      survivor node no longer exists.

    When valid, restores:
    1. ``survivor_id`` — removes ONLY ``added_aliases`` and
       ``added_external_ids`` contributed exclusively by ``merged_id`` (leaving
       pre-merge and independently acquired post-merge attributes untouched) and
       marks ``merge_id`` as reversed in ``merge_history``;
    2. Incident edges — deletes ONLY repointed copies created on ``survivor_id``
       (``created_on_survivor=True``) and restores all ``repointed_edges`` back
       onto ``merged_id`` with their recorded ``edge_props``;
    3. Dependents — restores any ``repointed_dependents`` still pointing at
       ``survivor_id`` back to ``merged_id``;
    4. ``merged_id`` — restores status to ``prior_merged_status`` (``"live"``),
       clears ``resolved_from`` / supersession / merge pointers, stamps
       ``dedup_reviewed='reject'`` + ``dedup_rejected_targets`` with
       ``survivor_id`` so ``entity_resolver`` does NOT immediately re-propose
       the undone pair, and marks ``merge_receipt`` reversed;
    5. Journal — emits ``EntityMergeReversed`` so ``rebuild_all`` replays both
       the original merge and its reversal identically.
    """
    if not merged_id and not merge_id:
        raise ValueError(
            "reverse_entity_merge requires merged_id or merge_id")
    graph = sdk._get_proj().g
    _vis = _resolve_entity_visibility()
    if _vis is not None and merged_id and not _entity_visible(str(merged_id), _vis):
        raise ValueError(
            f"No recorded merge provenance receipt found for entity {merged_id!r} — "
            "refusing to reverse merge without provenance")
    if _vis is None:
        receipt = get_merge_receipt(
            graph, merged_id=merged_id, merge_id=merge_id)
    else:
        # Authorize against the scoped receipt (endpoints + sourceScope must be
        # visible), then mutate from the RAW receipt: a filtered receipt has
        # hidden added_aliases / repointed edges stripped and would corrupt
        # reversal (#17495).
        _visible_receipt = get_merge_receipt(
            graph, merged_id=merged_id, merge_id=merge_id, visible_ids=_vis)
        if _visible_receipt is None:
            receipt = None
        else:
            receipt = get_merge_receipt(
                graph, merged_id=merged_id, merge_id=merge_id,
                _unfiltered=True)
    if receipt is None:
        target_desc = (
            f"merge_id={merge_id!r}" if merge_id and not merged_id
            else f"entity {merged_id!r}"
            + (f" (merge_id={merge_id!r})" if merge_id else "")
        )
        raise ValueError(
            f"No recorded merge provenance receipt found for {target_desc} — "
            "refusing to reverse merge without provenance")

    rec_merge_id = str(receipt["merge_id"])
    rec_survivor_id = str(receipt["survivor_id"])
    rec_merged_id = str(receipt["merged_id"])
    rec_label = str(receipt.get("merged_label") or "")
    if _vis is not None and (
        not _entity_visible(rec_survivor_id, _vis)
        or not _entity_visible(rec_merged_id, _vis)
    ):
        raise ValueError(
            f"No recorded merge provenance receipt found for {merged_id!r} — "
            "refusing to reverse merge without provenance")
    if merged_id is not None and str(merged_id) != rec_merged_id:
        raise ValueError(
            f"Merge receipt {rec_merge_id!r} belongs to merged entity "
            f"{rec_merged_id!r}, not {merged_id!r} — refusing to reverse"
        )
    if not merge_receipt_is_anchored(graph, receipt):
        raise ValueError(
            f"Merge receipt {rec_merge_id!r} is not recorded on merged entity "
            f"{rec_merged_id!r} or the survivor's merge_history — refusing "
            "to reverse unanchored receipt"
        )

    if receipt.get("reversed") is True:
        raise ValueError(
            f"Merge {rec_merge_id!r} ({rec_merged_id!r} -> {rec_survivor_id!r}) "
            "was already reversed — refusing duplicate reversal")

    merged_label = _entity_label(graph, rec_merged_id)
    if merged_label is None:
        raise ValueError(
            f"Merged entity {rec_merged_id!r} no longer exists — refusing to "
            f"reverse merge {rec_merge_id!r}")
    if rec_label and rec_label in ENTITY_LABELS and rec_label != merged_label:
        raise ValueError(
            f"Merged entity {rec_merged_id!r} label mismatch: receipt says "
            f"{rec_label!r}, graph holds {merged_label!r}")

    merged_row = _identity_row(
        graph, rec_merged_id, "m",
        "RETURN properties(m)")
    merged_props = dict(merged_row[0] or {}) if merged_row else {}
    survivor_label = _entity_label(graph, rec_survivor_id)
    survivor_row = _identity_row(
        graph, rec_survivor_id, "s",
        "RETURN s.name, coalesce(s.aliases, []), s.externalIds, s.merge_history, "
        "s.aliasSources, s.externalIdSources, "
        "s.never_merge_with, s.acceptedMentionKinds")
    if survivor_row is None or survivor_label is None:
        raise ValueError(
            f"Survivor entity {rec_survivor_id!r} no longer exists — refusing "
            f"to reverse merge {rec_merge_id!r}")

    (_survivor_name, survivor_aliases_raw, survivor_ext_raw, survivor_hist_raw,
     survivor_alias_sources_raw, survivor_ext_sources_raw) = (
        survivor_row[:6] if len(survivor_row) >= 6
        else (*survivor_row[:4], None, None)
    )
    survivor_accepted_raw = survivor_row[7] if len(survivor_row) > 7 else None
    history = _decode_merge_history(survivor_hist_raw)
    for item in history:
        if item.get("merge_id") == rec_merge_id and item.get("reversed") is True:
            raise ValueError(
                f"Merge {rec_merge_id!r} ({rec_merged_id!r} -> "
                f"{rec_survivor_id!r}) was already reversed — refusing "
                "duplicate reversal")

    actual_survivor = str(
        merged_props.get("resolved_from")
        or merged_props.get("mergedInto")
        or ""
    )
    if actual_survivor:
        if actual_survivor != rec_survivor_id:
            raise ValueError(
                f"Entity {rec_merged_id!r} is merged into a different "
                f"survivor than receipt {rec_survivor_id!r} — refusing to "
                f"reverse merge {rec_merge_id!r}")
        has_merge_link = True
    else:
        # Legacy merges without a resolved_from/mergedInto pointer must have a
        # matching survivor merge_history entry, not merely dedup_reviewed.
        has_merge_link = (
            merged_props.get("dedup_reviewed") == "merge"
            and any(
                str(item.get("merge_id")) == rec_merge_id
                and str(item.get("merged_id")) == rec_merged_id
                for item in history
            )
        )
    if not has_merge_link:
        raise ValueError(
            f"Entity {rec_merged_id!r} is no longer merged into "
            f"{rec_survivor_id!r} — refusing to reverse merge {rec_merge_id!r}")

    from .alias_policy import entity_alias_key

    # 1. Remove ONLY added_aliases and added_external_ids from survivor_id.
    if isinstance(survivor_aliases_raw, str):
        current_survivor_aliases = [survivor_aliases_raw]
    elif isinstance(survivor_aliases_raw, (list, tuple)):
        current_survivor_aliases = list(survivor_aliases_raw)
    else:
        current_survivor_aliases = []

    added_aliases = list(receipt.get("added_aliases") or [])
    added_alias_keys = {entity_alias_key(a) for a in added_aliases if a}
    remaining_aliases = [
        a for a in current_survivor_aliases
        if entity_alias_key(a) not in added_alias_keys
    ]
    removed_aliases = [
        a for a in current_survivor_aliases
        if entity_alias_key(a) in added_alias_keys
    ]

    added_external_ids = list(receipt.get("added_external_ids") or [])
    added_ext_keys = {
        (rec["provider"].strip().lower(), rec["id"].strip())
        for rec in added_external_ids
        if isinstance(rec, dict) and rec.get("provider") and rec.get("id")
    }
    current_survivor_ext = _decode_external_ids(survivor_ext_raw)
    remaining_ext = [
        rec for rec in current_survivor_ext
        if (rec["provider"].strip().lower(), rec["id"].strip())
        not in added_ext_keys
    ]
    removed_ext = [
        rec for rec in current_survivor_ext
        if (rec["provider"].strip().lower(), rec["id"].strip())
        in added_ext_keys
    ]

    reversed_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    updated_receipt = {**receipt, "reversed": True, "reversed_at": reversed_at}
    updated_history: list[dict] = []
    matched_hist = False
    for item in history:
        if item.get("merge_id") == rec_merge_id:
            updated_history.append({**item, "reversed": True, "reversed_at": reversed_at})
            matched_hist = True
        else:
            updated_history.append(item)
    if not matched_hist:
        updated_history.append(updated_receipt)
    if len(updated_history) > _MAX_MERGE_HISTORY:
        updated_history = updated_history[-_MAX_MERGE_HISTORY:]

    survivor_update: dict = {
        "aliases": remaining_aliases,
        _MERGE_HISTORY_PROP: _encode_json_scalar(updated_history),
    }
    if added_ext_keys:
        survivor_update["externalIds"] = remaining_ext if remaining_ext else None
    # #17495: drop provenance entries for the entries this reversal removed.
    if survivor_alias_sources_raw is not None:
        kept_alias_keys = {alias_key(a) for a in remaining_aliases}
        src_records = [
            rec for rec in merge_alias_source_map(survivor_alias_sources_raw, {})
            if alias_key(rec.get("alias")) in kept_alias_keys
        ]
        if src_records:
            survivor_update[ALIAS_SOURCE_PROP] = encode_alias_sources(src_records)
        else:
            survivor_update[ALIAS_SOURCE_PROP] = None
    if added_ext_keys and survivor_ext_sources_raw is not None:
        kept_ext_keys = {
            (str(r["provider"]).strip().lower(), str(r["id"]).strip())
            for r in remaining_ext if r.get("provider") and r.get("id")
        }
        src_records = [
            rec for rec in merge_external_id_source_map(survivor_ext_sources_raw, {})
            if (str(rec.get("provider")).strip().lower(),
                str(rec.get("id")).strip()) in kept_ext_keys
        ]
        if src_records:
            survivor_update[EXTERNAL_ID_SOURCE_PROP] = encode_external_id_sources(
                src_records)
        else:
            survivor_update[EXTERNAL_ID_SOURCE_PROP] = None
    added_accepted_mentions = list(
        receipt.get("added_accepted_mentions") or [])
    if added_accepted_mentions:
        removed_acc = set(str(a) for a in added_accepted_mentions)
        cur_acc = _never_merge_ids(survivor_accepted_raw)
        restored_acc = [a for a in cur_acc if a not in removed_acc]
        survivor_update["acceptedMentionKinds"] = restored_acc or None
    removable = set(receipt.get("propagated_guard_ids") or [])
    if receipt.get("guard_partner_prior"):
        required, _ = _active_guard_contributions(
            graph, rec_survivor_id, exclude=rec_merge_id)
        removable.difference_update(required)

    # All receipt/link checks have passed. Install the idempotent pair FIRST:
    # a failure on either endpoint leaves the merge active, so the same
    # merge_id can retry without replaying an edge move or a reversal.
    from .entity_hold import write_never_merge_guard

    guard = write_never_merge_guard(
        sdk, rec_survivor_id, rec_merged_id, reason="unmerge")
    if removable:
        guards = guard["never_merge_with"]
        guards[rec_survivor_id] = [
            gid for gid in guards[rec_survivor_id] if gid not in removable]
        survivor_update["never_merge_with"] = guards[rec_survivor_id]
    _write_merge_provenance(sdk, rec_survivor_id, **survivor_update)
    for entry in receipt.get("guard_partner_prior") or []:
        if not isinstance(entry, dict):
            continue
        gid = str(entry.get("id") or "")
        if not gid or _entity_label(graph, gid) is None:
            continue
        grow = _identity_row(
            graph, gid, "g", "RETURN g.never_merge_with")
        if grow is None:
            continue
        cur_guard = _never_merge_ids(grow[0] if grow else None)
        # Invert only this redirect. Replaying the entire prior list would
        # resurrect other retired candidates and clobber subsequent decisions.
        restored_guard = [
            g for g in cur_guard if g != rec_survivor_id or gid not in removable]
        if rec_merged_id not in restored_guard:
            restored_guard.append(rec_merged_id)
        if restored_guard != cur_guard:
            _internal_entity_update(
                sdk, gid, never_merge_with=restored_guard or None)

    # 2. Restore repointed incident edges back onto merged_id.
    repointed_edges = list(receipt.get("repointed_edges") or [])
    restored_edge_count = _repoint_entity_edges(
        graph, merged_label, rec_survivor_id, rec_merged_id,
        repointed_edges, reverse=True)

    # 3. Restore any dependents path-shortened during the merge.
    restored_dependents: list[str] = []
    for dep_id in (receipt.get("repointed_dependents") or []):
        dep_row = _identity_row(
            graph, str(dep_id), "d", "RETURN d.resolved_from")
        if dep_row and str(dep_row[0] or "") == rec_survivor_id:
            _internal_entity_update(
                sdk, str(dep_id), resolved_from=rec_merged_id)
            restored_dependents.append(str(dep_id))

    # 4. Restore merged_id to live and record rejected_pair so resolver does
    #    not immediately re-propose (survivor_id, merged_id).
    from .live import ending_axes

    prior_status = str(receipt.get("prior_merged_status") or "live")
    if ending_axes(prior_status):
        prior_status = "live"
    merged_update: dict = {
        "status": prior_status,
        "resolved_from": None,
        _MERGE_RECEIPT_PROP: _encode_json_scalar(updated_receipt),
    }
    for clear_key in (
        "supersededBy", "supersededAt", "superseded_by", "superseded_at",
        "mergedInto",
    ):
        if clear_key in merged_props and merged_props[clear_key] is not None:
            merged_update[clear_key] = None
    _write_merge_provenance(sdk, rec_merged_id, **merged_update)

    # 5. Emit EntityMergeReversed journal event for rebuild_all parity.
    reversal_event = {
        "merge_id": rec_merge_id,
        "survivor_id": rec_survivor_id,
        "merged_id": rec_merged_id,
        "merged_label": merged_label,
        "reversed_at": reversed_at,
        "restored_status": prior_status,
        "removed_aliases": removed_aliases,
        "removed_external_ids": removed_ext,
        "repointed_edges": repointed_edges,
        "restored_dependents": restored_dependents,
    }
    if hasattr(sdk, "_emit_event"):
        sdk._emit_event("EntityMergeReversed", id=rec_merge_id, **reversal_event)

    _result = {
        "never_merge_guard": guard,
        "reversed": True,
        "merge_id": rec_merge_id,
        "survivor_id": rec_survivor_id,
        "merged_id": rec_merged_id,
        "merged_label": merged_label,
        "reversed_at": reversed_at,
        "restored_status": prior_status,
        "removed_aliases": removed_aliases,
        "removed_external_ids": removed_ext,
        "restored_edges": restored_edge_count,
        "restored_dependents": restored_dependents,
        "rejected_pair": [rec_survivor_id, rec_merged_id],
    }
    if _vis is not None:
        _result["never_merge_guard"] = filter_scoped_merge_guard(
            guard, _vis,
        ) or {
            "guarded": False,
            "pair": [],
            "never_merge_with": {},
        }
        _alias_map = alias_source_map(survivor_alias_sources_raw)
        _ext_map = external_id_source_map(survivor_ext_sources_raw)
        _result["removed_aliases"] = [
            a for a in removed_aliases
            if sources_visible(_alias_map.get(alias_key(a)), _vis)
        ]
        _result["removed_external_ids"] = [
            r for r in removed_ext
            if sources_visible(
                _ext_map.get((str(r.get("provider")).strip().lower(),
                              str(r.get("id")).strip())), _vis,
            )
        ]
        _result["restored_dependents"] = [
            d for d in restored_dependents if _entity_visible(d, _vis)
        ]
        if "restored_edges" in _result:
            _visible_edges = 0
            for _entry in repointed_edges:
                if not isinstance(_entry, dict):
                    continue
                _peer = _entry.get("peer_id")
                if isinstance(_peer, str) and _entity_visible(_peer, _vis):
                    _visible_edges += 1
            _result["restored_edges"] = _visible_edges
    return _result


unmerge_entity = reverse_entity_merge


def entity_pair_for(graph, candidate_id: str, *,
                    review_threshold: float = REVIEW_THRESHOLD,
                    encode_fn=None,
                    visible_ids: object = None) -> dict | None:
    """The pair ``approve_merge`` applies — **the same row the queue showed**.

    ``list_dedup_candidates`` is a READ surface (``risk="read"``), so it cannot
    persist the pair it displayed; the verdict therefore re-derives it. That is
    only sound if re-derivation is the SAME selection — so this function is a
    consumer of :func:`entity_candidates`, never a second scanner (review F2).

    A second implementation was measurably wrong: it had no blocking, no
    ``createdAt`` ordering and no reviewed-pair filter, so it elected a different
    survivor than the queue had shown — a verdict on (C into A) could fold C into
    a newer node the reviewer never saw.

    ``None`` when the candidate has no pair on the current graph. An AMBIGUOUS
    pair (two equally-good survivors) RAISES: a merge must never pick one for
    the reviewer (route-then-refuse, #3590 R8).

    ⛔ **The rung set is the QUEUE's, not a cheaper one** (review P0). This used
    to pass ``include_semantic=False`` while ``list_dedup_candidates`` used the
    default ``True``, so on a graph where the vectors rank a different survivor
    than the string rungs, the reviewer approved (C into B) and the verdict folded
    C into A — the exact "a verdict applies to a pair the reviewer never saw"
    failure this function's parity requirement exists to prevent. The queue is a
    read surface and degrades WITH the encoder (no model ⇒ no semantic row
    shown), so recomputing with the same ladder keeps the two answers equal on
    the same box, which is the property that matters.

    ``limit=None`` — no truncation. The queue truncates ITS page; a verdict must
    not fail because the row sat past a bound this call chose.
    """
    # SAME knobs as the queue (review N2): the queue defaults to
    # `include_semantic=True`, so a merge that excluded it could not re-derive a
    # `semantic` row it had just shown — the review surface would offer a
    # decision and then refuse it with "no pair exists".
    #
    # And NO window (review N4/P2): a truncated recompute can report "no pair"
    # for a candidate that lies outside it — a report false for the graph it
    # describes. `limit=None` removes the truncation instead of failing closed on
    # it, so the recompute is the queue's FULL selection whatever page the
    # reviewer was shown.
    vis = _resolve_entity_visibility(visible_ids)
    if vis is not None and not _entity_visible(candidate_id, vis):
        return None
    rows = entity_candidates(
        graph, limit=None, include_semantic=True,
        encode_fn=encode_fn,
        review_threshold=review_threshold,
        **({} if vis is None else {"visible_ids": vis}),
    )
    mine = [r for r in rows if r["candidate_id"] == candidate_id]
    if not mine:
        return None
    top = mine[0]
    if top.get("ambiguous"):
        tied = [top["existing_id"], *(top.get("tied_with") or [])]
        raise ValueError(
            f"entity {candidate_id!r} matches {len(tied)} survivors at "
            f"similarity {top['similarity']:.4f} ({tied}) — refusing to guess "
            f"which one to merge into")
    pair = {"candidate_id": candidate_id,
            "survivor_id": top["existing_id"],
            "method": top["method"],
            "similarity": top["similarity"],
            "kind_mismatch": bool(top.get("kind_mismatch"))}
    if top.get("matched_external_ids"):
        pair["matched_external_ids"] = top["matched_external_ids"]
    return pair


# ── holdsRole production (person → role) ─────────────────────────────────


def resolve_role_holder(sdk, holder: str, *, required: bool = True) -> str | None:
    """Resolve a DECLARED role holder to exactly one live ``:Subject`` id.

    ``holder`` is an id or a name, tried in that order. Exactly one match is
    required: an ABSENT holder resolves to ``None`` when ``required`` is False and
    RAISES when it is True; an AMBIGUOUS holder ALWAYS raises, whatever
    ``required`` says, because wiring the edge to a guess is the failure #1370
    (*"no subject > wrong subject"*) refuses — ``resolve_entity_id`` performs that
    refusal itself, so it is not this function's to downgrade.

    ⛔ This is a CONSUMER of :func:`entity_identity.resolve_entity_id_same_entity`
    — :func:`entity_identity.resolve_entity_id`'s route-then-refuse authority
    (#3633) taken over the WRITER's folded union, which is what the source-level
    sweep in ``tests/test_entity_identity.py`` enforces: a hand-written
    name-keyed identity read is a second resolver, and a second resolver is how
    two surfaces start answering one question differently. The union carries the
    folded spelling (so a Subject written before #12047 — no ``canonical_name`` —
    and one written after are both addressable) AND the variant spellings a
    non-destructive merge records in ``aliases`` (review round 4 P2: the
    raw-then-folded retry over ``name``/``canonical_name`` could not see those, so
    this door refused a holder the write door resolved).

    Split from :func:`wire_holds_role` so the CALLER can run it **before** it
    writes the role (#12047 review F5): a refused create must leave nothing
    behind, and a check after the write would journal a node the caller was told
    did not happen.
    """
    from .entity_identity import resolve_entity_id_same_entity

    if not holder:
        raise ValueError("holdsRole needs a holder (a Subject id or name)")
    g = sdk._get_proj().g
    # ⛔ ONE call over the WRITER's key space (#12047 review round 4 P2). The
    # raw-then-folded RETRY that used to live here passed `name_props=("name",
    # "canonical_name")` and no `alias_of`, so it covered the folded spelling of
    # those two props and NOT the variant spelling a non-destructive merge
    # records — `apply_entity_merge` puts the folded variant in the SURVIVOR's
    # `aliases` (see :func:`apply_entity_merge`). Measured consequence: after
    # merge+retire, `create_subject("Acme Corporaton")` lands on the survivor
    # while `create_entity(..., roleHolder="Acme Corporaton")` refused with "no
    # live :Subject" AND recorded a non-folded refusal for a name the write door
    # resolves — the exact #12120 reader/writer disagreement, one site short of
    # the nine adopted readers. `resolve_entity_id_same_entity` IS the writer's
    # key space (name · canonical_name · aliases, raw and folded), so the two
    # doors cannot disagree; it records a miss only when nothing resolved, so the
    # speculative-probe concern (review N6) is satisfied by one call.
    entity_id = resolve_entity_id_same_entity(g, "Subject", holder)
    if entity_id is None:
        if not required:
            return None
        raise ValueError(
            f"holdsRole holder {holder!r} matches no live :Subject — refusing to "
            f"wire the role to a guess")
    # A merged-away carrier is not the holder any more (same rule as the write
    # path): hop to the entity the merge recorded.
    return follow_resolved_from(g, "Subject", entity_id)


def refuse_role_self_edge(holder_id: str, role_id: str) -> None:
    """Raise when the DECLARED holder IS the role being written.

    A role is not its own holder (#1370's "no subject > wrong subject"): writing
    it would assert a category error as a fact, reported as success.

    ⛔ ONE spelling, callable BEFORE the write (#12047 round-3 P1). The refusal
    used to live only inside :func:`wire_holds_role`, which runs AFTER the role's
    node and its ``SubjectAdded`` journal line exist — so the caller was told the
    create failed while the graph recorded that the person had become a role.
    ``create_entity`` now calls this between resolving the role's id and
    ``_create_entity``; :func:`wire_holds_role` keeps calling it as its own guard
    (defence in depth for every other caller). A second copy of the message would
    be two spellings of one rule — the divergence ``named_kind`` exists to
    prevent.
    """
    if holder_id != role_id:
        return
    raise ValueError(
        f"holdsRole: {role_id!r} cannot hold itself — a role needs a "
        f"DIFFERENT person Subject as its holder. The role's name resolved "
        f"onto the holder itself (the two folds collide), so give the role "
        f"its own name (e.g. 'the owner role') rather than the person's")


def wire_holds_role(sdk, holder: str, role_id: str) -> dict:
    """Wire ``(holder:Subject)-[:holdsRole]->(role:Subject)`` — the missing producer.

    ``#12047`` measured **zero** ``holdsRole`` edges in both hosted graphs: the
    predicate is declared (ONTOLOGY §3.6, sanctioned and deliberately distinct
    from ``memberOf`` — ``:206``) and read (``sdk._holds_role_available``), but
    nothing PRODUCED it. A role Subject therefore floated free of the person who
    holds it. ``heldRole`` is never inferred from a name pattern — the holder is
    DECLARED by the caller (``create_subject(..., roleHolder=…)``).
    """
    holder_id = resolve_role_holder(sdk, holder)
    # Unreachable from `create_entity` (which refuses BEFORE the write), and kept
    # for every other caller: wiring a self edge is a category error either way.
    refuse_role_self_edge(holder_id, role_id)
    return sdk._create_edge("holdsRole", holder_id, role_id)


def _propose_identities(unmatched: list[dict], existing: list[dict], narrative: str) -> dict:
    """Eval-only proposals. Only the extractor's verified resolution path binds IDs."""
    from .s2_decision_seam import classify_tail

    candidates = {f"candidate_{i}": {k: e.get(k) for k in ("name", "kind", "aliases")}
                  for i, e in enumerate(existing)}
    targets = {key: e["id"] for key, e in zip(candidates, existing, strict=True)}
    rows = []
    for i, mention in enumerate(unmatched):
        # A name-only response cannot disambiguate same-name mentions across kinds.
        if sum(u["name"] == mention["name"] for u in unmatched) != 1:
            continue
        state = {"mention": mention, "candidates": candidates, "source": narrative}
        offered = [*targets, "hold"]
        if mention["mode"] == "none":
            offered.append("new")
        rows.append((str(i), json.dumps(state, ensure_ascii=False), offered))
    choices, stats = classify_tail(
        rows, _dispatch_questions={key: "Which candidate is the same entity, including an "
                                   "alias? Choose new only for a distinct entity. Hold if unsure."
                                   for key, _, _ in rows})
    if stats.get("window_trimmed"):
        return {}
    return {"resolutions": [{"name": unmatched[int(i)]["name"], "resolves_to": targets[v]}
                            for i, v in choices.items() if v in targets],
            "new": [unmatched[int(i)]["name"] for i, v in choices.items() if v == "new"]}
