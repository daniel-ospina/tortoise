"""Extractor — transcript segment(s) → events, via the shared EventAPI.

M0 ships a deterministic, offline `MockExtractor` so the spine runs with no API
key: one utterance-level point each (Option A), plus asserted-only {NAND, IMPL}
operators inferred from discourse connectives. The real LLM extractor (M2) will
implement the same `Extractor` interface — segment in, events out — so nothing
downstream changes when it's swapped in.

Builder capability catalog note (#2004 W8 / epic #1976 DM-5): this module is
referenced in the builder capability catalog (onboarding) — catalog module
'Session extractor' — tortoise/tool_registry.py CAPABILITY_CATALOG. If you
add or rename an extractor/indexer, update the catalog reference.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Protocol, cast

from .api import EventAPI, provenance

# Asserted-relation cues (README: speaker-asserted operators only, for now).
# ponytail: single-word cues use \b word boundaries (#8); multi-word phrases use substring.
_SUPPORT_SINGLE_RE = re.compile(r'\b(because|since|therefore|thus|hence|so)\b', re.IGNORECASE)
_SUPPORT_PHRASES = ("given that",)
_REFUTE_SINGLE_RE = re.compile(r'\b(but|however|although)\b', re.IGNORECASE)
_REFUTE_PHRASES = ("not relevant", "doesn't follow", "on the contrary", "except that")
_PUNC = re.compile(r'[,.!?;:\'\"()\[\]{}]')  # strip before phrase-matching (#8)

def _attach_partial_subjects(exc: BaseException, names: list[str]) -> None:
    """Carry the Subjects already minted on a propagating extraction error.

    #4938: ``EventAPI._emit`` journals an event before it projects it, so an
    error part-way through the mint loop leaves the earlier ``SubjectAdded``
    events durable. ``extract_entities`` attaches the names of the Subjects
    whose ``add_subject`` call had already RETURNED, and the document path's
    fail-open ``except`` wires those — so they are not left unpointed-at.
    Exactly what is guaranteed, no more: a name whose ``add_subject`` returned
    is in the list (``seen_subjects`` is written only after the call returns).
    A call that raises after its MERGE has already committed is not in the
    list, and can still leave a durable Subject unwired.
    """
    cast(Any, exc).partial_subject_names = names


def _classify_point_kind(text: str) -> str:
    """Keyword-based pointKind classifier (#784 — the rule extractor must
    carry kinds so content dedup (pointKind-scoped, DE2E-N11) and the
    temporal post-pass can operate on decision points). Mirrors the
    document-mode classifier; order matters — decision wins."""
    kind = "statement"
    low = text.lower()
    if any(w in low for w in ("decided", "chosen", "chose", "select", "will adopt")):
        kind = "decision"
    elif any(w in low for w in ("vision", "future state", "aspir")):
        kind = "vision"
    elif any(w in low for w in ("plan", "step", "implement", "build")):
        kind = "plan"
    elif any(w in low for w in ("goal", "outcome", "achieve")):
        kind = "goal"
    elif any(w in low for w in ("found", "observe", "measure", "data shows")):
        kind = "observation"
    elif any(w in low for w in ("hypothes", "might", "could be", "possibly")):
        kind = "hypothesis"
    return kind

logger = logging.getLogger(__name__)

def _has_cue(text: str, single_re: re.Pattern, phrases: tuple[str, ...]) -> bool:
    return bool(single_re.search(text)) or any(p in text for p in phrases)

_SPEAKER = re.compile(r"^\s*([A-Z][\w .'-]{0,40}):\s*(.*)$")
# #2207: a period INSIDE a version/identifier token (digit.digit — 'BSL 1.1',
# 'v2.5.1', 'MPL-2.0') is NOT a sentence boundary. The content class admits
# digit-flanked periods so '…BSL 1.1…' survives as ONE sentence; the optional
# terminator refuses to end a sentence on a period followed by a digit (a
# trailing '1.' inside '1.1' must stay inside the token). Real boundaries
# after a decimal still split ('That costs 3.5. Next…' → two sentences).
_SENT = re.compile(r"(?:[^.!?]|(?<=\d)\.(?=\d))+(?:[.!?](?!\d))?")


class Extractor(Protocol):
    def run(self, transcript: str, source_id: str, api: EventAPI,
            *, multi_source: bool = False) -> None: ...


def _utterances(transcript: str):
    """Yield (speaker, text, span) at sentence granularity with char offsets."""
    base = 0
    for line in transcript.splitlines(keepends=True):
        stripped = line.rstrip("\n")
        m = _SPEAKER.match(stripped)
        if not m:  # skip preamble / non-"Speaker: text" lines
            base += len(line)
            continue
        speaker, body = m.group(1), m.group(2)
        body_off = m.start(2)
        for sm in _SENT.finditer(body):
            text = sm.group(0).strip()
            if len(text) >= 3:
                start = base + body_off + sm.start()
                yield speaker, text, [start, start + len(sm.group(0))]
        base += len(line)


def _strip_frontmatter(text: str) -> str:
    """Strip YAML frontmatter only if at document start and before first ## header."""
    m = re.match(r'^---\n.*?\n---\n', text, re.DOTALL)
    if m:
        after = text[m.end():]
        first_header = after.find('## ')
        if first_header >= 0:
            return after
    return text


# -- Document mode: split markdown on ## headers, not conversation turns -------------
_DOC_HEADER = re.compile(r"^##\s+(.+)$", re.MULTILINE)


def _plain_text_sections(
    text: str,
    *,
    default_title: str = "Document",
    max_chunk_chars: int = 12_000,
) -> list[tuple[str, str, tuple[int, int]]]:
    """Synthesize bounded section tuples for plain text/markdown lacking `## ` headers (#15761).

    Splits on blank-line paragraph boundaries so long plain-text memos stay
    inside a single LLM section prompt without silently dropping content.
    """
    stripped = _strip_frontmatter(text).strip()
    if not stripped:
        return []
    base_title = (default_title or "Document").strip() or "Document"
    if len(stripped) <= max_chunk_chars:
        return [(base_title, stripped, (0, len(stripped)))]

    chunks: list[tuple[str, str, tuple[int, int]]] = []
    paragraphs = re.split(r"\n\s*\n", stripped)
    buf: list[str] = []
    buf_len = 0
    chunk_start = 0
    cursor = 0
    for para in paragraphs:
        p = para.strip()
        if not p:
            continue
        p_idx = stripped.find(p, cursor)
        if p_idx < 0:
            p_idx = cursor
        if buf and buf_len + len(p) + 2 > max_chunk_chars:
            body = "\n\n".join(buf)
            chunks.append((f"{base_title} (part {len(chunks) + 1})", body, (chunk_start, cursor)))
            buf = []
            buf_len = 0
            chunk_start = p_idx
        if not buf:
            chunk_start = p_idx
        if len(p) > max_chunk_chars:
            for offset in range(0, len(p), max_chunk_chars):
                piece = p[offset:offset + max_chunk_chars]
                chunks.append((
                    f"{base_title} (part {len(chunks) + 1})",
                    piece,
                    (p_idx + offset, p_idx + offset + len(piece)),
                ))
            cursor = p_idx + len(p)
            chunk_start = cursor
            continue
        buf.append(p)
        buf_len += len(p) + (2 if len(buf) > 1 else 0)
        cursor = p_idx + len(p)
    if buf:
        body = "\n\n".join(buf)
        label = base_title if not chunks else f"{base_title} (part {len(chunks) + 1})"
        chunks.append((label, body, (chunk_start, len(stripped))))
    return chunks


def _document_sections(transcript: str):
    """Split markdown on ## section headers for document-mode ingestion.

    Returns (is_document, sections) where sections is a list of
    (title, text, span). Returns (False, []) if no ## headers found.
    """
    text = _strip_frontmatter(transcript)
    if "\n## " not in text and not text.startswith("## "):
        return False, []

    # ponytail: strip fenced code blocks to avoid splitting on ## inside them.
    # Replace code block content with placeholder to keep section offsets correct.
    in_code = False
    fence_char = ""
    processed: list[str] = []
    i = 0
    while i < len(text):
        if text[i:i+3] in ("```", "~~~"):
            if not in_code:
                fence_char = text[i:i+3]
                in_code = True
                processed.append(f"\n\n{text[i:i+3]}\n")
                i += 3
            elif text[i:i+3] == fence_char:
                in_code = False
                processed.append(f"{fence_char}\n\n")
                i += 3
            else:
                processed.append(text[i])
                i += 1
        elif in_code:
            # Keep code content as literal text (preserve newlines for offset alignment)
            # but ensure ## on its own line doesn't match as a section header
            if text[i:i+3] == "## " and (i == 0 or text[i-1] == '\n'):
                processed.append("#_# ")  # ponytail: mangle section-like headers in code
            else:
                processed.append(text[i])
            i += 1
        else:
            processed.append(text[i])
            i += 1
    clean = "".join(processed)

    sections = []
    for m in _DOC_HEADER.finditer(clean):
        title = m.group(1).strip()
        start = m.start()
        sections.append((title, start, m.end()))

    if not sections:
        return False, []

    results = []
    first_start = sections[0][1]
    if first_start > 0:
        preamble = clean[:first_start].strip()
        if preamble:
            results.append(("preamble", preamble, [0, first_start]))

    for i, (title, start, body_start) in enumerate(sections):  # noqa: B007
        content_start = body_start
        if content_start < len(clean) and clean[content_start] == '\n':
            content_start += 1

        content_end = sections[i + 1][1] if i + 1 < len(sections) else len(clean)
        body = clean[content_start:content_end].strip()
        if len(body) >= 20:  # skip empty/short sections
            span = [content_start, content_end]
            results.append((title, body, span))

    return True, results


def _is_claim(text: str) -> bool:
    """Filter: keep only lines that express a CLAIM (assertion, finding, tension, causal relationship)."""
    t = text.strip()
    if len(t) < 40:
        return False
    if t.startswith('**') and t.count('**') >= 2 and len(t) < 80:
        return False
    if t.startswith('|') or t.startswith('```') or t.startswith('#'):
        return False
    if t.startswith('>'):
        return False
    low = t.lower()
    # Explicit stance verbs
    stance_words = (' is ', ' are ', ' does ', ' should ', ' must ', ' can ', ' cannot ',
                    ' claim', ' assert', ' argue', ' find', ' show', ' suggests',
                    ' contradicts', ' challenges', ' disagrees', ' fails', ' never',
                    ' always', ' instead', ' however', ' therefore', ' because')
    if any(w in low for w in stance_words):
        return True
    # Arrow/causal notation: only keep if part of a complete statement (has context)
    if ('→' in t or '->' in t or '──' in t) and len(t) > 80:
        return True
    # Comparative/ranking: "better than", "more than", "primary", "dominant"
    if any(w in low for w in ('better than', 'more important', 'primary', 'dominant',
                               'key turning point', 'structural', 'fundamental')):
        return True
    # Percentage/fact with implied stance: need context AND a stance word
    if any(c.isdigit() for c in t) and '%' in t and len(t) > 60:  # noqa: SIM102
        if any(w in low for w in ('fail', 'unchanged', 'rate', 'increase', 'decrease', 'drop', 'rise', 'fall')):
            return True
    return False


def _cue_gate_pairs(pairs: list[tuple[str, str, dict]], texts: dict[str, str],
                   api: EventAPI) -> None:
    """Apply the cue-word gate over (src, dst, provenance) pairs.

    Support cues (because/since/therefore/...) → IMPL; refute cues
    (but/however/although/...) → NAND. Pairs without cues create nothing.
    Similarity gating is the CALLER's responsibility (candidates from
    find_cross_lens_matches, or none for the all-pairs fallback). #399:
    candidates never become operators from similarity alone — this is the
    deterministic verifier; the LLM relation model is the #6306 verifier.

    Direction: deterministic (src → dst as given); operators are
    bidirectional by default (ONTOLOGY §3.1), so cue-side directionality is
    left to the #6306 LLM verifier.
    """
    for src, dst, prov in pairs:
        ti_clean = _PUNC.sub('', f" {texts[src]} ")
        tj_clean = _PUNC.sub('', f" {texts[dst]} ")
        gate = None
        if _has_cue(ti_clean, _SUPPORT_SINGLE_RE, _SUPPORT_PHRASES) or \
           _has_cue(tj_clean, _SUPPORT_SINGLE_RE, _SUPPORT_PHRASES):
            gate = "IMPL"
        elif _has_cue(ti_clean, _REFUTE_SINGLE_RE, _REFUTE_PHRASES) or \
             _has_cue(tj_clean, _REFUTE_SINGLE_RE, _REFUTE_PHRASES):
            gate = "NAND"
        if gate:
            api.add_operator(gate, inputs=[src, dst], provenance=prov)


class MockExtractor:
    """Heuristic, deterministic extractor for the M0 spine."""

    version = "mock@0"

    def run(self, transcript: str, source_id: str, api: EventAPI,
            *, multi_source: bool = False) -> None:
        # #399: documented #6306 integration point — always present (any mode).
        self._last_candidates: list[dict] = []
        if multi_source:
            # Multi-source mode: claim extraction → embedding pre-filter → cue-word gate typing.
            # #399: cross-vocabulary matching via lens-keyed candidates (cross_lens module);
            # the old ≥3-shared-content-words semantic-agreement gate is removed (it killed
            # zero-word-overlap pairs by design). Candidates NEVER become operators from
            # similarity alone — the cue-word gate decides IMPL vs NAND direction.
            pids = []
            for speaker, text, span in _utterances(transcript):
                if not _is_claim(text):
                    continue
                prov = provenance(source_id, span, quote=text, speaker=speaker,
                                  extracted_by=self.version)
                # #49 Phase 2: context is deprecated — use extractedFrom for provenance
                pid = api.add_point(content=text, provenance=prov,
                                    extractedFrom=source_id,
                                    source_ref=source_id,
                                    pointKind=_classify_point_kind(text))
                pids.append((pid, text.lower(), prov))

            # Use embedding pre-filter if available
            try:
                from tortoise.cross_lens import find_cross_lens_matches
                # Build points dict from what we collected. #399 root-cause #2: keep the
                # LENS identity — source_id was dropped before. In multi_source mode
                # the transcript MERGES utterances from different sources, and the
                # speaker is that source discriminator ("These statements come from
                # DIFFERENT sources" — LLMExtractor multi_source prompt). So the lens
                # here is the speaker; the uniform source_id stays for provenance and
                # for #6306's multi-document fold (lens_key="source" / derivation).
                all_points = {}
                for pid_i, ti, pvi in pids:
                    sp = pvi.get('speaker', 'unknown') if isinstance(pvi, dict) else 'unknown'
                    all_points[pid_i] = {"content": ti, "speaker": sp, "source": source_id}

                candidates = find_cross_lens_matches(all_points, lens_key="speaker")
                self._last_candidates = list(candidates)
                texts_by_pid = {pid: ti for pid, ti, _ in pids}
                provs_by_pid = {pid: pv for pid, _, pv in pids}
                if candidates:
                    degraded = any(c.get("degraded") for c in candidates)
                    if degraded:
                        logger.info(
                            "multi-source: cross-lens matching degraded to TF-IDF "
                            "(%d candidates) — candidates remain similarity-gated",
                            len(candidates),
                        )
                    # Similarity-gated cue-gate: candidates (real embeddings or
                    # TF-IDF degraded) are the embedding pre-filter; cue words
                    # decide IMPL vs NAND direction. Non-cued candidates stay in
                    # _last_candidates for the #6306 LLM verifier — never
                    # operators from similarity alone.
                    pairs = [(m["src"], m["dst"], provs_by_pid[m["src"]])
                             for m in candidates]
                    _cue_gate_pairs(pairs, texts_by_pid, api)
                else:
                    # No candidates above threshold — keep the similarity gate:
                    # no operators (pre-#399 success-path semantics; only the
                    # exception fallback below is all-pairs).
                    logger.info(
                        "multi-source: no cross-lens candidates above threshold "
                        "(%d points, all same lens) — no operators",
                        len(pids),
                    )
            except Exception:
                # Fallback: cue-word only all-pairs (noisy but works)
                # (catches ImportError for missing dependencies AND runtime errors
                #  like sklearn ValueError on empty vocabulary)
                logger.warning(
                    "multi-source: cross-lens matching unavailable — "
                    "all-pairs cue-gate fallback",
                    exc_info=True,
                )
                texts_by_pid = {pid: ti for pid, ti, _ in pids}
                provs_by_pid = {pid: pv for pid, _, pv in pids}
                pairs = [(pids[i][0], pids[j][0], provs_by_pid[pids[i][0]])
                         for i in range(len(pids))
                         for j in range(i + 1, len(pids))]
                _cue_gate_pairs(pairs, texts_by_pid, api)
        else:
            # Sequential mode (original): only connect consecutive utterances
            prev_pid = None
            for speaker, text, span in _utterances(transcript):
                prov = provenance(source_id, span, quote=text, speaker=speaker,
                                  extracted_by=self.version)
                # #49 Phase 2: context is deprecated — use extractedFrom for provenance
                pid = api.add_point(content=text, provenance=prov,
                                    extractedFrom=source_id,
                                    source_ref=source_id,
                                    pointKind=_classify_point_kind(text))
                low = _PUNC.sub('', f" {text.lower()} ")
                gate = None
                if _has_cue(low, _SUPPORT_SINGLE_RE, _SUPPORT_PHRASES):
                    gate = "IMPL"
                elif _has_cue(low, _REFUTE_SINGLE_RE, _REFUTE_PHRASES):
                    gate = "NAND"
                if gate and prev_pid is not None:
                    api.add_operator(gate, inputs=[prev_pid, pid],
                                     provenance=prov)
                prev_pid = pid


# ---------------------------------------------------------------------------
# Phase-2 entity stage (epic #264 plan W-1 / §5.1 / §7 — issue #782 DE2E-1).
# ---------------------------------------------------------------------------

# W-1 rules pre-filter: reuse the EXISTING issues/prs metadata regex
# (session_indexer.py:204 — repo#NNN pattern). Deliberately NOT
# _graph_entity_keywords: that is a name-substring matcher against existing
# graph entities, valid only as the known-Object pre-filter for R4 cost control.
_ISSUE_REF_RE = re.compile(r"([a-zA-Z0-9_-]+)#(\d+)")

# objectKind vocab reuse (issue #782 complexity table + plan §4.1):
# Project, WorkItem, Problem, tag, user, skill, tool,
# workflow, agreement, standard, other.
# `agent` left this set in #15707 (owner ruling 2026-12-09, 4C): it is an ACTOR
# identity, so §5 files it under Subject, not Object — keeping it here would
# break the documented-subset relation this literal is pinned against.
# `document` is deliberately NOT here: D10 (#5013, ONTOLOGY v3.15, #5022) retired
# `objectKind: document` — a document is a `:Source`, not a graph node, so it is
# not an extractable object kind. Removing it from the canonical set without
# removing it here would break the documented-subset relation in ONTOLOGY §5.
_OBJECT_KIND_VOCAB = frozenset({
    "project", "workitem", "problem", "tag", "user", "skill", "tool",
    "workflow", "agreement", "standard", "other",
    # #7860: `indicator` is a core Object kind AND part of this narrower subset.
    # The legacy stage's gap is pinned to exactly the four commitment-state kinds
    # (`strategy`/`plan`/`goal`/`target`), so a newly-promoted core kind belongs
    # HERE too — leaving it out would silently widen the documented gap and red
    # `test_legacy_extractor_vocab_is_a_documented_subset`.
    "indicator",
    # #15642 (owner ruling 2026-12-09): `outcome` is a core Object kind and part
    # of this narrower subset, on exactly the rule the `indicator` row above
    # states — the gap this frozen literal documents is the FOUR commitment-state
    # kinds, so a newly-declared core kind that is left out silently widens it.
    "outcome",
    # #14936 (owner ruling 2026-12-12): `rule` is a core Object kind and part of
    # this narrower subset, on the same rule — the documented gap stays exactly
    # the four commitment-state kinds.
    "rule",
    # #16871: the additional core:objectTypes concepts (`core:budget`,
    # `core:risk`) are core Object kinds too; leaving them out mapped a
    # classifier-assigned risk/budget mention to `other`.
    "risk",
    "budget",
})


#: #15707: kinds that LEFT the Object axis in the owner's 2026-12-09 4C ruling.
#: A legacy transcript that names one is not a vocabulary typo — it names a real
#: entity the modern tree files on the SUBJECT layer — so it must not be folded
#: into the same silent ``other`` bucket as a model hallucination. This lane
#: writes Objects only (re-labelling it here would be the #2489 silent-relabel
#: class), so the honest move is to repair the kind AND say so, once.
_MOVED_TO_SUBJECT_AXIS = frozenset({"agent"})
_warned_moved_kinds: set[str] = set()


def _deprecated_object_kind_names() -> frozenset[str]:
    """Bare names of core Object kinds retired from active extraction menus (#16895)."""
    from tortoise.skos_type_seeder import deprecated_core_object_slugs
    return frozenset(slug.split(":", 1)[-1] for slug in deprecated_core_object_slugs())


def _normalize_object_kind(kind: str) -> str:
    """DE2E-N7: unknown objectKind values fall back to 'other'.

    #15707: a kind that moved from the Object axis to the Subject axis is
    reported before it is repaired — see `_MOVED_TO_SUBJECT_AXIS`. It still
    normalizes to ``'other'`` (this stage writes Objects and a silent relabel
    onto another LABEL is the #2489 class), but the degradation is now visible
    in the log instead of indistinguishable from a model inventing a kind.
    """
    k = str(kind or "other").strip().lower()
    if k in _deprecated_object_kind_names():
        return "other"
    if k in _OBJECT_KIND_VOCAB:
        return k
    if k in _MOVED_TO_SUBJECT_AXIS and k not in _warned_moved_kinds:
        _warned_moved_kinds.add(k)
        logger.warning(
            "extractor: objectKind %r is a §5 SUBJECT kind since #15707 (owner "
            "ruling 2026-12-09) and this legacy conversation stage writes "
            "Objects only, so the mention is recorded as 'other'. File it with "
            "create_subject(subjectKind=%r) — or let the v2 extractor, which "
            "carries both axes, type it.", k, k)
    return "other"


def _named_kind(key: str, value: object) -> dict:
    """``{key: value}`` when the model NAMED a kind, ``{}`` when it named none.

    #9572: the extractor used to fabricate ``"other"`` for a model that omitted
    the kind, and every mention of an already-known Subject/Object then carried
    that fabricated value into the fold's ``ON MATCH … =coalesce($k, stored)``
    arm — silently resetting a stored ``team`` to ``other`` on document ingest.
    "The model named no kind" must reach the write path as ABSENT, so the fold's
    ``ON CREATE`` arm supplies the ``'other'`` default and ``ON MATCH`` leaves a
    stored discriminator alone.
    """
    if value is None or not str(value).strip():
        return {}
    return {key: str(value)}


def _intersect_object_kinds(kinds: list[str] | None) -> list[str]:
    """DE2E-review (objectKind vocab): the LLM prompt vocab must not be wider
    than the validator vocab — kinds that cannot survive _normalize_object_kind
    (DE2E-N7) silently collapse to 'other' and mislead the model ("Prefer
    specific kinds" while 26 of 38 prompt kinds are dropped). Intersect the
    resolved vocab (domain_loader known_kinds/domain_kinds) with
    _OBJECT_KIND_VOCAB so the model only sees kinds that survive."""
    deprecated = _deprecated_object_kind_names()
    active = [k for k in sorted(_OBJECT_KIND_VOCAB) if k not in deprecated]
    if not kinds:
        return active
    merged: list[str] = []
    for k in kinds:
        ks = str(k).strip().lower()
        if ks in _OBJECT_KIND_VOCAB and ks not in deprecated and ks not in merged:
            merged.append(ks)
    return merged or active


def _canonical_name(name: str) -> str:
    """Plan §4.1: normalized entity name — lowercase, whitespace-collapsed
    ("port  16379" == "port 16379"), punctuation-stripped for matching; the
    display `title` preserves the original mention."""
    return _PUNC.sub("", re.sub(r"\s+", " ", name.lower().strip()))


def _normalize_entity(e) -> dict | None:
    """Normalize one raw entity dict into the Phase-2 contract shape
    {name, objectKind, objectKind_named, canonical_candidates, span, confidence}.

    ``objectKind_named`` (#9572) is the provenance bit the contract was missing:
    ``objectKind`` must stay a normalized VALUE for the pack gate and the
    readers, but "the model named no kind" has to survive to the write door —
    otherwise ``mining._reify_entities`` passes the normalized ``'other'`` to
    ``api.add_object`` and the fold's ``ON MATCH o.objectKind=coalesce($ok, ...)``
    resets a stored ``capability``. A named kind — including an explicit
    ``'other'`` — is true; an absent or blank one is false; a kind that did not
    survive the closed vocab (``_normalize_object_kind`` repaired it) is also
    false, because a repair is our guess, not the caller's value.
    """
    if not isinstance(e, dict) or not e.get("name"):
        return None
    name = str(e["name"]).strip()
    if not name:
        return None
    span = e.get("span")
    if not (isinstance(span, list) and len(span) == 2
            and all(isinstance(x, int) for x in span) and span[0] <= span[1]):
        span = None
    _raw_kind = e.get("objectKind")
    _kind = _normalize_object_kind(_raw_kind)
    _spelled = str(_raw_kind).strip().lower() if _raw_kind is not None else ""
    # Idempotent (#9572): `_normalize_entity` runs twice on the conversation
    # lane (the stage normalizes, then `extract_conversation_entities`
    # normalizes the stage's output again), and the second pass sees the
    # ALREADY-NORMALIZED `objectKind: "other"` — a real string — so recomputing
    # the bit from the value would flip "the model named none" back to "named"
    # and re-open the clobber. Carry the provenance when the input states it.
    _named_in = e.get("objectKind_named")
    _named = (bool(_named_in) if _named_in is not None
              else bool(_spelled) and _spelled == _kind)
    return {
        "name": name,
        "objectKind": _kind,
        "objectKind_named": _named,
        "canonical_candidates": [str(c) for c in (e.get("canonical_candidates") or [])],
        "span": span,
        "confidence": float(e.get("confidence", 0.5)),
    }


def _rule_fallback_entities(transcript: str) -> list[dict]:
    """DE2E-N2 rule/keyword fallback: extract KNOWN reference entities
    (issue/PR refs repo#NNN → objectKind workitem) with deterministic spans.
    Returns [] when no known refs are present — never raises."""
    out: list[dict] = []
    seen: set[tuple[int, int]] = set()
    for m in _ISSUE_REF_RE.finditer(transcript):
        span = (m.start(), m.end())
        if span in seen:
            continue
        seen.add(span)
        ent = _normalize_entity({
            "name": m.group(0),
            "objectKind": "workitem",
            "canonical_candidates": [m.group(0)],
            "span": list(span),
            "confidence": 1.0,
        })
        if ent:
            out.append(ent)
    return out


class EntityStageMock:
    """Deterministic Phase-2 entity-stage fixture (plan §7 preamble).

    Same pattern as MockExtractor: offline, no LLM, no network. Maps seed
    transcript fragments (substring keys) to fixed entity sets; char spans are
    located deterministically via str.find. Optional failure injection for
    DE2E-N2 (LLM failure → rule/keyword fallback).
    """

    version = "entity-mock@0"

    def __init__(self, entities_by_key: dict[str, list[dict]] | None = None,
                 *, fail_first_call: bool = False):
        self.entities_by_key = dict(entities_by_key or {})
        self.fail_first_call = fail_first_call
        self.calls = 0

    def run(self, transcript: str, source_id: str) -> list[dict]:
        self.calls += 1
        if self.fail_first_call and self.calls == 1:
            raise RuntimeError("entity stage failure (fixture: fail_first_call)")
        out: list[dict] = []
        for key, ents in self.entities_by_key.items():
            if key not in transcript:
                continue
            for e in ents:
                name = str(e.get("name") or key)
                span = e.get("span")
                if span is None:
                    start = transcript.find(name)
                    span = [start, start + len(name)] if start >= 0 else None
                try:
                    ent = _normalize_entity({
                        "name": name,
                        # #9572: pass the model's value THROUGH — a `"other"`
                        # default here became a "named" kind and let the write
                        # door clobber a stored discriminator.
                        "objectKind": e.get("objectKind"),
                        "canonical_candidates": e.get("canonical_candidates") or [name],
                        "span": span,
                        "confidence": e.get("confidence", 1.0),
                    })
                except Exception:
                    # per-entity brittleness: skip only the bad entity
                    logger.debug("skipping malformed fixture entity %r", e,
                                 exc_info=True)
                    continue
                if ent:
                    out.append(ent)
        return out


def entity_stage_fixture(entities_by_key: dict[str, list[dict]] | None = None) -> EntityStageMock:
    """Default DE2E-1 fixture: port 16379 → other, FalkorDB → tool,
    tortoise#123 → workitem."""
    return EntityStageMock(entities_by_key or {
        "port 16379": [{"name": "port 16379", "objectKind": "other"}],
        "FalkorDB": [{"name": "FalkorDB", "objectKind": "tool"}],
        "tortoise#123": [{"name": "tortoise#123", "objectKind": "workitem"}],
    })


# ---------------------------------------------------------------------------
# M2: two-stage LLM extractor (cheap point model + reasoning relation model).
# ---------------------------------------------------------------------------

_POINTS_SYS = (
    "TASK: extract_points\n"
    "You are given numbered transcript utterances. For EACH one, return a cleaned, "
    "standalone statement (strip leading discourse connectives like but/so/however, "
    "expand contractions, keep the exact meaning; Option A: one point per utterance, "
    "do NOT split into sub-propositions). Return JSON "
    '{"points": {"<index>": "<cleaned statement>", ...}} with one entry per input '
    "index. Do not add, drop, merge, or reorder."
)
_RELATIONS_SYS = (
    "TASK: extract_relations\n"
    "Identify ONLY relations the speaker EXPLICITLY asserted between the given "
    "points — cue words like because/therefore/so (support) or but/however/not "
    "relevant (refute). Do NOT infer unstated relations. Gates: IMPL (supports) or "
    "NAND (refutes). Return JSON "
    '{"relations":[{"op_type":"IMPL|NAND","src":<point index>,"dst":<point index>}]}.'
)

_POINTS_DOC_SYS = (
    "TASK: extract_points_from_section\n"
    "You are given a markdown document section (title + body). Extract structured "
    "claims as Points. Each Point must be a standalone, self-contained statement "
    "that can be understood without the surrounding document context.\n\n"
    "For each claim, classify it into one of these pointKind values:\n"
    "{pointKind_list}\n\n"
    "Also extract:\n"
    "- aboutEntities: list of entity names the claim is about "
    "(people, teams, tools, products, competitors, etc.)\n"
    "- confidence: your confidence that this claim is correctly extracted "
    "and classified (0.0 to 1.0)\n\n"
    'Return JSON: {{"points": [{{"content": "...", "pointKind": "...", '
    '"aboutEntities": ["..."], "confidence": 0.X}}]}}\n\n'
    "Rules:\n"
    "- One claim per array element. Do not merge unrelated claims.\n"
    "- Skip boilerplate (navigation, table of contents, YAML frontmatter).\n"
    'If a section contains no extractable claims, return {{"points": []}}.\n'
    "- Claims must be standalone — resolve all pronouns and implicit references."
)

# Default pointKind descriptions (used when no domain override)
_DEFAULT_POINT_KIND_DESCRIPTIONS: list[tuple[str, str]] = [
    ("statement", "a factual claim or assertion"),
    ("decision", "a binding choice was made"),
    ("vision", "an aspirational future state"),
    ("strategy", "an approach to achieve something"),
    ("plan", "a concrete implementation approach"),
    ("goal", "a desired outcome"),
    ("target", "a measurable objective"),
    ("observation", "an empirical finding or data point"),
    ("hypothesis", "a testable proposition not yet verified"),
]


def _build_pointkind_prompt(point_kinds: list[str] | dict[str, str] | None = None) -> str:
    """Build the pointKind list for the LLM prompt.

    - None → core defaults with descriptions.
    - list[str] → bare names (legacy domain mode).
    - dict[str, str] → kind semantics (#951): ``- kind: description`` lines;
      kinds without a pack description fall back to the core defaults, then
      to the bare name (pack kindDefs are the vocabulary source, the
      defaults are the core fallback — research-r6 §5.4).
    """
    if isinstance(point_kinds, dict) and point_kinds:
        core_descs = dict(_DEFAULT_POINT_KIND_DESCRIPTIONS)
        lines = []
        for kind, desc in point_kinds.items():
            if desc:
                lines.append(f"- {kind}: {desc}")
            elif kind in core_descs:
                lines.append(f"- {kind}: {core_descs[kind]}")
            else:
                lines.append(f"- {kind}")
        return "\n".join(lines)
    if point_kinds:
        lines = [f"- {k}" for k in point_kinds]
    else:
        lines = [f"- {kind}: {desc}" for kind, desc in _DEFAULT_POINT_KIND_DESCRIPTIONS]
    return "\n".join(lines)


def _warn_unrecognized_kinds(extracted_kinds: set[str]) -> None:
    """Warn if any extracted pointKind values are not in the known registry.

    Prints warnings to stderr. Unknown kinds are accepted (open vocabulary) but
    agents should know when the LLM invents a new kind. Uses the bucket-scoped
    ``kind_is_known(kind, "pointKind")`` (#951 — previously a silent TypeError,
    research-r6 §1.2).
    """
    try:
        from tortoise.domain_loader import kind_is_known
        unknown = {k for k in extracted_kinds if not kind_is_known(k, "pointKind")}
        if unknown:
            import sys
            print(
                f"⚠ unrecognized pointKind values: {sorted(unknown)}. "
                f"These will be stored but may not match any registered ontology. "
                f"Register them via a pack manifest (or register_kind) if intentional.",
                file=sys.stderr,
            )
    except Exception:
        pass  # ponytail: validation is best-effort, don't block extraction

_RELATIONS_DOC_SYS = (
    "TASK: extract_relations\n"
    "You are given a list of Points extracted from a document. Identify logical "
    "relationships between them:\n\n"
    "- IMPL: Point A supports, implies, or provides evidence for Point B. "
    "Directional: A → B means 'A supports B'.\n"
    "- NAND: Point A contradicts or is incompatible with Point B. "
    "Symmetric: A ↔ B means 'these cannot both be true'.\n\n"
    "Only report relations that are LOGICALLY NECESSARY — where one claim's truth "
    "implies, supports, or contradicts another. Do NOT report:\n"
    "- Topical similarity (both about the same topic but logically independent)\n"
    "- Co-occurrence (both appear in the same section)\n"
    "- Hierarchical membership (A is a sub-point of B — that's composedOf, not IMPL)\n\n"
    'Return JSON: {"relations": [{"op_type": "IMPL", "src": <index>, "dst": <index>}, ...]}'
)


class MockModel:
    """Deterministic offline stand-in implementing the Model interface. Keys on the
    TASK tag in the system prompt so it can serve either stage without a network."""

    def __init__(self, id: str = "mock"):
        self.id = id

    def complete(self, *, system: str, user: str) -> str:
        payload = json.loads(user)
        if "extract_entities" in system:
            # Mock entity extraction: detect proper nouns / capitalized names
            body = payload.get("section_body", "")
            subjects, objects, entities = [], [], []
            # Detect organization/team names (multi-word capitalized)
            for match in re.finditer(r'\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b', body):
                name = match.group(1)
                if name.lower() not in ("the", "this", "that"):
                    if any(w in name.lower() for w in ("team", "org", "group", "dept")):
                        subjects.append({"name": name, "subjectKind": "team"})
                    else:
                        objects.append({"name": name, "objectKind": "product"})
            # Single-word proper nouns
            for word in re.findall(r'\b[A-Z][a-z]+\b', body):
                if len(word) < 3 or word.lower() in ("the", "this", "that", "these", "those", "each", "every", "some", "any", "all", "both", "few", "many", "most", "other", "such", "no", "nor", "not", "only", "own", "same", "so", "than", "too", "very"):
                    continue
                entities.append(word)
            return json.dumps({"subjects": subjects, "objects": objects,
                               "aboutEntities": entities[:5]})
        if "extract_points_from_section" in system:
            # Document mode: return points from section body
            body = payload.get("section_body", "")
            title = payload.get("section_title", "")  # noqa: F841
            pts = []
            # ponytail: extract sentences as mock points with keyword-based pointKind
            for sent in _SENT.finditer(body):
                text = sent.group(0).strip()
                if len(text) < 20:
                    continue
                kind = _classify_point_kind(text)
                pts.append({
                    "content": text,
                    "pointKind": kind,
                    "aboutEntities": [],
                    "confidence": 0.8,
                })
            return json.dumps({"points": pts})
        if "extract_points" in system:
            utts = payload["utterances"]
            items = utts.items() if isinstance(utts, dict) else enumerate(utts)
            return json.dumps({"points": {str(k): v for k, v in items}})
        if "extract_relations" in system:
            pts = payload["points"]
            rels = []
            for i in range(len(pts)):
                for j in range(i + 1, len(pts)):
                    low_i = _PUNC.sub('', f" {pts[i]['content'].lower()} ")
                    low_j = _PUNC.sub('', f" {pts[j]['content'].lower()} ")
                    if _has_cue(low_j, _SUPPORT_SINGLE_RE, _SUPPORT_PHRASES):
                        rels.append({"op_type": "IMPL", "src": i, "dst": j})
                    elif _has_cue(low_j, _REFUTE_SINGLE_RE, _REFUTE_PHRASES):
                        rels.append({"op_type": "NAND", "src": i, "dst": j})
                    if _has_cue(low_i, _SUPPORT_SINGLE_RE, _SUPPORT_PHRASES):
                        rels.append({"op_type": "IMPL", "src": j, "dst": i})
                    elif _has_cue(low_i, _REFUTE_SINGLE_RE, _REFUTE_PHRASES):
                        rels.append({"op_type": "NAND", "src": j, "dst": i})
            return json.dumps({"relations": rels})
        return "{}"


def _overlap(cleaned: str, source: str) -> float:
    """Fraction of source words retained. Guards against a weak point model
    mis-mapping its index→content keys: a real cleaning keeps most words; a
    cleaning of a *different* utterance does not."""
    src = set(re.findall(r"[a-z0-9]+", source.lower()))
    if not src:
        return 1.0
    return len(set(re.findall(r"[a-z0-9]+", cleaned.lower())) & src) / len(src)


def _json(text: str) -> dict:
    """Tolerant JSON parse — small/local models wrap output in ``` fences, add
    preamble, or (thinking models) emit <think>…</think>. Fall back to the
    outermost {...} span."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    t = text.strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1] if t.count("```") >= 2 else t.strip("`")
        t = t[4:] if t.lower().startswith("json") else t
    start, end = t.find("{"), t.rfind("}")
    if 0 <= start < end:
        return json.loads(t[start:end + 1])
    raise ValueError(f"no JSON object in model output: {text[:120]!r}")


class _PointStage:
    def __init__(self, model):
        self.model = model

    def run(self, utterances, llm_context) -> dict[int, str]:
        """Return {utterance_index: cleaned_content}. The caller owns identity and
        provenance; this is best-effort cleaning only. Tolerates map or list output."""
        numbered = {str(i): u for i, u in enumerate(utterances)}
        out = self.model.complete(
            system=_POINTS_SYS,
            user=json.dumps({"context": llm_context, "utterances": numbered}),
        )
        raw = _json(out).get("points", {})
        cleaned: dict[int, str] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                try:  # noqa: SIM105
                    cleaned[int(k)] = str(v)
                except (ValueError, TypeError):
                    pass
        elif isinstance(raw, list):  # tolerate [{src/i, content}] or [str]
            for i, item in enumerate(raw):
                if isinstance(item, dict) and "content" in item:
                    idx = item.get("src", item.get("i", i))
                    try:  # noqa: SIM105
                        cleaned[int(idx)] = str(item["content"])
                    except (ValueError, TypeError):
                        pass
                elif isinstance(item, str):
                    cleaned[i] = item
        return cleaned


class _DocumentPointStage:
    """Per-section structured output parser for document mode.
    Returns list[dict] with {content, pointKind, aboutEntities, confidence}."""

    def __init__(self, model, *, point_kinds: list[str] | None = None):
        self.model = model
        self._system = _POINTS_DOC_SYS.format(
            pointKind_list=_build_pointkind_prompt(point_kinds),
        )

    def run(self, title: str, body: str, llm_context: str) -> list[dict]:
        out = self.model.complete(
            system=self._system,
            user=json.dumps({
                "context": llm_context,
                "section_title": title,
                "section_body": body,
            }),
        )
        raw = _json(out).get("points", [])
        # #9287: the model's ``pointKind`` is UNTRUSTED DATA. Storing it verbatim
        # is what let a stray em-space/zero-width mark mint a point the EP
        # calibration gate cannot classify while EP consumed and stamped it;
        # refusing it at the write door instead would abort this whole section's
        # extraction. So the producer keeps its own output in contract — cleaned
        # once here, with a warning — and the door remains the guarantee.
        if isinstance(raw, list):
            from .sdk import _clean_model_kind
            return [
                {
                    "content": str(r.get("content", "")),
                    "pointKind": _clean_model_kind(
                        r.get("pointKind", "statement"), door="extractor"),
                    "aboutEntities": list(r.get("aboutEntities", [])),
                    "confidence": float(r.get("confidence", 0.5)),
                }
                for r in raw
                if isinstance(r, dict) and r.get("content")
            ]
        return []


class _RelationStage:
    def __init__(self, model, *, system_prompt: str | None = None):
        self.model = model
        self._sys = system_prompt or _RELATIONS_SYS

    def run(self, point_contents, llm_context, *, multi_source: bool = False):
        extra = " These statements come from DIFFERENT sources. Identify where they agree or contradict." if multi_source else ""
        out = self.model.complete(
            system=self._sys,
            user=json.dumps({"context": llm_context + extra,
                             "points": [{"i": i, "content": c}
                                        for i, c in enumerate(point_contents)]}),
        )
        return _json(out).get("relations", [])


# -- S7 Semantic Extractor ---------------------------------------------------

_SEMANTIC_SYS = (
    "TASK: extract_entities\n"
    "Extract Subjects (organizations, teams, roles, people) and Objects "
    "(tools, products, documents, competitors, skills, etc.) from the document "
    "section.\n\n"
    "Subjects represent agents that act, own, or are responsible. Types: "
    "{subject_kinds}\n"
    "Objects represent things that are created, used, or referenced. Types: "
    "{object_kinds}\n\n"
    "Return JSON:\n"
    '{{"subjects": [{{"name": "...", "subjectKind": "..."}}], '
    '"objects": [{{"name": "...", "objectKind": "..."}}], '
    '"aboutEntities": ["entity_name", ...]}}\n\n'
    "Rules:\n"
    "- Only extract entities that appear in the text. Do not invent.\n"
    "- Prefer specific over generic kinds (e.g. 'product' over 'other').\n"
    "- aboutEntities lists all entity names this section is about.\n"
    '- If no entities found, return {{"subjects": [], "objects": [], "aboutEntities": []}}.\n'
)


class _SemanticStage:
    """LLM call for entity extraction from a document section."""

    def __init__(self, model, *, subject_kinds: list[str] | None = None,
                 object_kinds: list[str] | None = None):
        self.model = model
        self.subject_kinds = subject_kinds or ["organization", "team", "role",
                                               "legalPerson", "naturalPerson",
                                               "agent", "other"]
        # `document` is absent per D10 (#5013, ONTOLOGY v3.15, #5022): a document
        # is a `:Source`, not an object kind. (This legacy default list also
        # carries non-canonical pack kinds — product/customer/competitor — and
        # this fallback path does not normalize the model's objectKind output.)
        deprecated = _deprecated_object_kind_names()
        default_object_kinds = [
            "product", "customer", "competitor", "skill", "workflow",
            "tool", "indicator", "database", "api", "code", "software",
            "infrastructure", "agreement", "standard", "epic", "project",
            "task", "other",
        ]
        self.object_kinds = [
            k for k in (object_kinds or default_object_kinds)
            if str(k).strip().lower() not in deprecated
        ]

    def run(self, title: str, body: str, llm_context: str) -> dict:
        system = _SEMANTIC_SYS.format(
            subject_kinds=", ".join(self.subject_kinds),
            object_kinds=", ".join(self.object_kinds),
        )
        out = self.model.complete(
            system=system,
            user=json.dumps({
                "context": llm_context,
                "section_title": title,
                "section_body": body,
            }),
        )
        raw = _json(out)
        # #9572: an omitted kind means the model named none — carry it as
        # ABSENT, never as a fabricated "other". The fold supplies the
        # `'other'` default ON CREATE; a fabricated value here reached
        # `ON MATCH … =coalesce($sk, s.subjectKind)` as a real kind and reset a
        # stored `team` to `other` merely because a document mentioned it.
        deprecated = _deprecated_object_kind_names()
        objects = []
        for o in raw.get("objects", []):
            if not isinstance(o, dict) or not o.get("name"):
                continue
            kind_value = o.get("objectKind")
            if (kind_value is not None
                    and str(kind_value).strip().lower() in deprecated):
                kind_value = "other"
            objects.append({
                "name": str(o.get("name", "")),
                **_named_kind("objectKind", kind_value),
            })
        return {
            "subjects": [
                {"name": str(s.get("name", "")),
                 **_named_kind("subjectKind", s.get("subjectKind"))}
                for s in raw.get("subjects", [])
                if isinstance(s, dict) and s.get("name")
            ],
            "objects": objects,
            "aboutEntities": list(raw.get("aboutEntities", [])),
        }


_ENTITY_CONV_SYS = (
    "TASK: extract_conversation_entities\n"
    "Extract named OBJECT entities from the conversation transcript: tools, "
    "products, documents, projects, work items (issues/PRs), skills, "
    "workflows, agreements, standards, etc. Do NOT extract "
    "speakers/subjects as entities — only the things they act on or "
    "reference. ⛔ An `agent` (or the harness/model that DID the acting) is a "
    "§5 SUBJECT since #15707 — an actor identity, not a mechanism — so it has "
    "no objectKind here: asking for it is what the closed Object vocabulary "
    "then repairs to 'other' (`_normalize_object_kind`, warn-once).\n"
    "Object kinds: {object_kinds}\n\n"
    'Return JSON: {{"entities": [{{"name": "...", "objectKind": "...", '
    '"canonical_candidates": ["canonical variant", ...], '
    '"span": [start_char, end_char], "confidence": 0.9]}}}}\n\n'
    "Rules:\n"
    "- Only extract entities that appear verbatim in the transcript.\n"
    "- `name` = the exact mention (display form).\n"
    "- `canonical_candidates` = normalized/alias variants of the name (lowercase, "
    "abbreviations, issue refs without repo prefix) used for cross-session dedup.\n"
    "- `span` = zero-based character offsets of the name in the transcript.\n"
    "- Prefer specific kinds over 'other'.\n"
    '- If no entities are found, return {{"entities": []}}.\n'
)


class EntityStage(_SemanticStage):
    """Phase-2 conversation entity stage — extends _SemanticStage with span +
    canonical_candidates prompt params (plan W-1 / §5.1 / §6.1).

    Object-only output: [{name, objectKind, canonical_candidates, span,
    confidence}] — one dict per extracted entity mention. The S7
    `extract_entities` document surface (Subjects+Objects) is untouched
    (DE2E-N12: `extract_conversation_entities` is the renamed Phase-2 API).
    """

    def __init__(self, model, *, object_kinds: list[str] | None = None):
        super().__init__(model, object_kinds=_intersect_object_kinds(
            object_kinds or [
                "project", "workitem", "problem", "document",
                "skill", "tool", "workflow", "agreement",
                "standard", "other",
            ],
        ))
        self._system = _ENTITY_CONV_SYS

    def run(self, transcript: str, source_id: str) -> list[dict]:
        """LLM call for conversation entity extraction. Raises on parse failure
        — the caller (extract_conversation_entities) applies the rule fallback."""
        system = self._system.format(object_kinds=", ".join(self.object_kinds))
        out = self.model.complete(
            system=system,
            user=json.dumps({
                "context": f"conversation:{source_id}",
                "transcript": transcript,
            }),
        )
        raw = _json(out).get("entities", [])
        if not isinstance(raw, list):
            # DE2E-review (parse brittleness): a non-list entities payload is a
            # parse failure — raise so the caller's rule fallback runs instead
            # of silently returning [] (which drops valid entities AND skips
            # the fallback).
            raise ValueError(
                f"entities must be a JSON list, got {type(raw).__name__}: "
                f"{str(raw)[:120]!r}"
            )
        entities: list[dict] = []
        for e in raw:
            try:
                ent = _normalize_entity(e)
            except Exception:
                # per-entity brittleness: skip only the bad entity, keep the rest
                logger.debug("skipping malformed entity %r", e, exc_info=True)
                continue
            if ent:
                entities.append(ent)
        return entities


def _referentiality_hold(surface: str) -> tuple[str, str] | None:
    """#12094 — ASK the referentiality cue ``#11021`` landed; never a second gate.

    ``extractor_v2``'s Subject candidates ride ``entities[]``, which
    ``route_mentions`` (S2.2) filters through ``referentiality.judge`` before
    the S5 entity loop can mint them. This module is the OTHER extractor
    generation, and its ``subjects`` section (``extract_entities`` below) had
    no equivalent predicate at all: every name the stage returned went
    straight to ``api.add_subject``, the explicit registration door
    (``#3590`` D1) that mints when no live holder exists.

    So a pronoun or a discourse-generic head that the model returned as a
    subject became a durable ``:Subject`` on the document path — through THIS
    stage's write. The repair is NOT a new rule set — it is calling the SAME
    leaf, under the SAME flag and under the SAME fail-open discipline, so the
    two generations cannot disagree about a surface **this stage returns**,
    including when the cue RAISES:

    ⛔ **THIS STAGE'S WRITE IS THE WHOLE SCOPE — state it that way, because a
    wider claim is false.** The same document ingest reaches a SECOND
    ``:Subject`` mint that this predicate does not gate: each Point's
    ``aboutEntities`` is passed VERBATIM to ``api.add_point`` (``_run_document``,
    below), which runs the rel-agnostic about* cascade and mints a Subject stub
    (``_mint_subject_stub``) for a name that resolves to nothing. So this cue
    does not make the *document* free of a minted non-referent, and an armed run
    can leave that surface's Subject population unchanged — measured at the
    #12102 review (``api.add_point(aboutEntities=["it", "the former"])`` then
    ``MATCH (s:Subject) RETURN s.name, s.id`` →
    ``[['it', 'it'], ['the former', 'the former']]``: each non-referent is a stub
    whose id IS its name, and ``RETURN s.name`` alone → ``[['it'], ['the former']]``).
    ⛔ Name the QUERY, not just the rows: two result columns sharing one name are
    refused by the engine, so a copied row shape without the projection is not a
    reproduction recipe.

    ⛔ **It is DECLINED here, not fixed, and that is a decision with a reason.**
    The construction the door lands in is a recorded design, not an oversight:
    ``#8398`` deliberately WITHDREW the retirement of that stub, because *"a
    name no producer registered lost its link on every replay"*, and journals
    ``mint_if_absent: true`` so live and replay agree. So the open question is
    not "add a missing predicate" — it is *"may a non-referent be an about*
    target at all"*, which is that design's decision to take and not this cue's;
    v4 answered it on its own path (``route_mentions`` strips held surfaces from
    claim/event ``about_entities``) and v1 has NOT, which is the asymmetry.
    Tracked as ``#12247``; siblings ``#12118`` (identifier class) and ``#12119``
    (the v1 Object loop). Pinned by
    ``test_the_point_about_entities_door_is_declined_and_still_mints``, so a
    later fix here fails loudly and reads this paragraph first.

    * the ``referentiality`` module owns the cue AND its flag, and they are TWO
      objects: ``judge`` is the LEAF and ``enabled()`` is the flag check
      (``TORTOISE_REFERENTIALITY``, **OFF** by default per ``#5087`` plan R1 —
      *unmeasured ⇒ fail open*). ⛔ ``judge`` does NOT consult the flag — measured:
      with the variable unset, ``enabled()`` is ``False`` while ``judge("it")``
      still returns ``('referentiality.pronoun', …)`` — so the check that makes an
      unarmed run make the SAME MINT DECISIONS as the pre-#12094 code is the
      ``enabled()`` call at THIS call site, not anything inside ``judge``. Say it
      that way, because the other reading is the one a future caller cites when
      skipping the check and arming the cue on an unarmed run. ⛔ Not the same
      return value either: the census
      keys below (``subjects_minted`` … ``mentions``) are present
      unconditionally, which is why this docstring says *mint decisions* rather
      than borrowing ``route_mentions``' "byte-identical" promise — that
      promise is about ``embed_list``, where adding even a stats key broke an
      S4-rescue guard (``extractor_v2.py``: *"a key is not byte-identical"*,
      ``#2335``), and no such consumer reads this return;
    * a RAISING cue is FAIL-OPEN here exactly as it is there: both v4 call
      sites wrap ``route_mentions`` in ``except Exception … "candidates kept
      (fail-open)"``, and this module's caller (``tortoise/ingest.py``) turns an
      escaping exception into *"S7 entity extraction failed"* — which would
      discard every remaining Subject AND every Object in the document, a far
      larger loss than the one non-referent this gate exists to stop. So the
      call site treats a raise as "judge could not answer" → the surface is
      minted (the pre-#12094 behaviour), and the failure is recorded and
      reported rather than swallowed;
    * the identifier-only class (``#4118``, a path) is deliberately NOT asked
      here: wiring it on this path would ship an unmeasured discard to a live
      document ingest and can drop a must-keep surface
      (``config/ci-surfaces.yml`` is one of the surfaces ``#11021``'s must-keep
      arm exists to protect). That is a different decision, on a different path,
      and it is not this issue's.

      ⛔ **Nothing DISCARDS this class on THIS path — stated as measured, not
      inferred.** The cue DOES consult ``value_gate``: ``judge`` calls
      ``_claimed_by_value_gate`` (``referentiality.py``), which asks
      ``value_gate.identifier_only``, and DECLINES a surface that predicate
      claims (returns ``None`` → the surface mints here, unchanged). So the
      identifier class is not double-owned and nothing on this path is dropped
      by it — the reason is "the cue declines what the value gate claims", not
      "no gate runs here". And the value gate would not claim the surface this
      issue actually measures anyway:
      ``value_gate.identifier_only("issue:daniel-ospina/tortoise#1234")``
      returns ``None``, while ``"#4118"`` and a path correctly resolve to
      ``reference``/``path``. So the 453 ``issue:<repo>#<n>`` Subjects #12060
      measured still mint on this path — tracked as ``#12118``, NOT discharged
      by this cue. The same holds for the object loop in the same section walk
      (``for o in entities.get("objects", [])``, also unclaimed, ``#12119``);
      this PR is the S7 **Subject** mint only — not "the
      one Subject mint on this path", which the ``aboutEntities`` door above
      falsifies.

    ``the owner`` / ``the founder`` / ``the user`` are NOT held by this
    predicate and must not become so: ``#2453``/``#4899`` measured them as real
    entities with no antecedent, and ``referentiality``'s own docstring
    records that no surface rule separates them from a definite description
    (``the parity harness``) — that difference is meaning, and it belongs to
    the arbiter (``s2_decision_seam``), never to this cue. Pinned by
    ``tests/test_12094_subject_referentiality.py``.
    """
    from tortoise import referentiality
    if not referentiality.enabled():
        return None
    return referentiality.judge(surface)


def _referentiality_tokens(surface: str) -> list[str]:
    """The cue's OWN tokenisation of ``surface`` — the phrase it actually judged.

    The hold decision is taken on these tokens (lower-cased, edge punctuation
    stripped), so the occurrence offset must be located with the SAME
    definition; reconstructing the phrase from the RAW model string is how the
    two paths disagree (#12102 round-3 review: ``The  Former`` is held while a
    case-sensitive raw search records ``None`` for a phrase that is present).

    Fail-open to ``[]``: a tokeniser that raises must not turn a RECORDED hold
    into an aborted document pass — the surface stays held and the offset is
    simply ``None``.
    """
    try:
        from tortoise import referentiality
        return referentiality.phrase_tokens(surface)
    except Exception:  # a provenance field never blocks capture
        return []


class LLMExtractor:
    """Cheap point model + large relation model, same Extractor interface as the
    mock. Spans/quotes come from the deterministic segmenter, so provenance
    grounding holds regardless of model strength; the point model only cleans
    `content`."""

    def __init__(self, point_model, relation_model, *, prompt_version: str = "v2"):
        self.points = _PointStage(point_model)
        self.relations = _RelationStage(relation_model)
        self.version = f"{point_model.id}/{relation_model.id}@{prompt_version}"

    def run(self, transcript: str, source_id: str, api: EventAPI,
            *, max_utterances: int = 0, multi_source: bool = False,
            domain: str | None = None) -> None:
        # Document mode: markdown with ## headers → split on sections, not utterances
        is_doc, doc_sections = _document_sections(transcript)
        if is_doc:
            self._run_document(doc_sections, source_id, api,
                               max_utterances=max_utterances,
                               domain=domain)
            return

        segs = list(_utterances(transcript))
        if max_utterances:  # exploration cap (whole-transcript relations don't scale yet)
            segs = segs[:max_utterances]

        # Deterministic 1:1 utterance→point. The segmenter owns identity + provenance;
        # the model only supplies cleaned content, with the raw utterance as fallback,
        # so a weak point model can neither drop points nor corrupt grounding.
        cleaned = self.points.run([s[1] for s in segs], f"conversation:{source_id}")
        ids, contents = [], []
        for i, (speaker, text, span) in enumerate(segs):
            c = cleaned.get(i)
            content = c if (c and _overlap(c, text) >= 0.5) else text
            contents.append(content)
            prov = provenance(source_id, span, quote=text, speaker=speaker,
                              extracted_by=self.version)
            # #49 Phase 2: context is deprecated — use extractedFrom for provenance
            ids.append(api.add_point(content, prov, extractedFrom=source_id,
                                     source_ref=source_id))

        # #1194 flood bound: the relation model can emit up to O(n²) relations
        # (the prompt says "only relations the speaker asserted", but nothing
        # enforces it — MockModel's cue-word sparsity hides the flood in tests).
        # Each relation writes an IMPL/NAND operator node counted by the points
        # quota, so a permissive model could write more operator nodes than the
        # session pre-write estimate (2 × sentences, #822) counted — bypassing
        # the 402 flood gate the estimate feeds. Dedupe and clamp operators
        # ≤ points (len(ids)) so the estimate's ×2 is a TRUE ceiling on node
        # writes.
        rels = self.relations.run(contents, f"conversation:{source_id}", multi_source=multi_source)
        seen: set[tuple] = set()
        bounded: list[dict] = []
        for r in rels:
            s, d = r.get("src"), r.get("dst")
            if s is None or d is None or not (0 <= s < len(ids)) or not (0 <= d < len(ids)):
                continue
            key = (r.get("op_type"), s, d)
            if key in seen:
                continue
            seen.add(key)
            bounded.append(r)
            if len(bounded) >= len(ids):
                break
        for r in bounded:
            s, d = r.get("src"), r.get("dst")
            # ground the operator in the utterance that asserted the relation (dst)
            speaker, text, span = segs[d]
            prov = provenance(source_id, span, quote=text, speaker=speaker,
                              extracted_by=self.version)
            api.add_operator(r["op_type"], [ids[s], ids[d]], prov)

    def _run_document(self, sections, source_id, api, *,
                      max_utterances: int = 0, max_points_per_batch: int = 40,
                      skip_on_failure: bool = False,
                      authored_by: str = "unknown",
                      domain: str | None = None):
        """Document mode: extract Points per ## section, then IMPL/NAND across all."""
        if max_utterances:
            sections = sections[:max_utterances]

        # Resolve domain pointKinds for the prompt. #951 (epic #909 slice 4c):
        # previously called the nonexistent domain_kinds() — AttributeError
        # swallowed by the ponytail, so the pack vocabulary never reached the
        # prompt (research-r6 §1.2). Now the adapter returns pack kind
        # SEMANTICS (kind → description from pack kindDefs; core defaults are
        # the fallback in _build_pointkind_prompt).
        point_kinds = None
        if domain:
            try:
                from tortoise.domain_loader import domain_kinds, domain_kind_semantics  # noqa: I001
                semantics = domain_kind_semantics(domain, "pointKind")
                if semantics:  # noqa: SIM108
                    point_kinds = semantics  # pack kind semantics
                else:
                    point_kinds = domain_kinds(domain, "pointKind")
            except Exception:
                pass  # ponytail: use defaults if loader fails

        doc_stage = _DocumentPointStage(self.points.model, point_kinds=point_kinds)
        all_point_ids: list[str] = []
        all_contents: list[str] = []
        seen_kinds: set[str] = set()
        failed: list[str] = []

        for title, body, span in sections:
            try:
                points_data = doc_stage.run(title, body, f"document:{source_id}")
            except Exception:
                if skip_on_failure:
                    failed.append(title)
                    continue
                raise

            for pd in points_data:
                # ponytail: provenance carries the section span for traceability
                prov = provenance(source_id, [span[0], span[1]], quote=body,
                                  speaker="document", extracted_by=self.version)
                pk = pd.get("pointKind", "statement")
                seen_kinds.add(pk)
                # #49 Phase 2: context is deprecated — use extractedFrom for provenance
                pid = api.add_point(
                    pd["content"], prov,
                    pointKind=pk,
                    aboutEntities=pd["aboutEntities"],
                    confidence=pd["confidence"],
                    authoredBy=authored_by,
                    extractedFrom=source_id,
                    source_ref=source_id,
                )
                all_point_ids.append(pid)
                all_contents.append(pd["content"])

        # Validate extracted pointKinds against domain registry
        _warn_unrecognized_kinds(seen_kinds)

        if not all_point_ids:
            self._last_result = {
                "points": 0,
                "operators": 0,
                "sections": len(sections),
                "point_ids": [],
                "failed_sections": failed,
            }
            return

        # Batch relation extraction
        rel_stage = _RelationStage(self.relations.model,
                                    system_prompt=_RELATIONS_DOC_SYS)
        seen_pairs: set[tuple[int, int]] = set()
        for batch_start in range(0, len(all_point_ids), max_points_per_batch):
            batch_ids = all_point_ids[batch_start:batch_start + max_points_per_batch]
            batch_contents = all_contents[batch_start:batch_start + max_points_per_batch]
            for r in rel_stage.run(batch_contents, f"document:{source_id}"):
                s, d = r.get("src"), r.get("dst")
                if s is None or d is None:
                    continue
                if not (0 <= s < len(batch_ids)) or not (0 <= d < len(batch_ids)):
                    continue
                if s == d:
                    continue
                # NAND: canonical pair order for dedup
                if r.get("op_type") == "NAND":
                    pair = tuple(sorted([batch_start + s, batch_start + d]))
                else:
                    pair = (batch_start + s, batch_start + d)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)

                try:  # noqa: SIM105
                    api.add_operator(
                        r["op_type"],
                        [all_point_ids[pair[0]], all_point_ids[pair[1]]],
                        provenance(source_id, None, quote="",
                                       speaker="document",
                                       extracted_by=self.version),
                    )
                except Exception:
                    # ponytail: skip malformed operator, don't abort whole run
                    pass

        # Store results for post-extraction reporting
        self._last_result = {
            "points": len(all_point_ids),
            "operators": len(seen_pairs),
            "sections": len(sections),
            "point_ids": all_point_ids,
            "failed_sections": failed,
        }

    # -- public API for standalone use ---------------------------------------
    def extract_from_document(self, text: str, source_id: str, api: EventAPI, *,
                               authored_by: str = "unknown",
                               max_sections: int = 0,
                               max_points_per_batch: int = 40,
                               skip_on_failure: bool = False,
                               domain: str | None = None,
                               allow_plain_text: bool = False,
                               default_section_title: str = "Document") -> dict:
        """Extract Points + IMPL/NAND from a markdown or plain-text document.

        When ``allow_plain_text=True`` (#15761), documents without ``## ``
        markdown headers are synthesized into balanced paragraph sections
        instead of returning 0 points.

        Returns: {"points": N, "operators": M, "sections": S,
                  "point_ids": [...], "failed_sections": [...]}
        """
        is_doc, doc_sections = _document_sections(text)
        if not is_doc or not doc_sections:
            if allow_plain_text:
                doc_sections = _plain_text_sections(
                    text, default_title=default_section_title)
            if not doc_sections:
                return {"points": 0, "operators": 0, "sections": 0,
                        "point_ids": [], "failed_sections": []}
        self._run_document(doc_sections, source_id, api,
                            max_utterances=max_sections,
                            max_points_per_batch=max_points_per_batch,
                            skip_on_failure=skip_on_failure,
                            authored_by=authored_by,
                            domain=domain)
        return getattr(self, "_last_result", {
            "points": 0, "operators": 0, "sections": 0,
            "point_ids": [], "failed_sections": [],
        })

    def extract_entities(self, text: str, source_id: str, api: EventAPI, *,
                         domain: str | None = None,
                         skip_on_failure: bool = False) -> dict:
        """S7: Extract Subjects + Objects from a markdown document.

        Emits SubjectAdded/ObjectAdded events via the API. Deduplicates by name
        within a run (idempotent across runs via IngestKey in begin_ingest).

        #12094: a SUBJECT candidate the referentiality cue holds (a pronoun, a
        pure deictic, a discourse-generic head — ``referentiality.judge``, the
        SAME leaf ``#11021`` put in front of ``entities[]``) is NOT minted. It
        is reported in ``held_subjects`` with its rule, its section and the
        span it addressed. The cue is flag-gated OFF by default, so an unarmed
        run makes the same MINT DECISIONS as before (the census keys below are
        still returned — see the module-level note on why this is *decisions*,
        not *bytes*).

        Returns: {"subjects": N, "objects": M, "subject_names": [...],
                  "entities": [names...], "failed_sections": [titles...],
                  "subjects_minted": N, "subjects_held": H,
                  "held_subjects": [...], "subjects_held_by_rule": {...},
                  "subjects_hold_failed": F, "hold_failures": [...],
                  "mentions": None}

        UNITS, because a census whose buckets count different things invites a
        caller to add them: ``subjects_minted``, ``subjects_held`` and
        ``subjects_hold_failed`` are all SURFACE-level (distinct names), while
        ``held_subjects`` is OCCURRENCE-level — one record per (surface, section),
        so a surface the model returns in two sections appears twice there and
        once in the counters. ⛔ ``hold_failures`` is NOT that second list despite
        being a list of records: a FAILED surface is minted (fail-open), so it is
        in ``seen_subjects`` and a later section never reaches the cue again — one
        record per surface, in step with ``subjects_hold_failed``.

        ⛔ ``subjects_hold_failed`` IS A SUBSET OF ``subjects_minted``, NOT A THIRD
        DISJOINT BUCKET (#12102 review P2). A cue that raises mints the surface,
        so it is counted in BOTH. Therefore ``minted + held == population`` and
        ``minted + held + failed`` OVERCOUNTS by exactly ``failed``. The failed
        count is disclosed because a silently degraded gate must be visible, not
        so it can be summed. And a section skipped under ``skip_on_failure=True``
        contributes to NO bucket: its subjects were never proposed, so they are
        absent from the population rather than counted anywhere.

        ``mentions`` is ``None`` on purpose, not an empty list: this stage has
        no claim Point to carry a mention record (DM1 / ``#11021``), so the
        honest answer is "unanswerable here", never "nothing to report".

        ``subject_names`` (#4938) are the names that actually produced a
        ``SubjectAdded`` — the document path wires its ``aboutSubject`` edges
        from this list via ``add_document(about_entities=...)``. The stage
        itself writes NO ``aboutSubject`` edge (the edge is the caller's to
        wire: ONTOLOGY §3.2's ``Document/Point/Event → Subject``).
        ``failed_sections`` is non-empty only under ``skip_on_failure=True``.
        """
        is_doc, sections = _document_sections(text)
        if not is_doc:
            # ⛔ The FULL shape, not the pre-#12094 five keys: the docstring
            # above documents this return as always carrying the disposition
            # keys, so a non-document input returning a short dict hands the
            # next caller a KeyError on a contract that reads as complete.
            # ``mentions`` is ``None`` for the same reason as the main return
            # (no claim Point at this stage), never ``[]``.
            return {"subjects": 0, "objects": 0, "subject_names": [],
                    "entities": [], "failed_sections": [],
                    "subjects_minted": 0, "subjects_held": 0,
                    "held_subjects": [], "subjects_held_by_rule": {},
                    "subjects_hold_failed": 0, "hold_failures": [],
                    "mentions": None}

        # Build kind vocabularies from the domain_loader adapter (#951):
        # domain_kinds()/known_kinds(bucket) previously did not exist — the
        # TypeError fell through to the defaults below.
        subject_kinds = None
        object_kinds = None
        try:
            from tortoise.domain_loader import known_kinds, domain_kinds  # noqa: I001
            if domain:
                subject_kinds = domain_kinds(domain, "subjectKind")
                object_kinds = domain_kinds(domain, "objectKind")
            else:
                subject_kinds = list(known_kinds("subjectKind"))
                object_kinds = list(known_kinds("objectKind"))
        except Exception:
            pass  # ponytail: use defaults if domain_loader not available

        stage = _SemanticStage(
            self.points.model,
            subject_kinds=subject_kinds,
            object_kinds=object_kinds,
        )
        context = f"document:{source_id}"

        seen_subjects: dict[str, str] = {}  # name → id
        seen_objects: dict[str, str] = {}   # name → id
        all_entity_names: set[str] = set()
        n_subjects, n_objects = 0, 0
        failed: list[str] = []
        # #12094: surfaces the referentiality cue HELD — never minted, never
        # dropped, and reported with the section (this stage's claim unit) and
        # the phrase's offset inside it. See the census in the return value.
        # ⛔ OCCURRENCE-level: one record per (surface, section), so a surface the
        # model returns in two sections yields two records. The COUNTERS below are
        # SURFACE-level (``_held_only``, the filtered view of ``held_surfaces``)
        # so they are comparable with
        # ``subjects_minted``, which is name-deduplicated — a census whose buckets
        # count different units invites a caller to add them up.
        held_subjects: list[dict] = []
        held_surfaces: dict[str, str] = {}  # surface → its rule_id (first hold)
        # ⛔ The UNIT above is (surface, section), so this set is what ENFORCES it:
        # the ``name in seen_subjects`` skip below never applies to a held surface
        # (``continue`` precedes the mint), so without this a model returning the
        # same name twice inside ONE section appends two records with the SAME
        # section — measured at the #12102 review: ``payload={"it","it","ODT"}``
        # gave ``len(held_subjects)==2`` with ``[h["section"]] == ['A','A']`` while
        # ``subjects_held==1``. A census that overcounts occurrences is worse than
        # no census, because the measurement (#5087 R1) reads the records.
        held_records_seen: set[tuple[str, int, int]] = set()  # (surface, *span)
        # #12094: a cue that RAISES is fail-open — the surface is minted, as it
        # would have been before this gate existed — and the failure is reported.
        # ⛔ ONE record per surface, not per occurrence: a failed surface mints, so
        # it lands in ``seen_subjects`` and a later section never asks the cue
        # again. That is why this list is stated as surface-level above.
        hold_failures: list[dict] = []

        # ⛔ The ruff B007 silencing directive that used to sit on this loop is
        # GONE, and that IS the #12094 change: `span` was an unused loop control
        # variable until the held-surface record started carrying
        # `"span": list(span)`, so keeping it would red RUF100 (an unused
        # silencing directive) rather than silence anything.
        for title, body, span in sections:
            try:
                entities = stage.run(title, body, context)
            except Exception:
                if skip_on_failure:
                    # #4938: report WHICH sections were skipped, so a fail-open
                    # caller can warn rather than silently return 0 Subjects.
                    failed.append(title)
                    continue
                raise

            for s in entities.get("subjects", []):
                name = s["name"].strip()
                if not name or name in seen_subjects:
                    continue
                # #12094: the referentiality selection ``entities[]`` already
                # has. A held surface is recorded (I2: never a silent drop) and
                # NOT minted; it is also kept out of `subject_names`, so the
                # document wires no `aboutSubject` edge to a Subject that does
                # not exist and `_create_about_edges`' Subject-stub fallback
                # cannot resurrect it (#4938).
                # ⛔ ``_verdict = None`` is ALSO the fail-open answer: a cue that
                # raises must not abort this pass — the raise would escape into
                # ``ingest.py``'s "S7 entity extraction failed" and discard every
                # remaining Subject and Object in the document, which is the
                # larger loss. Both v4 call sites make the same choice
                # (``route_mentions`` is wrapped in ``except Exception …
                # "candidates kept (fail-open)"``).
                try:
                    _verdict = _referentiality_hold(name)
                except Exception as exc:  # never block capture (#12094)
                    _verdict = None
                    hold_failures.append({
                        "surface": name,
                        "section": title,
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    logger.warning(
                        "#12094: referentiality cue raised on %r in %r — minted "
                        "(fail-open): %s", name, title, exc, exc_info=True)
                if _verdict is not None:
                    held_surfaces.setdefault(name, _verdict[0])
                    # ONE record per (surface, section), exactly as documented —
                    # a repeat inside the same section is the same disposition.
                    # ⛔ KEYED ON THE SPAN, not the section TITLE: a repeated
                    # header (two `## Open Questions`) is ordinary markdown and
                    # `_document_sections` returns it as TWO sections with distinct
                    # spans — measured at the #12102 round-2 review, title-keying
                    # collapsed them into one record and UNDERCOUNTED the very
                    # occurrences this list exists to count.
                    if (name, span[0], span[1]) in held_records_seen:
                        continue
                    held_records_seen.add((name, span[0], span[1]))
                    # ⛔ A WORD-BOUNDARY match, not `body.find(name)`. A substring
                    # index is wrong for exactly the class this gate holds: the
                    # pronoun `it` is found INSIDE "with"/"within"/"itself", so the
                    # recorded offset pointed at a different word than the surface
                    # — measured at the #12102 review (`body[14:16] == 'it'` inside
                    # "with" on the fixture body: a SUBSTRING match, which is exactly
                    # what the word-boundary rule exists to refuse). `None` when the phrase is genuinely absent is the
                    # honest answer, never a nearby match.
                    # ⛔ AND IT MATCHES THE PHRASE THE CUE JUDGED, not the raw model
                    # string (#12102 round-3 review P2): `referentiality.judge`
                    # decides on CASE-FOLDED, EDGE-STRIPPED TOKENS, so a surface the
                    # model returned as `The  Former` is HELD while the raw
                    # case-sensitive search found nothing and recorded `None` for a
                    # phrase that IS in the section — the "None means absent"
                    # reading a measurement would take. Building the pattern from
                    # the SAME tokeniser the decision used is what makes the two
                    # paths unable to disagree; `\s+` between tokens covers the
                    # whitespace difference, `IGNORECASE` the case difference.
                    _phrase = r"\s+".join(
                        re.escape(tok) for tok in _referentiality_tokens(name))
                    _match = (re.search(rf"(?<!\w){_phrase}(?!\w)", body,
                                        re.IGNORECASE)
                              if _phrase else None)
                    _offset = _match.start() if _match is not None else None
                    # ⚠️ COORDINATE BASE (#12102 review P3): `_offset` indexes
                    # THIS SECTION'S STRIPPED BODY (`body`, leading whitespace
                    # removed), while `span` below is `[content_start,
                    # content_end]` over `_document_sections`' text — which is
                    # `_strip_frontmatter(transcript)` with fenced code rewritten,
                    # NOT the original document. So it is not "document
                    # coordinates" either: measured, a document carrying a 4-line
                    # frontmatter puts its body at index 8 there and 35 in the
                    # original, and a fence line is rewritten: an OPENING one goes
                    # 3 chars -> 6 (`f"\n\n{text[i:i+3]}\n"`), a CLOSING one 3 -> 5
                    # (`f"{fence_char}\n\n"`) — so later text shifts by +5 per
                    # complete block (+3 on an unterminated one), PLUS +3 for each
                    # `## ` line at line start INSIDE the block (mangled to
                    # `#_# # `, 3 chars -> 6), measured on a two-fence body.
                    # The two fields of this one record therefore cannot be
                    # combined: do NOT compute
                    # the document index as `span[0] + phrase_offset`. The gap is
                    # NOT a constant — it is the WIDTH OF THE STRIPPED PREFIX:
                    # measured 0 for a flush-left body and -3 for a body indented
                    # three spaces (`span[0]+offset` = 53 against a true document
                    # index of 53 and 56 respectively), so no fixed correction
                    # exists. (An earlier revision of this note claimed the
                    # combination "lands one char left"; that does not reproduce.
                    # A constant-offset story invites a caller to apply a constant
                    # correction, which is why the measured mechanism replaces it —
                    # #12102 review P3.) Both arms are pinned by
                    # `test_the_phrase_offset_does_not_share_a_coordinate_base_with_span`.
                    # Nothing consumes the pair yet; stated because
                    # the census exists to feed a measurement (#5087 R1) and a
                    # provenance-looking pair that silently disagrees is how a
                    # measurement goes wrong in the quiet direction.
                    held_subjects.append({
                        "surface": name,
                        "rule_id": _verdict[0],
                        "reason": _verdict[1],
                        "section": title,
                        "span": list(span),
                        "phrase_offset": _offset,
                    })
                    continue
                try:
                    # #9572: forward the kind ONLY when the model named one — a
                    # fabricated default would clobber a stored discriminator on
                    # the fold's ON MATCH arm.
                    _kind = s.get("subjectKind")
                    sid = (api.add_subject(name, _kind) if _kind is not None
                           else api.add_subject(name))
                except Exception as exc:
                    # #4938: hand the caller the Subjects already created in
                    # this run (each name is added to seen_subjects only once
                    # its add_subject returned), so the fail-open caller still
                    # wires the document to them instead of leaving Subjects
                    # with no document pointing at them.
                    _attach_partial_subjects(exc, sorted(seen_subjects))
                    raise
                seen_subjects[name] = sid
                all_entity_names.add(name)
                n_subjects += 1

            for o in entities.get("objects", []):
                name = o["name"].strip()
                if not name or name in seen_objects:
                    continue
                try:
                    # #9572: the Object twin of the guard above.
                    _kind = o.get("objectKind")
                    oid = (api.add_object(name, _kind) if _kind is not None
                           else api.add_object(name))
                except Exception as exc:
                    # Same partial-result contract as the Subject write above.
                    _attach_partial_subjects(exc, sorted(seen_subjects))
                    raise
                seen_objects[name] = oid
                all_entity_names.add(name)
                n_objects += 1

            for ename in entities.get("aboutEntities", []):
                ename = str(ename).strip()
                if ename:
                    all_entity_names.add(ename)

        # A surface whose cue raised is MINTED, so it is not held — see the
        # final-disposition note in the return below.
        _held_only = {n: r for n, r in held_surfaces.items() if n not in seen_subjects}

        return {
            "subjects": n_subjects,
            "objects": n_objects,
            # ── #12094: the census, in NAMED buckets, never one number ──
            # `subjects` above is retained (= minted) so every existing caller
            # and test keeps its contract; the counters below are what makes the
            # disposition readable rather than inferable.
            #
            # ⛔ There is no `mentioned` bucket HERE and that is not an
            # omission: DM1 (``#11021``) puts a mention record on the claim
            # Point that used it, and at this stage no Point exists yet —
            # ``_DocumentPointStage`` runs in a separate pass. So a held
            # surface on this path is a HOLD with a section span, NOT a
            # mention.
            #
            # ⛔ FINAL DISPOSITION, not first observation (#12102 round-2 review
            # P2): a surface HELD in an earlier section can still MINT later if the
            # cue raises on it — fail-open mints it and puts it in
            # `seen_subjects`. The mint wins (a node reached the graph), so the
            # held counters exclude it below. That is what keeps
            # `subjects_minted + subjects_held == population` true; without it the
            # surface is counted in BOTH and the sum overcounts. Its earlier
            # `held_subjects` record is KEPT — that occurrence really was held, and
            # deleting it would be the I2 silent-drop this gate exists to refuse.
            "subjects_minted": n_subjects,
            "subjects_held": len(_held_only),
            "held_subjects": held_subjects,
            # ⛔ ``subjects_held`` counts SURFACES (distinct names), matching
            # ``subjects_minted``; ``held_subjects`` carries one record per
            # (surface, section). Both units are stated because a caller reading
            # "minted + held" must not be adding names to occurrences.
            "subjects_held_by_rule": {
                rule: sum(1 for held_rule in _held_only.values() if held_rule == rule)
                for rule in sorted(set(_held_only.values()))
            },
            # A cue that failed is NOT a hold: the surface minted. Reported so a
            # silently degraded gate is visible rather than inferred from a count.
            "subjects_hold_failed": len(hold_failures),
            "hold_failures": hold_failures,
            # Why ``mentions`` is ``None`` rather than ``[]``: DM1 (#11021) puts a
            # mention record on the claim Point that used it, and at this stage no
            # Point exists yet (``_DocumentPointStage`` runs in a separate pass), so
            # "this instrument cannot answer" is the honest value — ``[]`` would
            # read as "nothing to report" (the #12047 defect class). Pinned by the
            # census test.
            "mentions": None,
            # #4938: the created Subject names, so the document path can wire
            # (document Source)-[:aboutSubject]->(Subject) from the Subjects
            # this run actually minted — never from an uncreated name, which
            # would fall through to _create_about_edges' Subject-stub fallback.
            "subject_names": sorted(seen_subjects),
            "entities": sorted(all_entity_names),
            # #4938: the sections this run skipped (only non-empty when the
            # caller passed skip_on_failure=True) — the caller warns on these.
            "failed_sections": failed,
        }

    def extract_conversation_entities(self, transcript: str, source_id: str, api: EventAPI, *,
                                      model=None, domain: str | None = None,
                                      entity_stage=None) -> list[dict]:
        """Phase-2: conversation entity extraction → Object-only entity dicts
        [{name, canonical_candidates, objectKind, span, confidence}].

        RENAMED API vs the S7 `extract_entities` (document Subjects+Objects) so
        the two extraction tasks never collide (DE2E-N12). `entity_stage` is an
        injectable deterministic mock (EntityStageMock) for tests; None → LLM
        EntityStage with domain-aware objectKind vocab via domain_loader.
        LLM failure → rule/keyword fallback extracting known refs (DE2E-N2).
        """
        if entity_stage is None:
            object_kinds = None
            try:
                from tortoise.domain_loader import domain_kinds, known_kinds
                if domain:
                    object_kinds = domain_kinds(domain, "objectKind")
                else:
                    object_kinds = list(known_kinds("objectKind"))
            except Exception:
                pass  # ponytail: use the default conversation vocab
            entity_stage = EntityStage(model or self.points.model,
                                       object_kinds=object_kinds)
        try:
            raw = entity_stage.run(transcript, source_id)
        except Exception:
            logger.warning(
                "extract_conversation_entities: entity stage failed for %s — "
                "rule/keyword fallback (DE2E-N2)", source_id, exc_info=True,
            )
            raw = _rule_fallback_entities(transcript)
        out: list[dict] = []
        for e in raw or []:
            try:
                ent = _normalize_entity(e)
            except Exception:
                # per-entity brittleness: skip only the bad entity
                logger.debug("skipping malformed entity %r", e, exc_info=True)
                continue
            if ent:
                out.append(ent)
        return out


# -- Module-level convenience API ------------------------------------------------

def extract_from_document(
    text: str,
    source_id: str,
    api: EventAPI,
    *,
    point_model,
    relation_model,
    authored_by: str = "unknown",
    max_sections: int = 0,
    max_points_per_batch: int = 40,
    skip_on_failure: bool = False,
    domain: str | None = None,
    allow_plain_text: bool = False,
    default_section_title: str = "Document",
) -> dict:
    """Extract Points + IMPL/NAND from a markdown or plain-text document.

    Returns: {"points": N, "operators": M, "sections": S,
              "point_ids": [...], "failed_sections": [...]}
    """
    extractor = LLMExtractor(point_model, relation_model)
    return extractor.extract_from_document(
        text, source_id, api,
        authored_by=authored_by,
        max_sections=max_sections,
        max_points_per_batch=max_points_per_batch,
        skip_on_failure=skip_on_failure,
        domain=domain,
        allow_plain_text=allow_plain_text,
        default_section_title=default_section_title,
    )


def extract_conversation_entities(
    transcript: str,
    source_id: str,
    api: EventAPI,
    *,
    model=None,
    entity_stage=None,
    domain: str | None = None,
) -> list[dict]:
    """Phase-2 convenience: conversation entity extraction → Object-only list
    [{name, canonical_candidates, objectKind, objectKind_named, span,
    confidence}] (#9572: see `_normalize_entity`).

    ``model=None`` + ``entity_stage=None`` → rule/keyword fallback only
    (deterministic, no LLM — the safe default for MockExtractor pipelines).
    ``entity_stage`` injects a deterministic mock (EntityStageMock).
    """
    if model is not None:
        extractor = LLMExtractor(model, model)
        return extractor.extract_conversation_entities(
            transcript, source_id, api, model=model, domain=domain,
            entity_stage=entity_stage,
        )
    if entity_stage is not None:
        try:
            raw = entity_stage.run(transcript, source_id)
        except Exception:
            logger.warning(
                "extract_conversation_entities: injected stage failed — "
                "rule/keyword fallback (DE2E-N2)", exc_info=True,
            )
            raw = _rule_fallback_entities(transcript)
    else:
        raw = _rule_fallback_entities(transcript)
    out: list[dict] = []
    for e in raw or []:
        try:
            ent = _normalize_entity(e)
        except Exception:
            # per-entity brittleness: skip only the bad entity
            logger.debug("skipping malformed entity %r", e, exc_info=True)
            continue
        if ent:
            out.append(ent)
    return out
