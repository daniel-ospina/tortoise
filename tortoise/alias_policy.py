"""Bounded, proper-name-only alias admission and union — ONE policy, no second list.

``#15708`` (Wave 2 of ``#14910``) gives an entity (``Object``/``Subject``) a durable
``aliases[]`` of the proper-name variants that resolve to it, and gives a
user-forced merge (entity OR ``Point``) an explicit alias carrying the merged-away
name/text. This module is the single place that decides:

* **what may become an alias at all** — a genuine proper-name variant (legal-form
  or formatting variant, acronym/abbreviation, an explicit in-text equivalence, or
  a confirmed merge), and NEVER a generic description, role, or pronoun
  (``"the vendor"``, ``"our main tool"``, ``"the CEO"``, ``"they"``).
  A definite description has no rigid designation, so admitting one as an alias
  makes the entity answer for a phrase any number of other entities could carry —
  and in Tortoise that is not cosmetic: ``entity_verdict`` lets
  ``mention_is_alias`` stand down the ``identifier_conflict``, ``date_conflict``,
  ``kind_conflict`` and ``group_join`` vetoes, so a generic alias widens the
  merge door itself.
* **how many, and how long** — a bounded array, so an unbounded re-mention stream
  cannot turn one node into a token dumping ground.
* **how two writers combine** — a union, never a clobber (``ON MATCH`` in
  FalkorDB and Postgres both used to overwrite ``aliases`` on re-upsert).
* **what the search index reads** — :func:`derive_alias_text`, one flat string
  derived deterministically from the array, because FalkorDB's RediSearch does
  not index array-valued properties (``#5444``); the flat mirror closes that
  blindness while ``$k IN n.aliases`` keeps the exact-lookup contract.

Design notes that are load-bearing rather than decorative:

* **The legal-form set lives HERE** and is re-exported as
  ``batch_normalise.CORPORATE_SUFFIXES`` for back-compat. Two suffix sets for one
  value is how ``Acme Corp`` grounds on one path and not another.
* **The identifier / date conflict test uses ``entity_verdict.skeleton``**, whose
  whole purpose is to make that veto precise: the rule is not *"the tokens
  disagree"* but *"they disagree AND nothing else does"* — so ``Acme`` and
  ``Acme Corp`` pass while ``billing v2 ledger`` and ``billing v3 ledger`` do not.
* **This module never invents a name.** Every function returns a normalised
  projection of what the caller supplied; nothing is synthesised from a fold.
* **User-forced merges pass ``filter_generic=False``.** The generic admission rule
  governs AUTOMATIC capture, where the alternative to refusal is a plausible
  invention. A user who explicitly merges two nodes has stated the equivalence, and
  losing the wording they merged away is the defect this issue exists to fix.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .entity_resolver import normalize_entity_name

#: How many aliases one entity may carry. Bounded on purpose (see the module
#: docstring): every alias is a lookup key, and an unbounded array is unbounded
#: ``$k IN n.aliases`` work on the hot resolution path.
MAX_ENTITY_ALIASES = 16
#: Longest single entity alias. A proper-name variant is a name, not a sentence.
MAX_ENTITY_ALIAS_CHARS = 120
#: Most words in a single entity alias. ``"the quarterly revenue recognition
#: policy for the north american region"`` is a description, never a name.
MAX_ENTITY_ALIAS_WORDS = 8
#: How many merged-away texts one ``Point`` may keep. A user-forced merge is a
#: deliberate act, but "unbounded" is still how a node becomes a corpus.
MAX_POINT_MERGE_ALIASES = 8
#: Longest single ``Point`` merge alias — a merged-away claim is verbatim text,
#: so the bound is generous; it exists to stop a whole document being parked here.
MAX_POINT_ALIAS_CHARS = 500

#: Legal-form suffixes the alias rule may strip. Deliberately NARROW: only
#: corporate forms, never ``group`` / ``holdings`` / ``international``, which
#: routinely denote a DIFFERENT legal entity from the bare name (``Acme Group``
#: is not automatically ``Acme``). ``#14910``'s acceptance case is ``Acme`` /
#: ``Acme Corp`` — that is what this set encodes, and nothing wider.
LEGAL_SUFFIXES: frozenset[str] = frozenset({
    "inc", "incorporated", "corp", "corporation", "co", "company",
    "ltd", "limited", "llc", "plc", "gmbh", "ag", "sa", "sas", "bv", "nv",
    "ab", "oy", "aps", "pty",
})

#: Pronouns and bare anaphora. A pronoun is not a name at all: it designates by
#: context, so a node answering to ``"they"`` answers to everything.
GENERIC_PRONOUNS: frozenset[str] = frozenset({
    "i", "me", "my", "mine", "we", "us", "our", "ours", "you", "your", "yours",
    "he", "him", "his", "she", "her", "hers", "it", "its", "they", "them",
    "their", "theirs", "this", "that", "these", "those", "who", "whom", "whose",
    "which", "what", "someone", "somebody", "something", "anyone", "anybody",
    "anything", "everyone", "everybody", "everything", "nobody", "nothing",
    "none", "one", "ones", "self", "itself", "themselves",
})

#: Determiners that open a DEFINITE DESCRIPTION (``"the vendor"``) rather than
#: name anything. Stripped before the head-noun test; a name that is ONLY a
#: determiner plus generic words is a description.
GENERIC_DETERMINERS: frozenset[str] = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "its", "their", "our",
    "your", "my", "his", "her", "some", "any", "each", "every", "no", "all",
    "both", "either", "neither", "another", "such", "same", "other",
})

#: Modifiers that describe a role or a ranking rather than designate a thing
#: (``"our main tool"``). Stripped alongside the determiners for the same test.
GENERIC_MODIFIERS: frozenset[str] = frozenset({
    "main", "primary", "secondary", "key", "important", "major", "minor",
    "big", "small", "large", "little", "new", "old", "current", "previous",
    "prior", "next", "last", "first", "second", "third", "final", "initial",
    "top", "bottom", "best", "worst", "only", "whole", "entire",
    "same", "other", "another", "various", "several", "many", "few", "own",
    "internal", "external", "local", "global", "central", "general", "specific",
})

#: Head nouns that name a ROLE or a CATEGORY, never a particular entity. A name
#: carrying proper-name evidence alongside one of these is fine (``"Acme
#: vendor"``); a name that is ONLY these words is a description and is refused.
GENERIC_HEAD_NOUNS: frozenset[str] = frozenset({
    "vendor", "supplier", "provider", "partner", "tool", "product", "service",
    "platform", "system", "solution", "approach", "method", "process",
    "workflow", "feature", "component", "module", "library", "framework",
    "database", "datastore", "server", "device", "application", "app",
    "document", "doc", "report", "dataset", "model", "agent", "bot", "api",
    "company", "organization", "organisation", "org", "business", "enterprise",
    "startup", "team", "group", "division", "department", "unit", "squad",
    "person", "people", "customer", "client", "user", "consumer", "buyer",
    "seller", "employee", "member", "manager", "director", "executive",
    "ceo", "cto", "cfo", "coo", "founder", "owner", "lead", "head", "chief",
    "project", "initiative", "program", "programme", "effort", "task",
    "item", "thing", "object", "entity", "concept", "idea", "topic", "issue",
    "problem", "risk", "opportunity", "requirement", "spec", "specification",
    "procedure", "policy", "rule", "guideline", "standard",
    "event", "meeting", "session", "call", "conversation", "thread", "message",
    "place", "location", "site", "region", "country", "city", "market",
    "industry", "sector", "segment", "category", "type", "kind", "class",
})

#: Word characters the fold keeps. The same conservative class
#: ``entity_resolver.normalize_entity_name`` reduces a name with.
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")


def strip_legal_suffix(name: str) -> str:
    """``name`` with a trailing legal-form suffix removed, or ``name`` unchanged.

    Only a KNOWN suffix is dropped, and only when something precedes it — the
    same ``len(tokens) > 1`` guard ``batch_normalise`` uses, so ``"Corp"`` alone
    is not silently emptied into a token that matches every entity.
    """
    raw = _WHITESPACE.sub(" ", str(name or "")).strip()
    if not raw:
        return ""
    parts = raw.split(" ")
    if len(parts) > 1 and parts[-1].casefold().strip(".,") in LEGAL_SUFFIXES:
        return " ".join(parts[:-1]).strip(" ,")
    return raw


def _fold(text: object) -> str:
    """The comparison key for two spellings — never a stored value."""
    return normalize_entity_name(text)


def entity_alias_key(text: object) -> str:
    """The policy's own comparison key for one alias spelling (public form of
    :func:`_fold`).

    Exposed because a CALLER sometimes has to ask "is this spelling already in
    the array?" with the SAME key the dedupe uses — `entity_resolver`'s
    fold-slot reservation does, and a second `casefold()` there would be a
    second rule for one question.
    """
    return _fold(text)


def _has_proper_name_evidence(text: str) -> bool:
    """Does ``text`` carry a token that could designate a particular thing?

    The rule is ONE question, and it is the one that matters: is there a token the
    generic vocabulary does not already account for? ``Acme``, ``Phoenix``,
    ``IBM``, ``GPT-4`` and ``SOC-2`` all answer yes for the same reason (none of
    them is a determiner, a generic modifier, a generic head noun, or a pronoun);
    ``the vendor``, ``our main tool`` and ``the CEO`` answer no because every one
    of their tokens does.

    ⛔ There is deliberately no separate "acronym" or "carries a digit" arm: an
    earlier draft had both, and both were UNREACHABLE — any token that is not in
    the generic sets reaches the same answer first. Two dead branches behind a
    docstring claiming three admissible kinds is exactly the false contract the
    next reader re-derives against, so the vocabulary test is the whole rule.

    A capital letter is NOT evidence: every sentence-initial catalogue row says
    ``"The vendor"``, and sentence position is not identity.
    """
    for token in _WORD.findall(text):
        folded = token.casefold()
        if not folded:
            continue
        if folded in GENERIC_DETERMINERS \
                or folded in GENERIC_MODIFIERS \
                or folded in GENERIC_HEAD_NOUNS \
                or folded in GENERIC_PRONOUNS:
            # ⛔ A generic word is generic in EVERY register — `the CEO` is a role
            # whether it is spelled `ceo` or `CEO` — so the sets are checked
            # before anything else can report evidence.
            continue
        return True
    return False


def _tokens(text: str) -> list[str]:
    return [t.casefold() for t in _WORD.findall(text)]


def _is_only_generic(text: str) -> bool:
    """Is this phrase built ENTIRELY from generic words (a description)?"""
    tokens = _tokens(text)
    if not tokens:
        return True
    if all(t in GENERIC_PRONOUNS for t in tokens):
        return True
    return not _has_proper_name_evidence(text)


def is_admissible_entity_alias(
    alias: object,
    *,
    canonical_name: str | None = None,
    filter_generic: bool = True,
) -> bool:
    """May ``alias`` become an alias of the entity named ``canonical_name``?

    ``filter_generic=True`` is the AUTOMATIC admission rule (capture-time
    extraction): a generic description, a role, or a pronoun is refused, and so
    is a name whose identifier/date tokens CONFLICT with the canonical name's.
    ``filter_generic=False`` is the USER-FORCED arm: the user asserted the
    equivalence, so only the mechanical bounds (non-empty, bounded length/words,
    not the entity's own spelling) apply.
    """
    text = _WHITESPACE.sub(" ", str(alias or "")).strip()
    if not text:
        return False
    if len(text) > MAX_ENTITY_ALIAS_CHARS:
        return False
    if len(_tokens(text)) > MAX_ENTITY_ALIAS_WORDS:
        return False
    if _fold(text) == _fold(canonical_name or ""):
        # The canonical spelling is the node's `name`, not an alias of itself.
        return False
    if not filter_generic:
        return True
    if _is_only_generic(text) or _is_only_generic(strip_legal_suffix(text)):
        return False
    # A DEFINITE DESCRIPTION is not a name. Names are short and bare (`Acme`,
    # `Acme Corp`, `Project Phoenix`); a phrase that opens with a determiner and
    # runs long is the author describing a thing (`the quarterly revenue
    # recognition policy for the region`), and admitting it would make one entity
    # answer for a sentence any number of others could also be described by. The
    # bound is deliberately loose (three tokens after the determiner) so
    # `the Acme Corporation` still passes.
    tokens = _tokens(text)
    if tokens and tokens[0] in GENERIC_DETERMINERS and len(tokens) > 3:
        return False
    return not (canonical_name and _conflicts_with(text, str(canonical_name)))


def _conflicts_with(alias: str, canonical: str) -> bool:
    """Do the two spellings disagree in the IDENTIFIER or DATE class?

    The precise form of the veto (the same one ``entity_verdict`` uses, and the
    reason ``skeleton`` exists): a disagreement is a conflict only when the
    tokens differ in that class AND the rest of the name agrees. So
    ``tortoise/sdk.py`` and ``sdk.py`` are a variant (the skeletons differ), while
    ``billing v2 ledger`` and ``billing v3 ledger`` are a contradiction.
    """
    from .entity_verdict import date_tokens, identifier_tokens, skeleton

    try:
        _ids_same = identifier_tokens(alias) == identifier_tokens(canonical)
        _dates_same = date_tokens(alias) == date_tokens(canonical)
        if _ids_same and _dates_same:
            return False
        _skel_same = skeleton(alias, replace_ids=True, replace_dates=True) == \
            skeleton(canonical, replace_ids=True, replace_dates=True)
        # The names differ in more than the identifier/date class → a different
        # name, not a conflicting one (and `is_admissible` already refused the
        # generic shapes). Do not veto on it.
        return _skel_same
    except Exception:  # a policy test must never block a write
        # Cannot answer: refuse the ALIAS (the conservative direction — admitting
        # a possibly-conflicting alias widens the merge door, refusing one loses
        # only a courtesy lookup key).
        return True


def _dedupe_keep_order(items: Iterable[str]) -> list[str]:
    """Case-insensitive dedupe on the fold, first spelling wins."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = _fold(item)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def normalize_entity_aliases(
    aliases: object,
    *,
    canonical_name: str | None = None,
    filter_generic: bool = True,
    limit: int = MAX_ENTITY_ALIASES,
) -> list[str]:
    """The admitted, deduped, capped alias list for an ``Object``/``Subject``.

    ``aliases`` may be a single string or any iterable of strings; a bare string
    is NEVER iterated character-wise (that bug manufactured one "alias" per
    character on the survivor in ``apply_entity_merge`` and is pinned by
    ``test_entity_identity``).
    """
    if aliases is None:
        return []
    if isinstance(aliases, str):
        candidates: list[str] = [aliases]
    elif isinstance(aliases, Iterable):
        candidates = [a for a in aliases if isinstance(a, str)]
    else:
        return []
    admitted = [
        _WHITESPACE.sub(" ", a).strip() for a in candidates
        if is_admissible_entity_alias(
            a, canonical_name=canonical_name, filter_generic=filter_generic)
    ]
    return _dedupe_keep_order(admitted)[:max(0, limit)]


def normalize_point_merge_aliases(
    aliases: object,
    *,
    canonical_content: str | None = None,
    limit: int = MAX_POINT_MERGE_ALIASES,
) -> list[str]:
    """The admitted, deduped, capped alias list for a ``Point``'s forced merge.

    Only USER-FORCED merges produce these (``approve_merge(..., target_id=…)`` or
    a queued dedup candidate the reviewer confirms). Automatic paraphrase folding
    writes ZERO aliases: each source's verbatim quote already rides its
    ``extractedFrom`` edge, and accumulating paraphrases on the claim is the
    bloat the owner ruling refuses.
    """
    if aliases is None:
        return []
    if isinstance(aliases, str):
        candidates: list[str] = [aliases]
    elif isinstance(aliases, Iterable):
        candidates = [a for a in aliases if isinstance(a, str)]
    else:
        return []
    canonical_key = _fold(canonical_content or "")
    out: list[str] = []
    for a in candidates:
        text = _WHITESPACE.sub(" ", a).strip()
        if not text or len(text) > MAX_POINT_ALIAS_CHARS:
            continue
        if canonical_key and _fold(text) == canonical_key:
            continue
        out.append(text)
    return _dedupe_keep_order(out)[:max(0, limit)]


def union_entity_aliases(
    existing: object,
    incoming: object,
    *,
    canonical_name: str | None = None,
    filter_generic: bool = True,
    limit: int = MAX_ENTITY_ALIASES,
) -> list[str]:
    """Union of two alias collections, existing spellings first.

    This is the function every ``ON MATCH`` path calls: a re-mention must ADD to
    what the survivor already answers to, never replace it. Re-normalising the
    EXISTING side is deliberate — it is how a pre-policy array (or one written by
    a caller who reached ``update_entity(aliases=…)`` directly) is repaired on the
    next touch rather than kept forever.
    """
    left = normalize_entity_aliases(
        existing, canonical_name=canonical_name,
        filter_generic=filter_generic, limit=limit)
    right = normalize_entity_aliases(
        incoming, canonical_name=canonical_name,
        filter_generic=filter_generic, limit=limit)
    return _dedupe_keep_order(left + right)[:max(0, limit)]


def union_point_merge_aliases(
    existing: object,
    incoming: object,
    *,
    canonical_content: str | None = None,
    limit: int = MAX_POINT_MERGE_ALIASES,
) -> list[str]:
    """Union of two ``Point`` forced-merge alias collections, existing first."""
    left = normalize_point_merge_aliases(
        existing, canonical_content=canonical_content, limit=limit)
    right = normalize_point_merge_aliases(
        incoming, canonical_content=canonical_content, limit=limit)
    return _dedupe_keep_order(left + right)[:max(0, limit)]


def derive_alias_text(aliases: object) -> str | None:
    """The flat searchable mirror of ``aliases`` — one space-joined string.

    FalkorDB's RediSearch does not index array-valued properties (``#5444``), so
    a ``FULLTEXT``/``to_tsvector`` field over ``aliases`` alone indexes NOTHING.
    ``_aliasText`` is derived deterministically from the array on every write and
    every replay fold, which closes that gap without giving up the exact
    ``$k IN n.aliases`` lookup the identity contract is built on.

    ``None`` (not ``""``) when there is nothing to index: an empty indexed field
    is a value the store would hold, compare and carry, and "absent" is the honest
    statement that this node has no aliases.

    ⛔ A bare ``str`` is NEVER char-split. That bug is the same one
    ``apply_entity_merge`` already guards; here it would make ``Acme Corp`` index
    as ``A c m e   C o r p``.
    """
    if aliases is None:
        return None
    if isinstance(aliases, str):
        items = [aliases]
    elif isinstance(aliases, Iterable):
        items = [a for a in aliases if isinstance(a, str)]
    else:
        return None
    parts = [_WHITESPACE.sub(" ", a).strip() for a in items]
    parts = [p for p in parts if p]
    if not parts:
        return None
    return " ".join(parts)
