"""The ADMISSION TEST (``#14910`` stage 4) — a mention becomes a graph entity
only if (a) it types into a kind the active core/pack declares, and (b) — when
the raw source is available — it is GROUNDED in that raw source (``#15710``).

**The rule, and why it is the anti-noise rule.** ``#14911``'s ``T-minutiae`` tier
is a build log: `build #812`, `TICKET-4471`, `14:32:07`, `210 ms`, `214 tests`,
`lint ok`. Every one of those is *about* something real and none of them is
knowledge about the business — they are **telemetry about a run**. The research
rule this stage encodes is the packs' own reason to exist: *model only what your
questions require.* The pack is the competency-question set, so a kind only the
pack declares is a kind some question needs; a mention that types into none of
them answers no question the graph is asked.

So: **typed into a declared kind → node. Everything else → demoted** (the quote,
its source, and what it supports), never a node.

## The three questions this module owns (#15710)

Stage 4 answers three ORTHOGONAL questions, in this order, and each is a
different failure the record keeps apart (``docs/ax/ax-principles.md`` §2 — never
flatten different failures into one label):

1. **Declared kind** — does the mention type into a kind the active packs declare?
   (:func:`classify_kind`; ``#14910``).
2. **Raw-source grounding** — for a claim/event, does its supporting ``quote``
   actually appear in the raw source? For a named entity, does its surface form
   trace to an actual mention in the raw document? (:func:`verify_quote_in_source`,
   :func:`verify_entity_in_source`; ``#15710``).
3. **Standalone operational telemetry** — is this item *only* run telemetry, with
   no epistemic bearing? (:func:`is_standalone_minutiae_point`,
   :func:`is_minutiae_entity`; ``#15710``).

⛔ **Grounding is about RAW BACKING, never about the label.** A document does not
need to literally say *"Decision"* or *"Risk"* for Tortoise to classify an
implicit decision, risk, or causal link — the claim's *content* may be a
synthesis. What must exist in the raw text is the supporting quote/span. That is
the owner ruling (2026-12-09) this module implements: classification is ours;
grounding is about whether the raw text backs it.

⚠️ **"Nothing is discarded" is true of what this module RETURNS, not of the
graph.** The demoted record rides the capture receipt (``result["admission"]`` →
``sdk._capture_session``'s ``meta``/``resp``); nothing journals it, so a caller
that drops the response drops the mention with it. That is the honest boundary,
named here rather than implied, and journalling demotions as Events is the
follow-up (it is a write-path addition, not a change to this rule).

**What "declared" means here, exactly** (the boundary is the whole gate, so it is
spelled rather than implied):

* **The active packs' declared kinds** — ``ontology.objectKinds`` /
  ``pointKinds`` / ``eventKinds`` / ``documentKinds`` / ``actionKinds`` (and the
  ``kindDefs`` that name them), both as the namespaced spelling
  (``product-strategy:feature``) and its local half (``feature``), because the
  classifier emits either.
* **Core's declared CONCEPT kinds** — ``pack_registry``'s canonical object / point
  / event / document / action sets and the §5 Subject kinds. Core is a pack like
  any other: it declares what the base vocabulary can type.
* **NOT the six layer labels** (``Object``, ``Subject``, ``Point``, ``Event``,
  ``Source``, ``Document``, ``Action``). ⛔ A layer label is not a kind — it is
  which TABLE a row lives in. A mention the classifier could only place as
  ``Object`` has not been typed at all; that is precisely the admission failure
  this test exists to catch, and admitting it because a table name matched would
  make the gate unable to say no to anything.
* **NOT the NIL buckets** (``""``, ``other``, ``unknown``, ``none``). ``other`` is
  the documented nil bucket (``pack_registry``: *"the NIL bucket"*), i.e. an
  explicit "I could not type this" — the one answer that must never be read as a
  typing.

**⛔ Abstain, never destroy — the direction matters more than the rule's reach.**
The admission test runs on a premise: that the declarations were readable and
that *something* in the batch WAS typed. If the declarations cannot be read, or
if NOT ONE entity in the batch carries a declared concept kind, then the premise
is absent and the test says nothing about the ENTITY layer — it returns every
entity unchanged and records the reason; when there is nothing else to decide it
also records ``applied: False`` and the capture lands as it would have. A
kind-hygiene drop is a SHAPE verdict (no vocabulary consulted), so it lands even
on that arm: the rows it names are removed, the rest are kept. That is
the fail-open direction every gate in this repo
takes, and here it is also the non-destructive one: a gate that cannot
distinguish "untyped garbage" from "this box's kind vocabulary did not load"
must not delete the graph. ⛔ The abstention is scoped to the entity layer on
that arm: the claim/event layer was judged against a raw source that IS present,
so its decisions stand — abstaining over every layer there would RESTORE the
claims this run just demoted, which is the same defect from the other side.

⛔ **Scoped abstention (``#15710``).** Abstention is scoped to the DECLARED-KIND
leg only. A positive grounding or telemetry failure is EVIDENCE, not uncertainty,
so the test NEVER abstains on ``ungrounded_entity``, ``ungrounded_quote`` or
``standalone_minutiae`` — an all-minutiae batch that minted declared-kind rows
still lands zero nodes, it does not get a free pass because "nothing survived".

⛔ **Contradiction checks** (``#14910``, ``#15710``): no kind is minted here — that
is the whole point, so ``option``/``criterion`` stay not-kinds. ⛔ There is NO
``"evidence"`` bucket and no ``"evidence"`` entity kind (``docs/ONTOLOGY.md``
§1/§5): a demoted mention is a ``demoted`` RECORD carrying a verdict, never a
pseudo-kind and never a node type. No MCP/SDK surface grows (the record rides the
capture's own result). ``dream.py`` is untouched. THE RECORD IS THE TRUTH (§2.0):
this module never rewrites or deletes a stored claim — it filters what THIS
capture proposes to create and keeps the rejected proposals in the record.

**No circular import.** This module imports only the stdlib plus
``tortoise.entity_resolver`` / ``tortoise.batch_normalise`` LAZILY (inside the
functions that need them) and the same lazy ``domain_loader`` / ``pack_registry``
the kind universe already used. It never imports ``extractor_v2``.
"""
from __future__ import annotations

import difflib
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from .spine_kind_hygiene import apply_spine_kind_hygiene
from .subject_binding import _entry_fields, _normalize_kind, _role_entries

logger = logging.getLogger(__name__)

__all__ = [
    "ADMITTED",
    "DECLARED",
    "LAYER_LABELS",
    "NIL_KINDS",
    "NOT_DECLARED",
    "NOT_TYPED",
    "QUOTE_MAX",
    "RawSourceIndex",
    "admission_test",
    "admit_entities",
    "build_raw_source_index",
    "classify_kind",
    "declared_kind_universe",
    "is_claim_shaped_entity_name",
    "is_minutiae_entity",
    "is_standalone_minutiae_point",
    "verify_entity_in_source",
    "verify_quote_in_source",
]

# ── the vocabulary ─────────────────────────────────────────────────────────

#: The three outcomes of :func:`classify_kind`. ``NOT_TYPED`` and
#: ``NOT_DECLARED`` are kept apart on purpose (``docs/ax/ax-principles.md`` §2:
#: never flatten different failures into one label): "you typed this as a table"
#: and "you typed it into a kind no pack declares" are different facts about the
#: extractor, and an operator reading the record needs to tell them apart.
DECLARED = "declared"
NOT_TYPED = "not_typed"
NOT_DECLARED = "not_declared"
ADMITTED = DECLARED

#: The grounding/telemetry verdicts. They are NOT kind verdicts: a mention can be
#: correctly typed and still fail them, which is the whole ``#15710`` gap. These
#: three are exactly the verdicts :func:`admission_test` can emit as a POSITIVE
#: finding — the scoped abstention never suppresses them (see the module
#: docstring). An ABSENT quote is deliberately NOT one of them: it is reported on
#: the `points_missing_quote` / `events_missing_quote` counters and the claim is
#: KEPT (a prompt-contract gap, never a demotion), so declaring an
#: `ungrounded_missing_quote` verdict would assert the reverse of the rule the
#: verifier implements.
UNGROUNDED_ENTITY = "ungrounded_entity"
UNGROUNDED_QUOTE = "ungrounded_quote"
STANDALONE_MINUTIAE = "standalone_minutiae"
CLAIM_SHAPED_ENTITY = "claim_shaped_entity"
SESSION_PLACEHOLDER = "session_placeholder"

#: Which TABLE a row lives in — never a kind. See the module docstring.
LAYER_LABELS: frozenset[str] = frozenset({
    "object", "subject", "point", "event", "source", "document", "action",
    "entity", "node",
})

#: The documented NIL buckets — an explicit "could not type this".
NIL_KINDS: frozenset[str] = frozenset({
    "", "other", "unknown", "none", "n/a", "null", "nil", "unclassified",
})

#: How much of a quote a demoted record keeps. 200 is the capture's own ``quote``
#: bound (``OUTPUT_CONTRACT``: "verbatim source text, <=200 chars"), so a record
#: is never longer than the quote it came from.
QUOTE_MAX = 200


class KindUniverse(frozenset):
    """The admission universe, carrying whether the PACK catalog was readable.

    ⛔ The attribute is the whole reason this is a type rather than a bare
    ``frozenset``. Core's concept kinds are compiled in, so the universe is never
    EMPTY even when ``domain_loader._get_registry`` fails — which meant the
    "unreadable vocabulary ⇒ abstain" arm could not fire for the one failure that
    matters: a failed pack read silently narrowed the universe to core-only, every
    pack-typed mention was demoted as ``not_declared``, and the receipt blamed the
    extractor's typing for a vocabulary this module never saw. Measured with the
    registry forced to raise: ``applied: True``, one core-typed entity kept, one
    pack-typed entity demoted ``not_declared``.
    """

    packs_read: bool

    def __new__(cls, items: object = (), *,
                packs_read: bool = True) -> KindUniverse:
        self = super().__new__(cls, items)  # type: ignore[arg-type]
        self.packs_read = packs_read
        return self


def _local(kind: object) -> str:
    """The namespace-free, casefolded spelling — ``product-strategy:feature`` →
    ``feature``; ``core:organization`` → ``organization``."""
    return str(kind or "").strip().casefold().rpartition(":")[2]


def _spellings(kind: object) -> tuple[str, str]:
    full = str(kind or "").strip().casefold()
    return full, full.rpartition(":")[2]


# ── the declared universe ──────────────────────────────────────────────────


def _core_concept_kinds() -> frozenset[str]:
    """Core's declared CONCEPT kinds, in both spellings the classifier emits.

    Read from ``pack_registry``'s canonical sets — the same constants the pack
    reference universe is built from (``CORE_KINDS`` / ``CORE_ALIASED_KINDS``,
    which adds the §5 Subject kinds ``CORE_KINDS`` omits: ``organization``,
    ``team``, ``role``, ``naturalPerson``, ``legalPerson``, ``agent``). The layer labels are
    removed here rather than at the comparison, so a caller reading the universe
    sees the thing the test actually uses.
    """
    try:
        from .pack_registry import CORE_ALIASED_KINDS
    except Exception:  # noqa: BLE001, RUF100 — a gate must not raise
        logger.debug("admission: core kind vocabulary unreadable", exc_info=True)
        return frozenset()
    out: set[str] = set()
    for kind in CORE_ALIASED_KINDS:
        local = _local(kind)
        if local in LAYER_LABELS or local in NIL_KINDS:
            continue
        out.add(local)
        out.add(f"core:{local}")
    return frozenset(out)


def declared_kind_universe(
    active: Sequence[str] | frozenset[str] | None = None,
    *,
    registry: Any = None,
) -> frozenset[str]:
    """Every kind the active core/pack set DECLARES — the admission universe.

    ``active`` is the graph's pack-approval set (``pack_state.
    graph_installed_namespaces``' return): a frozenset of namespaces narrows the
    universe to core + those packs; ``None`` means the graph has no records, so
    the catalog union applies (the same fallback ``extractor_v2`` makes for the
    classifier's kind index — one resolver, one meaning). An EMPTY frozenset is a
    graph deliberately pinned to core alone, and it is honoured as such.

    Returns both spellings of each kind (``feature`` and
    ``product-strategy:feature``), because the classifier emits either and a
    universe that matched only one spelling would demote a correctly-typed
    mention — a false block on the exact path this test protects.
    """
    universe: set[str] = set(_core_concept_kinds())
    #: ⛔ The read outcome is part of the ANSWER, not a log line: a caller that
    #: only sees a non-empty set cannot tell "no pack declares this kind" from
    #: "the declarations did not load", and demoting on the second is the
    #: destructive direction this gate must never take.
    packs_read = True
    try:
        if registry is None:
            from .domain_loader import _get_registry

            registry = _get_registry()
        if registry is None:
            # No catalog at all: the core half is real, the pack half is absent.
            packs_read = False
            packs, rows = {}, {}
        else:
            packs = getattr(registry, "packs", None) or {}
            rows = registry.list_all_kinds() or {}
    except Exception:  # noqa: BLE001, RUF100 — a gate must not raise
        logger.debug("admission: pack kind vocabulary unreadable", exc_info=True)
        packs, rows = {}, {}
        packs_read = False
    if active is not None:
        wanted = {str(a).strip() for a in active if str(a or "").strip()}
        packs = {ns: p for ns, p in packs.items() if ns in wanted}
    for field_name in ("objectKinds", "pointKinds", "eventKinds",
                       "documentKinds", "actionKinds",
                       "subjectKinds", "sourceKinds"):
        for kind in (rows or {}).get(field_name) or ():
            full = str(kind or "").strip().casefold()
            if not full:
                continue
            namespace = full.rpartition(":")[0]
            if active is not None and namespace and namespace not in {
                    str(a).strip() for a in active}:
                # The catalog union lists every LOADABLE pack; an `active` set
                # narrows the admission universe to what this graph allows, and
                # `list_all_kinds()` cannot narrow by itself.
                continue
            universe.add(full)
            universe.add(full.rpartition(":")[2])
    # `kindDefs` names the kinds the pack's OWN vocabulary defines; a kind there
    # but not in the `objectKinds`-style lists is still declared (some packs
    # define a kind only to describe it).
    for namespace, pack in (packs or {}).items():
        for field_name in ("object_kinds", "point_kinds", "event_kinds",
                           "document_kinds", "action_kinds",
                           "subject_kinds", "source_kinds"):
            for kind in getattr(pack, field_name, ()) or ():
                local = _local(kind)
                if not local:
                    continue
                universe.add(local)
                universe.add(f"{namespace}:{local}".casefold())
        definitions = getattr(pack, "kind_defs", None) or {}
        for kind in definitions:
            local = _local(kind)
            if not local:
                continue
            universe.add(local)
            universe.add(f"{namespace}:{local}".casefold())
    return KindUniverse(universe, packs_read=packs_read)


def classify_kind(kind: object, universe: frozenset[str]) -> str:
    """``DECLARED`` / ``NOT_TYPED`` / ``NOT_DECLARED`` for one mention's kind.

    The order is the rule: a NIL bucket is ``NOT_TYPED`` (the extractor said it
    could not type this), a layer label is ``NOT_TYPED`` (a table is not a kind),
    and only then is the declaration consulted. A kind absent from ``universe`` is
    ``NOT_DECLARED`` — a real typing into something no pack's questions require.
    """
    full, local = _spellings(kind)
    if not full or full in NIL_KINDS or local in NIL_KINDS:
        return NOT_TYPED
    if full in LAYER_LABELS or local in LAYER_LABELS:
        return NOT_TYPED
    if full in universe or local in universe:
        return DECLARED
    return NOT_DECLARED


# ── raw-source grounding (#15710) ──────────────────────────────────────────
#
# Deterministic, no model call. The three tiers below are the standard shape from
# production grounded-extraction pipelines: exact bytes → normalized/punctuation-
# folded → a LENGTH-GATED localized fuzzy pass that refuses to move a number.
# Never trust an LLM's own `grounded: true` flag or its reported offsets.

#: Zero-width and bidi-control characters. Stripped before every comparison: a
#: spoofed `\u200b` inside a word is a homoglyph attack on the verifier itself.
_ZERO_WIDTH_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060\ufeff\u00ad]")

#: Smart quotes / dashes / nbsp → their ASCII folds, so a quote copied out of a
#: rendered document matches the raw bytes it came from.
_FOLD = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-",
    "\u00a0": " ", "\u2007": " ", "\u202f": " ",
})

#: Possessive `'s` is stripped BEFORE tokenizing so `Alpha's login` and
#: `Alpha login` share their tokens (a legitimate coreference, not a phantom).
_POSSESSIVE_RE = re.compile(r"(?<=\w)'s\b")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NUMBER_RE = re.compile(r"\d+(?:[.,:]\d+)*")
_WORD_BOUNDED = r"(?<!\w){}(?!\w)"

#: A short, fixed stoplist. Distinctive content words are what a grounding check
#: should score: `the`/`of` matching proves nothing about a quote. Aligned with
#: the #14691 noise scorer's STOPWORDS (score_t1_t5.py) so the extractor's
#: Tier-4 phrase ratio and the eval rubric count the SAME content tokens.
_STOPWORDS: frozenset[str] = frozenset((
    "a", "an", "the", "and", "or", "but",
    "if", "then", "than", "so", "of", "to",
    "in", "on", "at", "for", "with", "by",
    "from", "as", "is", "are", "was", "were",
    "be", "been", "being", "has", "have", "had",
    "do", "does", "did", "not", "no", "nor",
    "up", "out", "into", "onto", "about", "over",
    "under", "above", "below", "more", "most", "less",
    "least", "also", "just", "only", "all", "any",
    "some", "each", "every", "per", "after", "before",
    "between", "while", "when", "where", "which", "who",
    "whom", "what", "how", "why", "its", "it",
    "this", "that", "these", "those", "we", "our",
    "you", "your", "they", "their", "he", "she",
    "his", "her", "them", "us", "there", "here",
    "can", "cannot", "could", "may", "might", "must",
    "shall", "should", "will", "would",
))

#: Tier-4 surface grounding requires this share of a multi-token phrase's
#: content tokens to appear in the source (#14691: raised from 0.75 to 0.80 to
#: align with the noise scorer's naming/restatement band).
_PHRASE_GROUNDING_MIN_RATIO = 0.80

_IRREGULAR_STEMS: Mapping[str, str] = {
    "frozen": "freeze", "ran": "run", "built": "build", "wrote": "write",
    "written": "write", "chose": "choose", "chosen": "choose", "kept": "keep",
    "paid": "pay", "sold": "sell", "sent": "send", "spent": "spend",
    "led": "lead", "met": "meet", "made": "make", "held": "hold",
    "took": "take", "taken": "take", "gave": "give", "given": "give",
}


class RawSourceIndex(dict):
    """The raw source, normalized once, in the shapes the verifiers need.

    A ``dict`` subclass (not a dataclass) on purpose: it is compared for equality
    by :func:`_build_result`'s determinism contract, and a plain mapping is what a
    caller in another module can inspect without importing a type.
    """


def _norm_grounding_text(value: object) -> str:
    """The one normalization every grounding comparison uses.

    zero-width/bidi strip → NFKC → smart-quote/dash fold → casefold → possessive
    strip → whitespace collapse. Order matters: NFKC before the fold so fullwidth
    digits become ASCII; casefold before possessive strip so ``'s`` is ASCII.
    """
    text = _ZERO_WIDTH_RE.sub("", str(value or ""))
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_FOLD).casefold()
    text = _POSSESSIVE_RE.sub("", text)
    return " ".join(text.split())


def _tokens(value: object) -> list[str]:
    return _TOKEN_RE.findall(_norm_grounding_text(value))


_SIBILANT_ES_ENDINGS: tuple[str, ...] = ("s", "x", "z", "ch", "sh")


def _light_stem(token: str) -> str:
    """A deliberately tiny stemmer — enough for `tests`/`tested`/`testing`, and
    nothing clever enough to invent a match (`#15710` plan §6: a light suffix
    stemmer plus a small irregular map, never a full Porter stemmer, because an
    aggressive stem is how a phantom folds onto a real word)."""
    if token in _IRREGULAR_STEMS:
        return _IRREGULAR_STEMS[token]
    if len(token) <= 3:
        return token
    for suffix, repl in (("ies", "y"), ("sses", "ss"), ("ing", ""),
                         ("ed", ""), ("es", ""), ("s", "")):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            stem = token[: -len(suffix)]
            if suffix == "es" and not stem.endswith(_SIBILANT_ES_ENDINGS):
                continue
            return stem + repl
    return token


def _distinctive(tokens: Sequence[str]) -> set[str]:
    return {t for t in tokens
            if t not in _STOPWORDS and (len(t) > 1 or t.isdigit())}


def _tokens_contiguous(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    if not needle:
        return False
    return (" " + " ".join(needle) + " ") in (" " + " ".join(haystack) + " ")


def build_raw_source_index(edus: Sequence[Mapping] | None) -> RawSourceIndex | None:
    """Normalize the raw turns into the lookup shapes the verifiers use.

    ``None`` in → ``None`` out, and ``None`` means **grounding does not run** (the
    legacy/planner callers that pass no raw source keep their pre-``#15710``
    behaviour: kind-only admission). That is a deliberate back-compat contract,
    not an oversight — see :func:`admit_entities`.
    """
    if edus is None:
        return None
    turns: list[dict] = []
    parts: list[str] = []
    for edu in edus:
        if not isinstance(edu, Mapping):
            continue
        text = str(edu.get("text") or edu.get("content") or "")
        if not text:
            continue
        norm = _norm_grounding_text(text)
        if not norm:
            continue
        parts.append(norm)
        turns.append({"norm": norm, "tokens": _TOKEN_RE.findall(norm)})
    doc = " \n ".join(parts)
    doc_tokens = _TOKEN_RE.findall(doc)
    return RawSourceIndex(
        turns=turns,
        doc=doc,
        doc_tokens=doc_tokens,
        token_set=set(doc_tokens),
        stem_set={_light_stem(t) for t in doc_tokens},
    )


#: Below this many characters / tokens the fuzzy tier refuses to run: short
#: strings collide on edit distance (`AWS` ↔ `AKS`), and a fuzzy match on a
#: four-word fragment is a guess wearing a measurement's clothes.
_FUZZY_MIN_CHARS = 20
_FUZZY_MIN_TOKENS = 4
_FUZZY_RATIO = 0.88
_FUZZY_RECALL = 0.85
_ELLIPSIS_RE = re.compile(r"\.{3,}|\u2026")


def _numbers(value: str) -> list[str]:
    return _NUMBER_RE.findall(value)


def _number_present(number: str, text: str) -> bool:
    """Does ``number`` occur in ``text`` as a WHOLE number, not as a fragment?

    ⛔ ``number in text`` is a SUBSTRING test, so a quote that TRUNCATES a number
    grounds: ``25 ms`` against a raw ``250 ms`` passed tier 4 while the same
    quote with ``2500`` was correctly refused (`#15747` review, P1). The fuzzy
    tier's whole job is "refuses to move a number", so a fragment is not the
    number: ``25`` must not match inside ``250``, and ``000`` must not match
    inside ``1,000`` (``_NUMBER_RE`` keeps ``,``/``.``/``:`` inside a number).

    ⛔ AND THE BOUNDARY IS THE NUMBER'S OWN GRAMMAR, not "no separator either
    side": ``42000`` in "raised 42000, dollars" / "raised 42000. The round" IS the
    number the source carries, and refusing it demotes a legitimate claim — the
    over-block this gate exists to avoid (measured by the [VGATE] verifier on this
    very change: two of three punctuation cases came back
    ``quote_number_mismatch``). A separator only continues the number when a
    DIGIT sits on its far side.
    """
    return re.search(
        rf"(?<!\d)(?<!\d[.,:]){re.escape(number)}(?!\d)(?![.,:]\d)",
        text) is not None


def verify_quote_in_source(
    quote: object,
    content: object,
    index: RawSourceIndex | None,
    *,
    is_event: bool = False,
    transcript_in_prompt: bool = True,
) -> tuple[bool, str]:
    """Does this claim/event's supporting quote actually exist in the raw source?

    Returns ``(grounded, reason)``. The reason names WHICH tier decided, so the
    record can be read without re-running the check.

    ⛔ ``index is None`` (no raw source supplied) → ``(True, "no_raw_source")``:
    grounding is skipped cleanly, never "failure by absence of input".
    ⛔ An ABSENT quote → ``(True, "missing_quote")``: the caller counts it, and it
    is NOT a demotion (see the arm's own note).

    Tiers, cheapest first:

    1. ``quote_exact`` — normalized substring of the raw document.
    2. ``quote_tokens`` — a contiguous normalized token slice of a raw turn
       (survives punctuation the quote dropped or added).
    3. ``quote_ellipsis`` — ``...``/``…`` segments, each of ≥2 tokens, matching in
       ascending order (an elided quote is still a quote).
    4. ``quote_fuzzy`` — LENGTH-GATED (≥20 chars, ≥4 tokens), and it first
       requires **100% of the quote's numeric tokens** to exist in the raw text,
       as WHOLE numbers (``25`` does not ground against a source that only says
       ``250``); then a localized window at ``len(q) ± 2`` tokens must reach a
       ``SequenceMatcher`` ratio ≥ 0.88 with distinctive-word recall ≥ 0.85.

    Over-cap degradation: when the raw transcript was NOT shown in the prompt
    (``transcript_in_prompt=False``, ``_SOURCE_TRANSCRIPT_CAP``), a quote cannot
    be expected verbatim. Tiers 1-4 still run; if they fail, the quote is accepted
    as ``quote_over_cap_degraded`` when content+quote share ≥50% of their
    distinctive words (and invent no number) — an honest degradation, recorded.
    """
    if index is None:
        return True, "no_raw_source"
    norm_quote = _norm_grounding_text(quote)
    if not norm_quote:
        # ⛔ NO QUOTE IS NOT A GROUNDING FAILURE. The indicator this check serves
        # is "every extracted claim carries a supporting quote, and that quote is
        # verified against the raw text". A claim whose CONTENT is a synthesis
        # (past tense, an inferred cause, a summary) is EXPLICITLY legitimate
        # under the owner ruling — classification is ours, grounding is about raw
        # backing — so demanding the content be a substring of the source would
        # delete exactly the implicit knowledge the ruling protects. An absent
        # quote is a PROMPT-CONTRACT gap (the aligned prompts now require one),
        # which the caller records as `missing_quote` rather than deleting a
        # claim over.⛔
        return True, "missing_quote"

    # Tier 1 — exact normalized substring of the whole raw document.
    if norm_quote in index["doc"]:
        return True, "quote_exact"

    # The EVENT layer's reason is spelled apart from the claim layer's so the
    # record says which section failed without the reader re-deriving it.
    ungrounded = "ungrounded_event_quote" if is_event else UNGROUNDED_QUOTE

    qtoks = _TOKEN_RE.findall(norm_quote)
    # Tier 2 — contiguous token slice of any single turn / of the document.
    if _tokens_contiguous(index["doc_tokens"], qtoks):
        return True, "quote_tokens"

    # Tier 3 — ellipsis-joined segments, ascending order.
    segments = [s.strip() for s in _ELLIPSIS_RE.split(norm_quote) if s.strip()]
    if len(segments) >= 2:
        ordered = [s for s in segments if len(_TOKEN_RE.findall(s)) >= 2]
        if len(ordered) >= 2:
            cursor = 0
            ok = True
            for segment in ordered:
                stoks = _TOKEN_RE.findall(segment)
                found = None
                for i in range(cursor, len(index["doc_tokens"]) - len(stoks) + 1):
                    if index["doc_tokens"][i:i + len(stoks)] == stoks:
                        found = i
                        break
                if found is None:
                    ok = False
                    break
                cursor = found + len(stoks)
            if ok:
                return True, "quote_ellipsis"

    # Tier 4 — length-gated localized fuzzy, numbers preserved exactly.
    if len(norm_quote) >= _FUZZY_MIN_CHARS and len(qtoks) >= _FUZZY_MIN_TOKENS:
        q_numbers = _numbers(norm_quote)
        if q_numbers and not all(_number_present(n, index["doc"])
                                 for n in q_numbers):
            return False, "quote_number_mismatch"
        distinct_quote = _distinctive(qtoks)
        for turn in index["turns"]:
            turn_distinct = _distinctive(turn["tokens"])
            if not turn_distinct:
                continue
            overlap = len(distinct_quote & turn_distinct) / len(distinct_quote)
            if overlap < 0.70:
                continue
            turn_tokens = turn["tokens"]
            for width in (len(qtoks) - 2, len(qtoks) - 1, len(qtoks),
                          len(qtoks) + 1, len(qtoks) + 2):
                if width <= 0:
                    continue
                for start in range(0, max(1, len(turn_tokens) - width + 1)):
                    window = turn_tokens[start:start + width]
                    if not window:
                        continue
                    if q_numbers and not all(
                            _number_present(n, " ".join(window))
                            for n in q_numbers):
                        continue
                    ratio = difflib.SequenceMatcher(
                        None, qtoks, window, autojunk=False).ratio()
                    if ratio < _FUZZY_RATIO:
                        continue
                    window_distinct = _distinctive(window)
                    recall = (len(distinct_quote & window_distinct)
                              / len(distinct_quote)) if distinct_quote else 1.0
                    if recall >= _FUZZY_RECALL:
                        return True, "quote_fuzzy"

    if transcript_in_prompt is False:
        # The transcript was omitted from the prompt, so a paraphrase is the
        # expected failure mode; degrade honestly and record it.
        norm_content = _norm_grounding_text(content)
        numbers = _numbers(norm_quote) + _numbers(norm_content)
        if numbers and not all(_number_present(n, index["doc"])
                               for n in numbers):
            return False, "quote_over_cap_number_mismatch"
        blended = _distinctive(qtoks + _TOKEN_RE.findall(norm_content))
        if blended:
            matched = sum(1 for t in blended
                          if _light_stem(t) in index["stem_set"])
            if matched / len(blended) >= 0.50:
                return True, "quote_over_cap_degraded"
    return False, ungrounded


#: The heads that turn a real noun into an INVENTED wrapper: `Checkout` is in the
#: source, `Checkout Reliability Team` is not. When the wrapper head itself never
#: appears in the raw text, the phrase is a construction, not a mention.
_WRAPPER_HEADS: frozenset[str] = frozenset({
    "team", "service", "group", "department", "division", "org",
    "organization", "squad", "committee", "board", "system", "platform",
    "engine", "module", "pipeline", "layer", "tier", "unit", "center",
    "office", "rule", "policy", "guideline", "protocol", "procedure",
})
_WRAPPER_HEAD_STEMS: frozenset[str] = frozenset(
    _light_stem(word) for word in _WRAPPER_HEADS
)

_NUMBER_WORDS: Mapping[str, str] = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11",
    "twelve": "12",
}

#: Duration/quantity modifiers are not identity tokens for phrase grounding or
#: order (#14691: `one-year schema freeze` is grounded by `schema frozen for a
#: year`; `40 restaurant accounts by December` is grounded by its words, not
#: the numeral).
_PHRASE_QUANTITY_WORDS: frozenset[str] = frozenset({
    "year", "years", "month", "months", "week", "weeks", "day", "days",
    "quarter", "quarters", "hour", "hours", "minute", "minutes",
    "percent", "pct",
})

#: Claim-shape gate vocabularies (#14691). Only entity NAMES are graded, never
#: Event `content` and never a pack-authored entity kind.
_CLAIM_FINITE_PREDICATE: frozenset[str] = frozenset({
    "is", "are", "was", "were", "be", "been", "being", "am",
    "has", "have", "had", "will", "would", "can", "cannot", "could",
    "should", "must", "do", "does", "did", "may", "might", "shall",
})
_CLAIM_LEADING_BLOCK: frozenset[str] = frozenset({
    "no", "not", "never", "neither", "nor", "without", "unless", "if",
    "when", "where", "which", "who",
}) | _CLAIM_FINITE_PREDICATE
_CLAIM_CLAUSE_CONNECTIVE_RE = re.compile(
    r"\b(?:unless|because|although|though|whereas|whilst|while|"
    r"so\s+that|such\s+that|which|who|whom|whose|when|where|if|then|that)\b")
#: Irregular participles that are ALSO ordinary nouns: a Title-Case proper
#: name ending in one (`Can Opener Set`, `No Left Turn`, `No Frills Made`)
#: is not a clause.
_CLAIM_TITLE_NOUN_HOMOGRAPHS: frozenset[str] = frozenset({
    "set", "left", "found", "lost", "run", "put", "built", "made",
    "done", "bound", "held", "kept",
})
#: Declared lowercase name phrases whose final homograph participle is a noun head,
#: not a clause predicate (`no frills made` vs `no changes made`).
_CLAIM_NAME_HOMOGRAPH_PHRASES: frozenset[str] = frozenset({
    "no frills clothing set",
    "will call set",
    "can opener set",
    "no frills made",
})
#: Declared pre-nominal participle modifier names (#16846): a participle
#: inside one of these phrases is a modifier, not a clause predicate.
_CLAIM_PARTICIPLE_MODIFIER_PHRASES: frozenset[str] = frozenset({
    "vendor approved list",
    "pre approved vendor",
})
_CLAIM_REGULAR_PARTICIPLES: frozenset[str] = frozenset({
    "approved", "required", "pending", "scheduled", "validated",
    "completed", "rejected", "confirmed", "cancelled", "canceled",
    "proposed", "agreed", "signed", "submitted", "delivered",
    "resolved", "created", "deleted", "updated", "failed", "passed",
})
_CLAIM_IRREGULAR_PARTICIPLES: frozenset[str] = frozenset({
    "held", "kept", "made", "built", "sent", "paid", "sold", "taken",
    "given", "shown", "known", "written", "frozen", "done", "seen", "run",
    "set", "put", "bound", "left", "found", "lost", "born", "gone",
    "torn", "worn", "driven", "fallen", "hidden", "broken", "chosen",
    "stolen", "spoken", "drawn", "grown", "thrown", "brought", "bought",
    "caught", "taught", "thought", "told",
})
#: Finite predicates that still signal a clause when Title-Cased: be/have/do
#: forms, NOT the modals (`Will`, `May`, `Can`, `Do` can all open a proper name).
_CLAIM_TITLE_CASE_FINITE: frozenset[str] = frozenset({
    "is", "are", "was", "were", "be", "been", "being", "am",
    "has", "have", "had", "does", "did",
})
_CLAIM_MODAL_SUBJECTS: frozenset[str] = frozenset({
    "i", "we", "you", "he", "she", "it", "they",
})
#: Common lexical predicates that signal a clause after a capitalised subject
#: (`Marta Reyes owns delivery scheduling`), not a name.
_CLAIM_LEXICAL_PREDICATES: frozenset[str] = frozenset({
    "owns", "operates", "manages", "leads", "provides", "requires",
    "needs", "holds", "keeps", "ships", "delivers", "approves",
    "rejects", "buys", "sells", "runs", "uses", "includes",
    "supports", "produces", "creates", "plans", "targets", "serves",
    "works", "makes", "takes", "gives", "gets", "sets", "adds",
    "opens", "closes", "reports", "confirms", "cancels", "schedules",
})


def _modal_in_aux_position(tokens: list[str], idx: int) -> bool:
    """A lowercase modal is a predicate in aux position.

    After a subject pronoun (`we will ship`), before a negator/auxiliary, after
    a determiner-led subject (`the build will pass`), or after a plural subject
    followed by a base verb (`dogs can swim`). After a determiner the modal
    itself is a noun (`the will call fee policy`, `no can opener policy`).
    """
    prev = tokens[idx - 1] if idx > 0 else ""
    nxt = tokens[idx + 1] if idx + 1 < len(tokens) else ""
    if (prev in _CLAIM_MODAL_SUBJECTS
            or nxt in {"not", "no", "never", "be", "have", "do"}):
        return True
    if not _claim_base_verb_like(nxt):
        return False
    if idx >= 2 and tokens[0] in {
            "the", "a", "an", "this", "that", "these", "those"}:
        return True
    return bool(idx >= 1 and prev.endswith("s"))
_CLAIM_MODALS: frozenset[str] = frozenset({
    "will", "would", "can", "cannot", "could", "should", "must",
    "may", "might", "shall",
})


def _claim_base_verb_like(word: str) -> bool:
    """Heuristic base-verb shape: not a plural noun ending in -s/-es/-ies."""
    return bool(word) and not (
        word.endswith("ies") or word.endswith("es")
        or (word.endswith("s") and not word.endswith("ss")))


_CLAIM_LEAD_SUBJECTS: frozenset[str] = frozenset({
    "i", "we", "you", "they", "he", "she", "it",
    "our", "your", "their", "my", "his", "her", "its",
    "the", "a", "an", "this", "that", "these", "those",
})


def _claim_body_after_leading(tokens: list[str]) -> bool:
    """True when a lowercase leading negator/auxiliary opens clause material.

    Without a finite predicate, connective or participial head the rest is a
    noun phrase (`no show policy`, `can opener`), not a claim.
    """
    for i, t in enumerate(tokens):
        if i == 0 or t not in _CLAIM_FINITE_PREDICATE:
            continue
        if t not in _CLAIM_MODALS or _modal_in_aux_position(tokens, i):
            return True
    # Ordinary subject + finite-verb shape (`if the build passes`,
    # `when the build fails`): a determiner/pronoun-led subject followed by a
    # third-person `-s` or past `-ed` verb.
    for i in range(2, len(tokens)):
        word = tokens[i]
        if ((word.endswith("s") or word.endswith("ed"))
                and tokens[i - 2] in _CLAIM_LEAD_SUBJECTS):
            return True
    if _CLAIM_CLAUSE_CONNECTIVE_RE.search(" ".join(tokens[1:])):
        return True
    last = tokens[-1]
    if last in _CLAIM_TITLE_NOUN_HOMOGRAPHS:
        return " ".join(tokens) not in _CLAIM_NAME_HOMOGRAPH_PHRASES
    return bool(last in _CLAIM_REGULAR_PARTICIPLES
                or last in _CLAIM_IRREGULAR_PARTICIPLES)


_CLAIM_LEGAL_ABBREV: frozenset[str] = frozenset({
    "ltd.", "inc.", "co.", "corp.", "plc.", "llc.", "jr.", "sr.", "st.",
})
#: Common non-corporate name abbreviations that end with a period but are not
#: terminal sentence punctuation (`Sales Dept.`, `Order No.`, `Acme Bros.`).
_CLAIM_NAME_ABBREV: frozenset[str] = frozenset({
    "dept.", "no.", "bros.", "mfg.", "mr.", "mrs.", "ms.", "dr.",
    "prof.", "univ.", "assoc.", "intl.", "natl.", "bldg.", "ave.",
    "rd.", "hq.", "pty.", "sa.", "nv.", "gmbh.",
})


# Broader article and role filters drop real entities such as "the owner".
_SESSION_PLACEHOLDERS = frozenset({
    "the user", "the main session", "parent agent", "background worker", "swarm",
})

# A duration can define a metric's window or report its value. Classify the
# syntax around the value independently of the vocabulary of metric names.
_QUANTITY = r"[+-]?\d+(?:\.\d+)?"
_SUB_MINUTE_UNIT = r"(?:ms|us|ns|s|sec|seconds?)"
_DURATION_UNIT = rf"(?:{_SUB_MINUTE_UNIT}|minutes?|hours?|days?|weeks?|months?|years?)"
_RATE_UNIT = r"(?:%|/\s*\d+)"
_READING_UNIT = rf"(?:{_RATE_UNIT}|{_DURATION_UNIT})"
_COMPARISON = (
    r"(?:[<>]=?|[≤≥]|\b(?:under|over|above|below|(?:no )?(?:less|more|greater|fewer) than|"
    r"at (?:least|most))\b)"
)
_READING_PREDICATE = re.compile(
    r"\b(?:hit|reached|measured|exceeded|averaged|totaled|"
    r"(?:rose|fell|dropped|grew|increased|decreased|climbed|jumped|spiked|plunged|"
    r"surged|dipped|slipped|shrank|expanded|widened|narrowed|moved|shifted|accelerated|"
    r"slowed|improved|degraded|worsened|lengthened|shortened|changed|varied|fluctuated|"
    rf"went (?:up|down)) (?:(?:to|by)\b|(?={_COMPARISON}))|"
    r"(?:peaked|came in|measured|landed|settled|spiked|clocked|averaged|stood|"
    r"sat|ran|rose|fell|topped out|bottomed out|"
    r"stabilized|remained|hovered|plateaued|stayed|leveled off|dipped|surged|"
    r"bounced|flatlined|climbed|jumped|plunged|slipped|drifted|floated) at\b)"
    rf"\s*(?:{_COMPARISON}\s*)?{_QUANTITY}\s*{_READING_UNIT}(?=\s|$)"
)
_INDICATOR_READING = re.compile(
    rf"(?:^|(?<![<>])[=:]\s*){_QUANTITY}(?:\s*{_READING_UNIT})?$"
    rf"|\s{_QUANTITY}\s*{_RATE_UNIT}$"
)
_TRAILING_DURATION = re.compile(rf"(?<!\w){_QUANTITY}\s*(?P<unit>{_DURATION_UNIT})$")
_THRESHOLD = re.compile(rf"{_COMPARISON}\s*{_QUANTITY}\s*{_READING_UNIT}$")
_OBSERVATION_PREFIX = re.compile(
    r"\b(?:observed|measured|recorded|reported|saw|see|noted|found|logged|showed|"
    r"detected|noticed|spotted|witnessed|experienced)\b"
    r"(?: at)?(?: that)?(?: (?:the following|an?|the))?(?: ?[:,\-] ?| )$"
)
_DEFINITION_SUFFIX = re.compile(r" as (?:\w+ )*(?:metric|indicator|kpi)\b")
_WINDOW_QUALIFIER = re.compile(
    r"\b(?:with|by|for|per|every|at|of|in|over|under|within|after|before|since|"
    r"between|above|below|than)\b"
)


def _indicator_mentions(norm: str, doc: str) -> tuple[bool, bool]:
    # Only a separate mention can define a metric that was also observed.
    mention = rf"(?<!\w){re.escape(norm)}(?!\w)"
    observed = defined = False
    for match in re.finditer(mention, doc):
        if _OBSERVATION_PREFIX.search(doc, 0, match.start()):
            observed = True
            continue
        if _DEFINITION_SUFFIX.match(doc, match.end()):
            defined = True
    return observed, defined


def _indicator_shape(norm: str, index: RawSourceIndex) -> str | None:
    if _READING_PREDICATE.search(norm):
        return "reading"
    # Match the whole comparison before inspecting its subject (including "no").
    threshold = _THRESHOLD.search(norm)
    if threshold:
        subject = norm[:threshold.start()].strip()
        if not any(c.isalpha() for c in subject) or re.search(r"\b(?:to|by|at)$", subject):
            return "reading"
        observed, defined = _indicator_mentions(norm, index["doc"])
        return "reading" if observed and not defined else "window"
    if _INDICATOR_READING.search(norm):
        return "reading"
    duration = _TRAILING_DURATION.search(norm)
    if not duration:
        return None
    label = norm[:duration.start()].strip()
    if not label or re.fullmatch(r"(?:the )?(?:last|past|next)", label):
        return "reading"

    qualifiers = list(_WINDOW_QUALIFIER.finditer(label))
    trailing = qualifiers[-1] if qualifiers and qualifiers[-1].end() == len(label) else None
    if trailing and not trailing.start():
        return "reading"
    trailing_value = trailing is not None and trailing.group() in {"at", "by"}
    if trailing and not trailing_value:
        return "window"
    grouped = any(q.group() in {"with", "by", "between"} for q in qualifiers)
    observed, defined = _indicator_mentions(norm, index["doc"])
    if defined:
        return "window"
    if trailing_value:
        if observed or re.fullmatch(_SUB_MINUTE_UNIT, duration["unit"]):
            return "reading"
        return "window"
    if grouped:
        return "reading" if observed else None

    # Ground an omitted qualifier to the same mention.
    if norm not in index["doc"] and re.search(
            rf"\b{re.escape(label)} (?:{_WINDOW_QUALIFIER.pattern}|{_COMPARISON}) {re.escape(duration.group())}\b",
            index["doc"]):
        return "window"
    return "reading"


def is_claim_shaped_entity_name(name: object) -> bool:
    """True when an entity NAME is a clause / descriptive claim, not a name (#14691).

    Gates entity rows only (never Event content — an Event is legitimately a
    sentence — and never a pack-authored entity kind, which the caller owns).
    Rejects terminal sentence punctuation, a leading negator/auxiliary, a finite
    copula/auxiliary predicate, a clause connective, or a >=9-content-token
    phrase carrying a participial clause head (`morning delivery slot with the
    cold chain held below four degrees`). Legitimate qualified names
    (`validated cold-chain certificate`, `40 restaurant accounts by December`,
    `first delivery with a temperature log`, roles/persons/orgs) stay admitted.
    """
    raw = str(name or "").strip()
    if not raw:
        return False
    norm = _norm_grounding_text(raw)
    if not norm:
        return False
    last_word = raw.split()[-1].lower()
    _dotted_abbrev = re.search(r"(?:[A-Za-z]{1,4}\.){2,}\s*$", raw)
    _single_initial = re.search(r"(?:^|[\s,])[A-Za-z]\.\s*$", raw)
    # Only a period/semicolon reads as terminal sentence punctuation; `!`/`?`
    # are stylised names (`Yahoo!`) and dotted abbreviations (`Ph.D.`, `U.S.`)
    # are not sentence ends.
    if (re.search(r"[.;]\s*$", raw)
            and last_word not in _CLAIM_LEGAL_ABBREV
            and last_word not in _CLAIM_NAME_ABBREV
            and not _dotted_abbrev and not _single_initial):
        return True
    tokens = _TOKEN_RE.findall(norm)
    if not tokens:
        return False
    # #14691 review: read the RAW CASING. A Title-Cased proper name
    # (`Will Smith`, `Good Will Industries`, `No Frills`, `IF Insurance`,
    # `Will of the People`, `May the Force`, `U.S.`) must not be read as a
    # clause on the strength of a capitalised word that happens to spell an
    # auxiliary/connective. Initialisms ending in a period are not sentence
    # punctuation (`Washington, D.C.`).
    raw_words = re.findall(r"[A-Za-z0-9]+", raw)
    lower_words = {w.lower() for w in raw_words if w.islower()}
    first_raw = raw.split()[0]
    first_lexeme = first_raw.strip(".,;:!?\"'()[]{}").lower()
    first_lower = bool(raw_words and raw_words[0].islower())
    if (tokens[0] in _CLAIM_LEADING_BLOCK and first_lower
            and len(tokens) >= 3 and first_lexeme in _CLAIM_LEADING_BLOCK
            and _claim_body_after_leading(tokens)):
        return True
    # A Title-Case modal followed by a pronoun subject is a clause
    # (`Can We Ship This Widget`); a proper name's modal is not followed by a
    # pronoun (`May the Force`, `Will Smith`).
    if (len(raw_words) >= 3
            and raw_words[0].lower() in _CLAIM_MODALS
            and raw_words[1].lower() in {"i", "we", "you", "they", "he",
                                         "she", "it"}):
        return True
    for idx, t in enumerate(tokens):
        if t not in _CLAIM_FINITE_PREDICATE:
            continue
        if t in lower_words and len(tokens) >= 3:
            # A modal beside a coordination is a NOUN (`last will and
            # testament`, `rock and roll`), not a clause predicate.
            if (t in _CLAIM_MODALS and idx + 1 < len(tokens)
                    and tokens[idx + 1] in {"and", "or"}):
                continue
            # A lowercase modal is a predicate only in aux position; otherwise
            # it is a noun in a name (`good will industries`, `will smith jr`,
            # `the will call fee policy`).
            if t in _CLAIM_MODALS and not _modal_in_aux_position(tokens, idx):
                continue
            return True
        if t in _CLAIM_TITLE_CASE_FINITE:
            if idx > 0:
                return True
            if (len(tokens) >= 3
                    and t in {"is", "are", "was", "were", "am", "be",
                              "been", "being", "does", "did"}
                    and tokens[1] in {"the", "a", "an", "this", "that",
                                      "these", "those", "i", "we", "you",
                                      "they", "he", "she", "it"}):
                return True
        if (t in _CLAIM_MODALS and idx > 0 and len(tokens) >= 3):
            # Title-Case modal in clause position: determiner-led subject (`The
            # Build Will Pass`), or a plural subject followed by a base verb
            # (`Dogs Can Swim`), keeping `Good Will Industries` admitted.
            prev = tokens[idx - 1]
            nxt = tokens[idx + 1] if idx + 1 < len(tokens) else ""
            det_subject = (idx >= 2 and tokens[0] in {
                "the", "a", "an", "this", "that", "these", "those"})
            if (det_subject or prev.endswith("s")) \
                    and _claim_base_verb_like(nxt):
                return True
    connective_words = [w.lower() for w in raw_words if w.islower()]
    # A leading `if`/`when` in a noun phrase (`if insurance group`) is not a
    # clause connective when the body carries no clause material.
    if (connective_words and first_lower
            and tokens[0] in _CLAIM_LEADING_BLOCK
            and not _claim_body_after_leading(tokens)
            and connective_words[0] == first_lexeme):
        connective_words = connective_words[1:]
    if _CLAIM_CLAUSE_CONNECTIVE_RE.search(" ".join(connective_words)):
        return True
    content_tokens = [t for t in tokens if t not in _STOPWORDS]
    # Only the declared IRREGULAR participles count as a participial clause
    # head: a blanket -ed/-ing/-en suffix matched ordinary adjectives/nouns
    # (`validated cold-chain certificate`, `morning`).
    if len(content_tokens) >= 9 and any(
            t in _CLAIM_IRREGULAR_PARTICIPLES for t in content_tokens):
        return True
    if "with" in tokens:
        tail = tokens[tokens.index("with") + 1:]
        if len(content_tokens) >= 6 and any(
                t in _CLAIM_IRREGULAR_PARTICIPLES for t in tail):
            return True
    # A short participial predicate after a subject (`delivery scheduled for
    # tomorrow`) is a clause; a participle as modifier (`validated cold-chain
    # certificate`, `vendor approved list`, `pre-approved vendor`) is not. The
    # declared modifier phrases are the only exemptions — anything else with a
    # declared participle after a subject is a clause predicate, the pre-#16846
    # conservative default.
    if len(content_tokens) >= 3 and (
            " ".join(tokens) not in _CLAIM_PARTICIPLE_MODIFIER_PHRASES):
        for i, t in enumerate(tokens):
            if i == 0:
                continue
            if tokens[i - 1] in {"a", "an", "the"}:
                continue
            if (t in _CLAIM_REGULAR_PARTICIPLES
                    or (t in _CLAIM_IRREGULAR_PARTICIPLES
                        and t not in _CLAIM_TITLE_NOUN_HOMOGRAPHS)):
                return True
    # A capitalised subject followed by a lowercase lexical predicate
    # (`Marta Reyes owns delivery scheduling`) or a third-person-singular verb
    # with a following phrase (`ColdPath Logistics offers a 9pm cutoff`) is a
    # clause.
    if raw_words and raw_words[0][:1].isupper():
        for i, w in enumerate(raw_words):
            if i == 0 or not w.islower():
                continue
            if w in _CLAIM_LEXICAL_PREDICATES and i < len(raw_words) - 1:
                return True
            if (w.endswith("s") and not w.endswith("ss") and len(w) > 3
                    and i + 2 < len(raw_words)):
                return True
    # A Title-Case claim with a leading negator and a participial predicate
    # (`No Capital Spend Approved`) still reads as a clause. Only DECLARED
    # participles count — a blanket suffix test demoted ordinary names
    # (`No Country for Old Men`, `No 10 Garden`).
    if len(raw_words) >= 3 and raw_words[0].lower() in _CLAIM_LEADING_BLOCK:
        # Any DECLARED non-homograph participle after the leading word (not
        # only the last token), so a trailing qualifier (`No Capital Spend
        # Approved This Quarter`) does not hide the clause while ordinary
        # names (`Can Opener Set`, `No Left Turn`, `No Frills Made`) stay
        # admitted.
        if any(w.lower() in _CLAIM_REGULAR_PARTICIPLES
               or (w.lower() in _CLAIM_IRREGULAR_PARTICIPLES
                   and w.lower() not in _CLAIM_TITLE_NOUN_HOMOGRAPHS)
               for w in raw_words[1:]):
            return True
        # Auxiliary/negator + `not` is a clause (`Do Not Ship This Widget`).
        if raw_words[1].lower() in {"not", "no", "never"}:
            return True
    return False


def _strip_legal_suffix(norm: str) -> str:
    """Drop a corporate/legal suffix (`Corp`, `Inc`, `Ltd`, …) so `Acme Corp`
    grounds against a raw `Acme` — and only that direction (the suffix must be a
    known suffix, never an arbitrary last word)."""
    try:
        from .batch_normalise import CORPORATE_SUFFIXES
    except Exception:  # noqa: BLE001, RUF100 — a gate must not raise
        return norm
    tokens = norm.split()
    if len(tokens) > 1 and tokens[-1] in CORPORATE_SUFFIXES:
        return " ".join(tokens[:-1])
    return norm


def _acronym_matches(norm: str, index: RawSourceIndex) -> bool:
    """`SSO` ↔ `Single Sign-On`: an EXPANSION in the raw text whose initialism is
    the candidate surface.

    ⛔ Three letters minimum, and no stopword in the window. A two-letter
    initialism matches almost any sentence (`an wait staff` → `aws`), which would
    ground a phantom on the loose window rather than on its expansion — the
    short-string collision the tier design exists to avoid. A doc that uses the
    acronym ITSELF is matched by Tier 1 before this is reached.
    """
    compact = re.sub(r"[^a-z0-9]", "", norm)
    if not compact.isalpha() or not (3 <= len(compact) <= 7):
        return False
    doc_tokens = index["doc_tokens"]
    if len(doc_tokens) < len(compact):
        return False
    for start in range(0, len(doc_tokens) - len(compact) + 1):
        window = doc_tokens[start:start + len(compact)]
        if any(token in _STOPWORDS for token in window):
            continue
        if "".join(token[0] for token in window if token) == compact:
            return True
    return False


def _ordered_phrase_grounded(content_tokens: Sequence[str],
                             index: RawSourceIndex) -> bool:
    """Tier-4 phrase check requiring ORDER + a bounded span (#14691).

    The token-set ratio is not enough: `missing cold-chain log entry
    accountability` matched 5/6 source stems in a scrambled order (source:
    `cold-chain temperature log entry is missing … accountable`). Matched
    content tokens must appear as an ordered subsequence of the source tokens
    (light-stem equality). The caller already enforces the >=0.80 ratio over
    the full content_tokens; a tight span bound is NOT used because a
    legitimate nominalised phrase spans a whole document/turn (`the delivery
    partner decision` names a decision taken many tokens after `delivery
    partner`, `the cold-chain rules as operational preferences` draws tokens
    from several turns). Quantity/wrapper words are ignored for order because
    a nominalised quantity (`one-year schema freeze`) legitimately moves and
    the wrapper head has its own presence check above.
    """
    doc_tokens = index["doc_tokens"]
    stem_set = index["stem_set"]
    if not content_tokens or not doc_tokens:
        return False
    # A wrapper head is a nominalisation the caller added around a real phrase
    # (`capital spend approval rule` from `rules for capital spend approval`):
    # the head's own presence is checked separately, so the ORDER check reads
    # the substantive phrase only (`capital spend approval`).
    order_tokens = (
        [t for t in content_tokens
         if t not in _PHRASE_QUANTITY_WORDS
         and t not in _WRAPPER_HEADS
         and _light_stem(t) not in _WRAPPER_HEAD_STEMS]
        or [t for t in content_tokens
            if t not in _PHRASE_QUANTITY_WORDS]
        or list(content_tokens))
    eligible = [t for t in order_tokens if _light_stem(t) in stem_set]
    if not eligible:
        return False
    limit = max(12, 3 * len(order_tokens))
    first_stem = _light_stem(eligible[0])
    # Try EVERY occurrence of the first token: a greedy earliest match can
    # anchor on an earlier unrelated mention elsewhere in the document and
    # fail the span bound even though a valid local ordered phrase exists.
    for start in range(len(doc_tokens)):
        if _light_stem(doc_tokens[start]) != first_stem:
            continue
        cursor = start + 1
        last = start
        matched = True
        window_end = min(len(doc_tokens), start + limit)
        for token in eligible[1:]:
            stem = _light_stem(token)
            found = None
            for i in range(cursor, window_end):
                if _light_stem(doc_tokens[i]) == stem:
                    found = i
                    break
            if found is None:
                matched = False
                break
            cursor = found + 1
            last = found
        if matched and (last - start + 1) <= limit:
            return True
    # Fallback for a nominalised phrase that spans a whole document/turn
    # (`the delivery partner decision`, `the cold-chain rules as operational
    # preferences`): the eligible tokens are still in SOURCE ORDER, just
    # farther apart than the local window. A scrambled phrase fails this order
    # check as well.
    cursor = 0
    for token in eligible:
        stem = _light_stem(token)
        found = None
        for i in range(cursor, len(doc_tokens)):
            if _light_stem(doc_tokens[i]) == stem:
                found = i
                break
        if found is None:
            return False
        cursor = found + 1
    return True


def _surface_grounded(surface: str, index: RawSourceIndex) -> tuple[bool, str]:
    norm = _norm_grounding_text(surface)
    if not norm:
        return False, "empty_surface"
    # Tier 1 — word-bounded exact match in the raw document.
    if re.search(_WORD_BOUNDED.format(re.escape(norm)), index["doc"]):
        return True, "entity_exact"
    tokens = _TOKEN_RE.findall(norm)
    if _tokens_contiguous(index["doc_tokens"], tokens):
        return True, "entity_tokens"
    # …and via the entity resolver's own canonical spelling (hyphen/spacing/
    # punctuation differences are normalization, not a phantom).
    try:
        from .entity_resolver import normalize_entity_name

        canonical = _norm_grounding_text(normalize_entity_name(surface))
        if canonical and canonical != norm and re.search(
                _WORD_BOUNDED.format(re.escape(canonical)), index["doc"]):
            return True, "entity_canonical"
    except Exception:  # noqa: BLE001, RUF100 — a gate must not raise
        pass
    # Tier 2 — legal-suffix strip: `Acme Corp` from a raw `Acme`.
    stripped = _strip_legal_suffix(norm)
    if stripped != norm and re.search(
            _WORD_BOUNDED.format(re.escape(stripped)), index["doc"]):
        return True, "entity_suffix_stripped"
    # Tier 3 — acronym ↔ expansion.
    if _acronym_matches(norm, index):
        return True, "entity_acronym"
    # Tier 4 — multi-token qualified phrase.
    content_tokens = [t for t in tokens if t not in _STOPWORDS]
    # ⛔ A QUANTITY is not the entity's identity. The corpus states "the schema
    # frozen for a year", and the recorded entity is `one-year schema freeze` —
    # the same entity, nominalised. Counting the quantity as a required token
    # rejected it (measured: T-alias/product-strategy, 1 of 46 entities, the only
    # ungrounded one in the whole recorded run). Drop digits and number words from
    # the PHRASE test; a value that IS the entity ("210 ms") still falls back to
    # the full token list below, and the telemetry gate owns that case.
    content_tokens = [t for t in content_tokens
                      if not t.isdigit() and t not in _NUMBER_WORDS]
    if not content_tokens:
        content_tokens = [t for t in tokens if t not in _STOPWORDS] or tokens
    if len(content_tokens) >= 2:
        head = content_tokens[-1]
        if ((head in _WRAPPER_HEADS or _light_stem(head) in _WRAPPER_HEAD_STEMS)
                and head not in index["token_set"]
                and _light_stem(head) not in index["stem_set"]):
            # ⛔ The wrapper head never appears: `Checkout Reliability Team`
            # invented around a real `Checkout`.
            return False, "invented_wrapper_entity"
        matched = sum(1 for t in content_tokens
                      if _light_stem(t) in index["stem_set"])
        if len(content_tokens) == 2:
            if matched == 2 and _ordered_phrase_grounded(
                    content_tokens, index):
                return True, "entity_phrase"
        elif (matched >= 1
              and matched / len(content_tokens) >= _PHRASE_GROUNDING_MIN_RATIO
              and _light_stem(content_tokens[0]) in index["stem_set"]
              and _ordered_phrase_grounded(content_tokens, index)):
            return True, "entity_phrase"
    # Tier 5 — a single lowercase non-proper token of some length.
    if len(content_tokens) == 1:
        token = content_tokens[0]
        if len(token) >= 5 and _light_stem(token) in index["stem_set"]:
            return True, "entity_stem"
    return False, UNGROUNDED_ENTITY


def verify_entity_in_source(
    name: object,
    index: RawSourceIndex | None,
    *,
    alias_origins: Mapping[str, Sequence[str]] | None = None,
) -> tuple[bool, str]:
    """Does this named entity trace to an actual mention in the raw document?

    ``alias_origins`` maps a POST-normalisation name (casefolded) to the surface
    forms Stage 1 renamed it FROM. Testing those too is what stops a false
    rejection of a store-reused alias: the graph spells the entity `Acme Corp`,
    the raw turn says `Acme`, and the batch normaliser already recorded the link.

    ⛔ ``index is None`` → ``(True, "no_raw_source")``: skip cleanly.
    """
    if index is None:
        return True, "no_raw_source"
    surface = str(name or "").strip()
    if not surface:
        return False, "empty_surface"
    candidates = [surface]
    if alias_origins:
        for extra in alias_origins.get(surface.casefold(), ()) or ():
            extra = str(extra or "").strip()
            if extra and extra not in candidates:
                candidates.append(extra)
    for candidate in candidates:
        ok, reason = _surface_grounded(candidate, index)
        if ok:
            return True, reason
    return False, UNGROUNDED_ENTITY


# ── standalone operational telemetry (#15710) ──────────────────────────────
#
# Owner ruling (2026-12-09): operational minutiae must not become an entity AND
# must not become a Point — UNLESS expressed as the reason WHY something else
# holds. Raw telemetry belongs in the raw `Source`.

_SIGNAL_BUILD_RUN = re.compile(
    r"\b(?:ci\s+)?(?:build|pipeline|job|workflow|run)\s*#?\s*\d+\b")
# An issue key USUALLY carries a three-or-more-digit ordinal; a version designator
# in this product's domain usually does not. `\d{1,7}` demoted `GPT-4`, `SOC-2`,
# `Windows-11`, `iPhone-15`, `OAuth-2.0` — the `X-N` entity shape this product's
# own domain is made of — as build telemetry. ⛔ Deliberate residual: a 3+ digit
# version designator (`Windows-2000`, `Ubuntu-2404`, `GPT-100`) is still
# indistinguishable from an issue key and is still demoted, and a 1-2 digit issue
# key (`PR-42`, `ENG-12`) is now kept. No digit shape can separate the two; the
# residual is taken because losing `GPT-4`-shaped ENTITIES is the destructive
# direction and a leaked ticket line is not.
_SIGNAL_TICKET = re.compile(r"\b[a-z]{2,10}-\d{3,7}\b")
_SIGNAL_CLOCK = re.compile(r"\b\d{1,2}:\d{2}:\d{2}\b")
_SIGNAL_TEST_COUNTS = re.compile(
    r"\b\d+\s+(?:tests?|specs?|cases?|checks?)\b"
    r"(?:\s+(?:passed|failed|skipped|errors?|green|ok|red))?")
_SIGNAL_CI_STATUS = re.compile(
    r"\b(?:lint|typecheck|types?|build|ci|tests?|deploy)\s+"
    r"(?:ok|passed|failed|green|clean|red|succeeded)\b")
_SIGNAL_METRIC_UNIT = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|us|ns)\b")

#: Families 1-5 are telemetry on their own. Family 6 (a bare latency number) is
#: NOT — a real p95 can be a legitimate business value, so it only counts when
#: it co-occurs with one of the others.
_SIGNAL_FAMILIES: tuple[tuple[str, re.Pattern], ...] = (
    ("build_run", _SIGNAL_BUILD_RUN),
    ("ticket_ref", _SIGNAL_TICKET),
    ("clock_hms", _SIGNAL_CLOCK),
    ("test_counts", _SIGNAL_TEST_COUNTS),
    ("ci_check_status", _SIGNAL_CI_STATUS),
    ("bare_metric_unit", _SIGNAL_METRIC_UNIT),
)

#: A durable business value that merely LOOKS like telemetry stays: a personal
#: best, an SLO/target, a price, a deadline, a policy, an incident, a regression.
#: This is the hard-negative list — the escape the over-block would otherwise
#: cause (`5K time is 27:12`, `p95 SLO is 250 ms`).
_DURABLE_SUBJECT_RE = re.compile(
    r"\b(?:target|slo|sla|price|budget|deadline|freeze|policy|incident|"
    r"outage|regression|spiked|degraded|causes?|personal\s+best|record|cost)\b"
    # Standard/version designators are `letters-digits`, structurally identical
    # to an issue key, so the ticket regex cannot separate them (`ISO-27001`,
    # `RFC-7231`, `GDPR-2016`, `EN-62304`). The STRUCTURAL discriminator is the
    # ordinal that follows the designator: `ISO-27001` is durable, `TICKET-4471`
    # is not, and a bare designator word is never an escape on its own.
    # `en` is JOINED-only (never `\ben\b` plus a space): Spanish "en 2016" and
    # "compilado en 250 ms" are not standard designators, and a bare-word list
    # here would silently stop demoting telemetry in any Spanish sentence.
    r"|\b(?:iso|iec|rfc|soc|gdpr|nist|hipaa|pci|ieee)[-_/ ]?\d"
    r"|\ben[-_/]\d")

#: Inline causal/decision framing. Telemetry wrapped in one of these is the
#: REASON for a decision, which the owner ruling explicitly keeps.
_CAUSAL_RE = re.compile(
    r"\b(?:because|since|therefore|thus|hence|so\s+that|proves|proven|"
    r"confirms|confirmed|unblocks|unblocked|approved|approves|decided\s+to|"
    r"decision|ready\s+to\s+ship|shipped|ship|rolled\s+back|reverted|"
    r"blocked|blocks)\b")

#: A pure single-status CI log line, e.g. `lint ok`, `build #812 passed`.
_PURE_STATUS_RE = re.compile(
    r"^(?:ci\s+)?(?:lint|typecheck|build|ci|tests?|deploy)\s+"
    r"(?:ok|passed|failed|green|clean|red|succeeded)$")

#: What a claim must CONTAIN to be more than telemetry: a decision, a problem,
#: a lesson, an impact. Presence of one of these is substance, not noise.
_SUBSTANCE_RE = re.compile(
    r"\b(?:decid(?:e|ed|es|ing)|decision|chose|choose|plan(?:ned|s)?|"
    r"strategy|strategic|risk(?:s|ed)?|problem|issue|bug|cause|caused|"
    r"root\s+cause|lesson|learned|insight|impact|affect(?:s|ed)?|"
    r"customer|user|revenue|churn|growth|quality|reliab(?:le|ility)|"
    r"approve(?:d|s)?|reject(?:ed)?|reason|why|conclusion|"
    # an ACTION taken BECAUSE of the telemetry is the epistemic payload the
    # owner ruling keeps ("We shipped release 2.4 because CI build #812 passed")
    r"ship(?:s|ped)?|releas(?:e|ed|es|ing)|rollout|rolled\s+out|launch(?:ed)?|"
    r"migrat(?:e|ed|es|ion)|deploy(?:ed|ment|s)?|fix(?:ed|es)?|patch(?:ed)?)\b")


def _minutiae_signals(norm_text: str) -> set[str]:
    """Which telemetry families this text carries (casefolded, normalized)."""
    return {name for name, pattern in _SIGNAL_FAMILIES
            if pattern.search(norm_text)}


def is_minutiae_entity(name: object, *, allow_durable: bool = True) -> bool:
    """Is this entity NAME bare operational telemetry rather than a thing?

    `build #812`, `TICKET-4471`, `14:32:07`, `210 ms`, `214 tests`, `lint ok` —
    each is about a run, not about the business. ``allow_durable`` keeps a value
    that names a durable subject (`p95 SLO 250 ms`) out of the telemetry net.
    """
    norm = _norm_grounding_text(name)
    if not norm:
        return False
    if allow_durable and _DURABLE_SUBJECT_RE.search(norm):
        return False
    signals = _minutiae_signals(norm)
    if not signals:
        return False
    # A bare telemetry TOKEN (the name is the telemetry, nothing else).
    return len(_TOKEN_RE.findall(norm)) <= 6


def _operator_partners(item_texts: set[str], operators: object) -> list[str]:
    """The endpoints an operator joins to the given item texts."""
    partners: list[str] = []
    if not isinstance(operators, list):
        return partners
    for op in operators:
        if not isinstance(op, Mapping):
            continue
        endpoints: list[str] = []
        for key in ("src", "dst"):
            value = str(op.get(key) or "").strip()
            if value:
                endpoints.append(value)
        for key in ("target_edge", "target"):
            target = op.get(key)
            if isinstance(target, Mapping):
                for key in ("src", "dst"):
                    value = str(target.get(key) or "").strip()
                    if value:
                        endpoints.append(value)
        if not endpoints:
            continue
        norms = {_norm_grounding_text(e) for e in endpoints}
        if norms & item_texts:
            partners.extend(e for e in endpoints
                            if _norm_grounding_text(e) not in item_texts)
    return partners


def _is_telemetry_without_event_escape(
    item: Mapping,
    *,
    operators: object = None,
) -> bool:
    """Is ``item`` standalone operational telemetry ignoring hatch (c)?

    Evaluates telemetry dominance, durable-subject hard negatives, inline
    causal/substance framing (hatch b), and non-telemetry operator partners
    (hatch a). Keeping this independent of ``events`` lets hatch (c) judge
    whether a candidate decision/approval event is substantive on its own
    merits — order-independently and without mutual-rescue cycles (#15751).
    """
    content = _norm_grounding_text(item.get("content") or item.get("name"))
    if not content:
        return False
    if _DURABLE_SUBJECT_RE.search(content):
        return False
    signals = _minutiae_signals(content)
    families_1_5 = signals - {"bare_metric_unit"}
    dominated = len(families_1_5) >= 2 or bool(_PURE_STATUS_RE.match(content))
    if not dominated:
        return False
    # Condition 2 — does it BEAR on something?
    # (b) inline causal/decision framing over substance that is not itself
    # telemetry: strip the telemetry tokens and see whether substance remains.
    if _CAUSAL_RE.search(content) and _SUBSTANCE_RE.search(content):
        return False
    stripped = content
    for _name, pattern in _SIGNAL_FAMILIES:
        stripped = pattern.sub(" ", stripped)
    stripped = " ".join(stripped.split())
    if _SUBSTANCE_RE.search(stripped) and len(_distinctive(
            _TOKEN_RE.findall(stripped))) >= 3:
        return False
    # (a) an operator joins it to a surviving, non-telemetry item.
    item_texts = {content}
    for key in ("content", "name"):
        value = _norm_grounding_text(item.get(key))
        if value:
            item_texts.add(value)
    partners = _operator_partners(item_texts, operators)
    for partner in partners:
        partner_norm = _norm_grounding_text(partner)
        if not partner_norm:
            continue
        if not _minutiae_signals(partner_norm):
            return False
    return True


def is_standalone_minutiae_point(
    point: Mapping,
    *,
    operators: object = None,
    events: Sequence[Mapping] = (),
) -> bool:
    """Is this POINT standalone operational telemetry with no epistemic bearing?

    TWO conditions must both hold for the point to be blocked:

    1. **Telemetry-dominated** — ≥2 signal families from 1-5, or a pure
       single-status CI log line.
    2. **No epistemic bearing** — none of three escape hatches fires:

       a. an ``IMPL``/``NAND``/``MITIGATES``/``coherence`` operator joins it to a
          surviving non-telemetry item;
       b. inline causal/decision framing (`because`/`decided to`/`shipped`…) wraps
          a non-telemetry clause;
       c. a **substantive** ``decision``/``humanApproval``/``approval`` Event
          (non-empty and not itself standalone telemetry under conditions 1 and
          2a–2b) shares a non-minutiae entity with it (#15751). This is an
          order-independent OTHER-item escape: an item can never be its own
          escape, and two telemetry decision events cannot mutually rescue each
          other.

    A durable subject (`target`, `slo`, `price`, `deadline`, `incident`,
    `regression`, …) is a hard negative: it is business knowledge, never noise.
    """
    if not _is_telemetry_without_event_escape(point, operators=operators):
        return False
    # (c) a substantive decision/approval Event sharing a non-minutiae entity.
    names = {_norm_grounding_text(n) for n in (point.get("about_entities") or ())
             if str(n or "").strip()}
    names = {n for n in names if n and not is_minutiae_entity(n)}
    if names:
        for event in events:
            if not isinstance(event, Mapping) or event is point:
                continue
            kind = str(event.get("eventKind") or "").strip().casefold()
            if kind not in {"decision", "humanapproval", "approval"}:
                continue
            event_content = _norm_grounding_text(
                event.get("content") or event.get("name"))
            if not event_content:
                continue
            event_names = {_norm_grounding_text(n)
                           for n in (event.get("about_entities") or ())}
            if not (names & event_names):
                continue
            if not _is_telemetry_without_event_escape(
                    event, operators=operators):
                return False
    return True


# ── the test over one batch ────────────────────────────────────────────────

#: Sentinel used by the scoped-abstention arms to say "keep the batch, say why".
_KEEP_ALL = "keep_all"


def _stats_skeleton(rows: int, points: int, events: int) -> dict:
    return {
        "entities": rows, "admitted": 0, "entities_demoted": 0,
        "not_typed": 0, "not_declared": 0, "abstained": None,
        # #15710 additive buckets — each a distinct failure, never flattened
        # into `demoted`'s total without its own name.
        "ungrounded_entity": 0, "minutiae_entity": 0,
        "claim_shaped_entity": 0, "session_placeholder": 0,
        "bare_kind_echo": 0, "bare_ticket_ref": 0,
        "code_symbol_no_declared_kind": 0, "reclassified_code_symbol": 0,
        "points": points, "points_admitted": 0, "points_demoted": 0,
        "ungrounded_quote": 0, "standalone_minutiae_points": 0,
        "standalone_minutiae_events": 0,
        "points_missing_quote": 0, "events_missing_quote": 0,
        "events": events, "events_admitted": 0, "events_demoted": 0,
        "ungrounded_event_quote": 0,
        "transcript_in_prompt": True,
    }


def _mentions_entity(item: Mapping, name: str, kind: str) -> bool:
    """Collect evidence before the writer prunes slots for demoted entities."""
    if any(str(n).strip().casefold() == name for n in item.get("about_entities") or ()):
        return True
    # An event-role slot names Event content, never an entity.
    for role in ("subject", "object"):
        for ref in _role_entries(item.get("slots"), role):
            ref_name, ref_kind, _ = _entry_fields(ref)
            if kind and ref_name.casefold() == name and _normalize_kind(ref_kind) == kind:
                return True
    return False


def _demoted_entity(
    entity: Mapping, verdict: str, reason: str, embed_list: Mapping,
    source: str | None,
) -> dict:
    """One demoted mention — quote, source, what it supports, and WHY.

    The ``verdict`` is the class (``not_typed`` / ``not_declared`` /
    ``ungrounded_entity`` / ``standalone_minutiae`` / the kind-hygiene drop
    reasons ``bare_kind_echo`` / ``bare_ticket_ref`` /
    ``code_symbol_no_declared_kind``); ``reason`` is the tier that decided it,
    so a reader never has to re-run the check to know which.
    """
    name = str(entity.get("name") or "").strip()
    kind = _normalize_kind(entity.get("kind"))
    quote = ""
    supports: list[dict] = []
    for section in ("points", "events"):
        for item in embed_list.get(section) or ():
            if not isinstance(item, Mapping):
                continue
            if not _mentions_entity(item, name.casefold(), kind):
                continue
            content = str(item.get("content") or "").strip()
            if not quote:
                quote = str(item.get("quote") or content)[:QUOTE_MAX]
            if content:
                supports.append({"section": section,
                                 "content": content[:QUOTE_MAX],
                                 "point_id": item.get("id")
                                 or item.get("point_id")})
    return {
        "section": "entities",
        "name": name,
        "kind": str(entity.get("kind") or ""),
        "verdict": verdict,
        "reason": reason,
        "quote": quote,
        "source": source,
        "supports": supports,
        "_full_content": name,
    }


def _demoted_item(
    section: str, item: Mapping, verdict: str, reason: str,
    source: str | None,
) -> dict:
    """One demoted point/event. Keeps the FULL content for operator pruning."""
    content = str(item.get("content") or "").strip()
    return {
        "section": section,
        "name": content[:QUOTE_MAX],
        "kind": str(item.get("pointKind") or item.get("eventKind") or ""),
        "verdict": verdict,
        "reason": reason,
        "quote": str(item.get("quote") or "")[:QUOTE_MAX],
        "source": source,
        "supports": [],
        "_full_content": content,
    }


def _assess_points_events(
    embed_list: Mapping,
    index: RawSourceIndex | None,
    stats: dict,
    source: str | None,
    *,
    transcript_in_prompt: bool,
) -> tuple[list, list, list]:
    """Ground + telemetry-gate the claim/event layers.

    Runs BEFORE the entity pass on purpose: a surviving decision Event is one of
    the telemetry escape hatches, and an entity is only worth grounding against a
    batch whose claims already survived.
    """
    points = [p for p in (embed_list.get("points") or ())
              if isinstance(p, Mapping)]
    events = [e for e in (embed_list.get("events") or ())
              if isinstance(e, Mapping)]
    demoted: list[dict] = []
    if index is None:
        # No raw source supplied → grounding does not run (back-compat).
        stats["points_admitted"] = len(points)
        stats["events_admitted"] = len(events)
        return list(points), list(events), demoted

    kept_points: list[Mapping] = []
    for point in points:
        ok, reason = verify_quote_in_source(
            point.get("quote"), point.get("content"), index,
            is_event=False, transcript_in_prompt=transcript_in_prompt)
        if ok:
            kept_points.append(point)
            if reason == "missing_quote":
                stats["points_missing_quote"] += 1
        else:
            stats["ungrounded_quote"] += 1
            demoted.append(_demoted_item("points", point, reason, reason, source))
    kept_events: list[Mapping] = []
    for event in events:
        ok, reason = verify_quote_in_source(
            event.get("quote"), event.get("content"), index,
            is_event=True, transcript_in_prompt=transcript_in_prompt)
        if ok:
            kept_events.append(event)
            if reason == "missing_quote":
                stats["events_missing_quote"] += 1
        else:
            stats["ungrounded_event_quote"] += 1
            demoted.append(
                _demoted_item("events", event, reason, reason, source))

    # Telemetry gate. The EVENTS are gated FIRST: hatch (c) is an escape onto a
    # SURVIVING decision/approval Event, so a point may not be rescued by an
    # event this same pass demotes — that would report one telemetry demotion
    # while admitting the same telemetry as a Point.
    operators = embed_list.get("operators")
    final_events: list[Mapping] = []
    for event in kept_events:
        # Hatch (c) is an order-independent escape onto a SUBSTANTIVE
        # decision/approval Event (#15751): an event cannot rescue itself and
        # two telemetry decision events cannot mutually rescue each other.
        if is_standalone_minutiae_point(
                event, operators=operators,
                events=[e for e in kept_events if e is not event]):
            stats["standalone_minutiae_events"] += 1
            demoted.append(_demoted_item(
                "events", event, STANDALONE_MINUTIAE,
                "telemetry-dominated with no epistemic bearing", source))
        else:
            final_events.append(event)
    final_points: list[Mapping] = []
    for point in kept_points:
        if is_standalone_minutiae_point(
                point, operators=operators, events=final_events):
            stats["standalone_minutiae_points"] += 1
            demoted.append(_demoted_item(
                "points", point, STANDALONE_MINUTIAE,
                "telemetry-dominated with no epistemic bearing", source))
        else:
            final_points.append(point)
    stats["points"] = len(points)
    stats["points_admitted"] = len(final_points)
    stats["points_demoted"] = len(points) - len(final_points)
    stats["events"] = len(events)
    stats["events_admitted"] = len(final_events)
    stats["events_demoted"] = len(events) - len(final_events)
    return final_points, final_events, demoted


def _keep_all(rows, points, events, stats, applied=False, **record) -> dict:
    """The abstention shape: keep every layer unchanged, say why."""
    stats["admitted"] = len(rows)
    stats["points_admitted"] = len(points)
    stats["events_admitted"] = len(events)
    return {
        "admitted": list(rows),
        "admitted_points": list(points),
        "admitted_events": list(events),
        "demoted": [],
        "stats": stats,
        "applied": applied,
        **record,
    }


def admission_test(
    embed_list: Mapping,
    *,
    universe: frozenset[str] | None = None,
    source: str | None = None,
    edus: Sequence[Mapping] | None = None,
    alias_origins: Mapping[str, Sequence[str]] | None = None,
    transcript_in_prompt: bool = True,
) -> dict:
    """Run the admission test over one batch.

    Returns::

        {
          "admitted":        [ entity rows, unchanged ],
          "admitted_points": [ point rows that survived grounding + telemetry ],
          "admitted_events": [ event rows that survived ],
          "demoted":         [ {section, name, kind, verdict, reason, quote,
                                source, supports, _full_content} ],
          "stats":           {entities, admitted, entities_demoted, not_typed,
                              not_declared, ungrounded_entity, minutiae_entity,
                              claim_shaped_entity, bare_kind_echo,
                              bare_ticket_ref, code_symbol_no_declared_kind,
                              reclassified_code_symbol,
                              points, points_admitted, points_demoted,
                              ungrounded_quote, standalone_minutiae_points,
                              standalone_minutiae_events,
                              events, events_admitted, events_demoted,
                              ungrounded_event_quote, transcript_in_prompt,
                              abstained},
          "applied":         bool,   # False = the test abstained
          "warnings":        [...],
        }

    ⛔ **Back-compat contract.** ``edus is None`` (the planner/legacy callers that
    pass no raw source) SKIPS grounding and the telemetry gate entirely — those
    callers get exactly the pre-``#15710`` kind-only admission. When ``edus`` is
    supplied (the real capture path always supplies it), grounding ALWAYS runs.

    ⛔ **Scoped abstention.** An unreadable universe or an unreadable pack catalog
    → the premise is absent, so every layer is kept and ``applied`` is ``False``.
    A batch where NOT ONE entity types into a declared kind → the ENTITY layer is
    kept (no kind-based entity demotions; shape-hygiene drops still land) while
    the claim/event decisions already taken STAND; ``applied`` is ``False`` only
    when there were none. But a positive
    grounding/telemetry finding is evidence, not uncertainty: the test never
    abstains to suppress ``ungrounded_entity`` / ``ungrounded_quote`` /
    ``standalone_minutiae``.
    """
    rows = [e for e in (embed_list.get("entities") or ())
            if isinstance(e, Mapping)]
    raw_points = [p for p in (embed_list.get("points") or ())
                  if isinstance(p, Mapping)]
    raw_events = [e for e in (embed_list.get("events") or ())
                  if isinstance(e, Mapping)]
    stats = _stats_skeleton(len(rows), len(raw_points), len(raw_events))
    stats["transcript_in_prompt"] = bool(transcript_in_prompt)
    warnings: list[str] = []

    if not rows and not raw_points and not raw_events:
        stats["abstained"] = "the batch named no entities"
        return _keep_all(rows, raw_points, raw_events, stats,
                         abstained=stats["abstained"], warnings=warnings)

    if universe is None:
        universe = declared_kind_universe()
    if not universe:
        stats["abstained"] = "the declared kind universe could not be read"
        warnings.append(
            "admission test abstained: no declared kind universe could be read, "
            "so every entity was kept — a gate that cannot see the declarations "
            "must not delete the graph")
        return _keep_all(rows, raw_points, raw_events, stats,
                         abstained=stats["abstained"], warnings=warnings)
    if getattr(universe, "packs_read", True) is False:
        # ⛔ THE ONE FAILURE THE EMPTY-SET ARM CANNOT SEE. Core's kinds are
        # compiled in, so an unreadable PACK catalog still yields a non-empty
        # universe — and grading against it would demote every pack-typed mention
        # as `not_declared`, i.e. blame the extractor for a read that failed.
        stats["abstained"] = ("the pack catalog could not be read — only core "
                              "kinds were visible")
        warnings.append(
            "admission test abstained: the PACK catalog could not be read, so "
            "only core kinds were visible — every entity was kept, because "
            "'no installed pack declares this kind' is not a claim this run can "
            "make")
        return _keep_all(rows, raw_points, raw_events, stats,
                         abstained=stats["abstained"], warnings=warnings)

    index = build_raw_source_index(edus)

    # ── claims/events first (a surviving decision Event is a telemetry escape) ──
    admitted_points, admitted_events, demoted_items = _assess_points_events(
        embed_list, index, stats, source,
        transcript_in_prompt=transcript_in_prompt)

    # ── entities second ──
    admitted: list[Mapping] = []
    demoted_entities: list[tuple[Mapping, str, str]] = []
    hygiene_drops: list[tuple[Mapping, str, str]] = []
    _hygiene_dropped: set[int] = set()
    declared_count = 0
    _core_kinds = _core_concept_kinds()
    for _idx, entity in enumerate(rows):
        hygiene_action, hygiene_kind, hygiene_reason = apply_spine_kind_hygiene(
            entity.get("name"), entity.get("kind"), universe=universe)
        if hygiene_action == "drop":
            hygiene_drops.append((entity, hygiene_reason, hygiene_reason))
            stats[hygiene_reason] = stats.get(hygiene_reason, 0) + 1
            _hygiene_dropped.add(_idx)
            continue
        if hygiene_action == "reclassify":
            entity = {**entity, "kind": hygiene_kind}
            stats["reclassified_code_symbol"] += 1
        kind_verdict = classify_kind(entity.get("kind"), universe)
        if kind_verdict != DECLARED:
            demoted_entities.append((entity, kind_verdict, kind_verdict))
            continue
        declared_count += 1
        name = entity.get("name")
        if index is not None:
            grounded, reason = verify_entity_in_source(
                name, index, alias_origins=alias_origins)
            if not grounded:
                demoted_entities.append((entity, UNGROUNDED_ENTITY, reason))
                stats["ungrounded_entity"] += 1
                continue
            # The claim-shape gate lives inside the grounding block so the
            # documented `edus is None` back-compat contract (kind-only
            # admission) is preserved; `edus` is always supplied on the real
            # capture path.
            _full_kind, _local_kind = _spellings(entity.get("kind"))
            _kind_prefix = (_full_kind.split(":", 1)[0]
                            if ":" in _full_kind else "")
            if _kind_prefix and _kind_prefix != "core":
                _is_pack_kind = True
            elif not _core_kinds:
                # Vocabulary unreadable: fail CLOSED (gate applies), never
                # silently skip the gate for every entity.
                _is_pack_kind = False
            else:
                _is_pack_kind = (_full_kind not in _core_kinds
                                 and _local_kind not in _core_kinds)
            shape = None
            if not _is_pack_kind and _local_kind == "indicator":
                shape = _indicator_shape(_norm_grounding_text(name), index)
            # A threshold like "Requests under 250 ms" carries the same unit
            # signal as telemetry. Keep all other telemetry checks.
            if is_minutiae_entity(name) and not (
                    shape == "window"
                    and _minutiae_signals(_norm_grounding_text(name)) == {"bare_metric_unit"}):
                demoted_entities.append((entity, STANDALONE_MINUTIAE,
                                         "bare operational telemetry"))
                stats["minutiae_entity"] += 1
                continue
            if (not _is_pack_kind and (source or "").startswith("session:")
                    and " ".join(str(name).casefold().split()) in _SESSION_PLACEHOLDERS):
                from tortoise.kind_layers import declares_subject

                if declares_subject(entity.get("kind")):
                    demoted_entities.append((entity, SESSION_PLACEHOLDER,
                                             "generic session participant"))
                    stats["session_placeholder"] += 1
                    continue
            if not _is_pack_kind and (
                    is_claim_shaped_entity_name(name) or shape == "reading"):
                demoted_entities.append((entity, CLAIM_SHAPED_ENTITY,
                                         "claim-shaped entity name"))
                stats["claim_shaped_entity"] += 1
                continue
        admitted.append(entity)

    if declared_count == 0:
        # ⛔ THE PREMISE IS ABSENT FOR THE ENTITY LAYER: not one entity in this
        # batch types into a declared kind. Either the vocabulary did not load
        # or the whole batch is untyped, and from here the two are
        # indistinguishable — so the ENTITY layer is kept whole instead of being
        # deleted. A kind-hygiene DROP is a shape verdict, not a kind verdict
        # (no vocabulary was consulted), so it stands on its own; only the
        # rows hygiene left alone are kept.
        # ⛔ ENTITY LAYER ONLY, and the flag that used to decide this was the
        # bug: it was seeded from the CLAIM demotion list, so ONE unrelated
        # ungrounded claim turned this abstention into "every mention demoted,
        # `not_typed`" and deleted an entity layer the test had just called
        # unjudgeable (`#15747` review, P1). Calling `_keep_all` over every layer
        # instead would be the same defect from the other side: it restores the
        # claims this run just demoted, i.e. it suppresses a positive
        # grounding/telemetry finding by abstaining — which the module docstring
        # forbids. The claim/event decisions were taken against a raw source that
        # IS present, so they stand.
        admitted = [e for i, e in enumerate(rows) if i not in _hygiene_dropped]
        demoted_entities = []
        if admitted:
            stats["abstained"] = (
                "not one entity in this batch types into a declared kind")
            _kept_note = (
                "every other entity was kept" if hygiene_drops
                else "every entity was kept"
            )
            warnings.append(
                "admission test abstained: no entity in this batch carried a "
                "declared concept kind, which is indistinguishable from an "
                "unreadable kind vocabulary — " + _kept_note + " (the claim/"
                "event layer's own decisions stand, they were judged against a "
                "present source)")
        elif hygiene_drops:
            warnings.append(
                "admission test: every entity in this batch was a shape-noise "
                "mention (bare ticket ref / bare kind echo / code symbol with "
                "no declared code kind); none kept")
        if not demoted_items and not hygiene_drops:
            return _keep_all(rows, raw_points, raw_events, stats,
                             abstained=stats["abstained"], warnings=warnings)

    demoted_entities = demoted_entities + hygiene_drops
    for _entity, verdict, _reason in demoted_entities:
        if verdict == NOT_TYPED:
            stats["not_typed"] += 1
        elif verdict == NOT_DECLARED:
            stats["not_declared"] += 1

    demoted = [
        _demoted_entity(entity, verdict, reason, embed_list, source)
        for entity, verdict, reason in demoted_entities
    ] + demoted_items

    stats["admitted"] = len(admitted)
    stats["entities_demoted"] = len(demoted_entities)
    if demoted_entities:
        by_kind = ", ".join(sorted({v for _e, v, _r in demoted_entities}))
        warnings.append(
            f"admission test: {len(demoted_entities)} of {len(rows)} mention(s) "
            f"were demoted ({by_kind}) and kept in `demoted`, not as nodes: "
            + ", ".join(sorted(str(e.get("name")) for e, _v, _r in demoted_entities
                               if e.get("name"))[:8]))
    if stats["points_demoted"]:
        warnings.append(
            f"admission test: {stats['points_demoted']} point(s) demoted — "
            f"{stats['ungrounded_quote']} ungrounded quote(s), "
            f"{stats['standalone_minutiae_points']} standalone telemetry; the "
            "raw text remains in Source")
    if stats["points_missing_quote"] or stats["events_missing_quote"]:
        warnings.append(
            f"admission test: {stats['points_missing_quote']} point(s) / "
            f"{stats['events_missing_quote']} event(s) carried NO quote, so there "
            "was nothing to ground — kept as a prompt-contract gap "
            "(`missing_quote`), never demoted on the claim's own synthesis")
    if stats["events_demoted"]:
        warnings.append(
            f"admission test: {stats['events_demoted']} event(s) demoted — "
            f"{stats['ungrounded_event_quote']} ungrounded quote(s), "
            f"{stats['standalone_minutiae_events']} standalone telemetry; the "
            "raw text remains in Source")

    return {
        "admitted": admitted,
        "admitted_points": admitted_points,
        "admitted_events": admitted_events,
        "demoted": demoted,
        "stats": stats,
        "applied": True,
        "warnings": warnings,
    }


def admit_entities(
    embed_list: Mapping,
    *,
    universe: frozenset[str] | None = None,
    source: str | None = None,
    edus: Sequence[Mapping] | None = None,
    alias_origins: Mapping[str, Sequence[str]] | None = None,
    transcript_in_prompt: bool = True,
) -> dict:
    """Stage 4's entry point: the test, plus the entity list to materialise.

    Returns the same record shape as :func:`admission_test` plus ``entities`` —
    the list the write path should use. When the test abstained, ``entities`` is
    the batch's own list, unchanged (see the module docstring's "abstain, never
    destroy").

    The signature is BACKWARD COMPATIBLE: every pre-``#15710`` caller keeps its
    behaviour, because ``edus=None`` skips grounding and the telemetry gate.
    """
    result = admission_test(
        embed_list, universe=universe, source=source, edus=edus,
        alias_origins=alias_origins, transcript_in_prompt=transcript_in_prompt)
    result["entities"] = result["admitted"]
    return result
