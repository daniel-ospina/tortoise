"""Gap 7 (#17491) — calibrated Stage-1 NLI disagreement triage gate (AD-2).

The dispatch seam asks a frontier/chat model a four-way NLI question of every
ambiguous candidate pair, then confirms every proposed graph write. On
``evals/claim-relations`` that is 116-120 calls per 83 pairs (~18x call
amplification, #15629). AD-2 places a **calibrated cheap Stage-1 gate** in front
of that escalation so continuous multi-source reconciliation stays inside the
``<$9/mo`` COGS goal: only the uncertain band and proposed writes pay for the
LLM.

**Three bands, one contract** (:class:`Stage1Bands` — caller-owned, recorded in
the dispatch receipt):

* **auto-pass** — the gate is confident the pair is ``neutral`` or ``entailment``
  (a non-write). No LLM call is made; the verdict is recorded at rung
  ``stage1`` with the backend, confidence and reason so the receipt can be
  audited.
* **propose** — the gate is confident about a graph-mutating label
  (``contradiction`` / ``replacement``). It does NOT write: the proposal goes to
  the batched Stage-2 confirmation rung (``#16069`` / ``#14198``), which applies
  the ``NEWER:`` direction and ``KIND:`` gates. Only a model backend can
  propose — the deterministic fallback never asserts exclusivity (#14924).
* **escalate** — the uncertain band goes to the existing batched Stage-2 LLM
  triage (``llm_choice.ask_batch`` / ``confirm_batch``).

**Backends, and why the fallback is safe.** The production backend is a local
ONNX NLI model (``TORTOISE_S3_DISPATCH_STAGE1_ONNX_PATH``) or an optional
``sentence-transformers`` cross-encoder; a cheap hosted classifier
(``s2_decision_seam.nli_scores``) is available via
``TORTOISE_S3_DISPATCH_STAGE1_BACKEND=seam``. When the optional runtime/model
artifact is absent in a minimal environment the gate falls back to a
**deterministic calibrated classifier** and DISCLOSES the degradation
(``degraded: true`` + ``degraded_reason``). The fallback only ever routes:
its auto-pass is limited to high-confidence **near-restatement entailments**
(high lexical overlap + cosine, no conflict cue), and every conflict-shaped
signal — negation asymmetry, update marker, numeric/date mismatch, antonym
pair, or high-overlap-competing-values — escalates. Lexical unrelatedness is
NEVER treated as proof of semantic compatibility, and the fallback never
decides contradiction/replacement, so exclusivity remains an inference under
constraints, never a lexical XOR (#14924). The batched Stage-2 path (#16069)
is what keeps the cost bounded when the fallback escalates.

**Spend.** Local inference is free and is recorded as decision counts, not as
an LLM call. A paid Stage-1 backend (the seam) returns calls/tokens/charge in
its stats; ``extractor_v2.rollup_dispatch_spend`` rolls those into
``stats["llm"]`` under ``dispatch_stage1`` so Stage-1 and Stage-2 spend are
both attributed (#15635, #15958).
"""
from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .env_truthy import env_flag

#: Production capture-path flag (default ON in ``extractor_v2``; ``=0`` restores
#: the pre-#17491 band-only/escalate shape, mirroring ``TORTOISE_S3_DISPATCH_ESCALATE``).
STAGE1_ENABLED_ENV = "TORTOISE_S3_DISPATCH_STAGE1"
#: ``auto`` | ``onnx`` | ``seam`` | ``deterministic``.
STAGE1_BACKEND_ENV = "TORTOISE_S3_DISPATCH_STAGE1_BACKEND"
#: Optional local cross-encoder model id (sentence-transformers) or path.
STAGE1_MODEL_ENV = "TORTOISE_S3_DISPATCH_STAGE1_MODEL"
#: Optional directory holding ``model.onnx`` + ``tokenizer.json`` for ONNX Runtime.
STAGE1_ONNX_PATH_ENV = "TORTOISE_S3_DISPATCH_STAGE1_ONNX_PATH"
STAGE1_AUTO_PASS_MIN_ENV = "TORTOISE_S3_DISPATCH_STAGE1_AUTO_PASS_MIN"
STAGE1_PROPOSE_MIN_ENV = "TORTOISE_S3_DISPATCH_STAGE1_PROPOSE_MIN"
STAGE1_MARGIN_ENV = "TORTOISE_S3_DISPATCH_STAGE1_MARGIN"

DEFAULT_STAGE1_MODEL = "cross-encoder/nli-deberta-v3-small"

#: The non-write labels the gate can auto-pass. A mutating label is never
#: auto-written (#14198 / #14924).
NON_WRITE_LABELS: frozenset[str] = frozenset({"neutral", "entailment"})
MUTATING_LABELS: frozenset[str] = frozenset({"contradiction", "replacement"})


@dataclass(frozen=True)
class Stage1Bands:
    """The caller-owned confidence bands — the model's number is NOT the verdict.

    Mirrors :class:`s2_decision_seam.Bands`: written down, overridable per call,
    validated, and recorded in the receipt so a decision names the band it was
    read through.
    """

    auto_pass_min: float = 0.86
    propose_min: float = 0.80
    min_margin: float = 0.15

    def __post_init__(self) -> None:
        for name, value in (("auto_pass_min", self.auto_pass_min),
                            ("propose_min", self.propose_min),
                            ("min_margin", self.min_margin)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(float(value)):
                raise ValueError(f"Stage1Bands.{name} must be a finite number, got {value!r}")
        if not (0.0 < self.auto_pass_min <= 1.0):
            raise ValueError("Stage1Bands.auto_pass_min must be in (0, 1]")
        if not (0.0 < self.propose_min <= 1.0):
            raise ValueError("Stage1Bands.propose_min must be in (0, 1]")
        if not (0.0 <= self.min_margin < 1.0):
            raise ValueError("Stage1Bands.min_margin must be in [0, 1)")

    def as_record(self) -> dict:
        return {"auto_pass_min": self.auto_pass_min,
                "propose_min": self.propose_min,
                "min_margin": self.min_margin}


DEFAULT_STAGE1_BANDS = Stage1Bands()


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def bands_from_env() -> Stage1Bands:
    """Resolve the bands from env, falling back to the documented defaults on
    garbage/out-of-range values (never a crash on capture)."""
    raw = {
        "auto_pass_min": _float_env(STAGE1_AUTO_PASS_MIN_ENV,
                                    DEFAULT_STAGE1_BANDS.auto_pass_min),
        "propose_min": _float_env(STAGE1_PROPOSE_MIN_ENV,
                                  DEFAULT_STAGE1_BANDS.propose_min),
        "min_margin": _float_env(STAGE1_MARGIN_ENV,
                                 DEFAULT_STAGE1_BANDS.min_margin),
    }
    try:
        return Stage1Bands(**raw)
    except ValueError:
        return DEFAULT_STAGE1_BANDS


@dataclass(frozen=True)
class Stage1Input:
    """One candidate pair's evidence for the Stage-1 gate."""

    item_id: str
    text: str
    offered: tuple[str, ...]
    a_text: str = ""
    b_text: str = ""
    a_tokens: frozenset[str] = frozenset()
    b_tokens: frozenset[str] = frozenset()
    a_answer: frozenset[str] = frozenset()
    b_answer: frozenset[str] = frozenset()
    cosine: float = 0.0
    same_source: bool | None = None
    same_author: bool | None = None
    provenance: str = ""
    shared_names: tuple[str, ...] = ()


@dataclass
class Stage1Decision:
    """One pair's routed band: ``route`` is ``auto_pass`` | ``propose`` | ``escalate``."""

    route: str
    label: str | None = None
    confidence: float = 0.0
    backend: str = "deterministic"
    model: str | None = None
    degraded: bool = False
    degraded_reason: str | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    signals: tuple[str, ...] = ()
    reason: str = ""

    def as_record(self) -> dict:
        out = {
            "route": self.route,
            "label": self.label,
            "confidence": round(float(self.confidence), 4),
            "backend": self.backend,
            "degraded": bool(self.degraded),
            "reason": self.reason,
        }
        if self.model:
            out["model"] = self.model
        if self.degraded_reason:
            out["degraded_reason"] = self.degraded_reason
        if self.probabilities:
            out["probabilities"] = {
                str(k): round(float(v), 4)
                for k, v in sorted(self.probabilities.items(),
                                   key=lambda kv: (-kv[1], kv[0]))
            }
        if self.signals:
            out["signals"] = list(self.signals)
        return out


# ── deterministic calibrated fallback ─────────────────────────────────────

#: Function words ignored in the fallback's overlap features.
_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "then", "than", "that",
    "this", "these", "those", "of", "to", "in", "on", "at", "for", "with",
    "by", "from", "as", "is", "are", "was", "were", "be", "been", "being",
    "it", "its", "their", "there", "here", "we", "you", "they", "he", "she",
    "i", "will", "would", "can", "could", "should", "may", "might", "must",
    "do", "does", "did", "has", "have", "had", "about", "into", "over",
    "under", "between", "within", "same", "also", "more", "most", "very",
    # Answer fillers (mirrors ``connection_dispatch.ANSWER_FILLER``) so a
    # restatement with a different connective does not look like a differing
    # answer on the standalone fallback path.
    "because", "reason", "reasons", "so", "therefore", "thus", "hence",
    "since", "which", "caused", "causes", "due",
})

#: Negation/refutation cues that make a pair conflict-shaped. Presence is a
#: ROUTING signal only — it escalates; it never decides exclusivity (#14924).
_NEGATION_WORDS: frozenset[str] = frozenset({
    "not", "no", "never", "none", "nothing", "nobody", "nowhere", "neither",
    "nor", "without", "cannot", "hardly", "scarcely", "barely",
    "isn", "aren", "wasn", "weren", "won", "wouldn", "shouldn", "couldn",
    "doesn", "don", "didn", "hasn", "haven", "hadn", "mustn", "unable",
    "fail", "fails", "failed", "failing", "refuse", "refuses", "refused",
    "deny", "denies", "denied", "reject", "rejects", "rejected",
    "forbid", "forbids", "forbidden", "prohibit", "prohibits", "prohibited",
    "disallow", "disallows", "disallowed", "incorrect", "false", "untrue",
    "impossible", "incompatible", "exclude", "excludes", "excluded",
    "excluding", "except", "unlike", "lacks", "lacking", "absent", "missing",
})

#: Update markers that signal a possible supersession — always escalated so the
#: direction and same-source gates in Stage 2 can judge them.
_UPDATE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r"\bno\s+longer\b",
        r"\bnot\s+anymore\b",
        r"\bnow\s+(?:uses?|is|are|has|have|allows?|requires?|supports?|ships?|reports?|sets?)\b",
        r"\bmoved\s+to\b",
        r"\bchanged\s+to\b",
        r"\bswitched\s+to\b",
        r"\bupdated\s+to\b",
        r"\bnow\s+set\s+to\b",
        r"\breplaced\s+by\b",
        r"\bsupersed(?:e|es|ed|ing)\b",
        r"\bpreviously\b",
        r"\bused\s+to\b",
        r"\binstead\s+of\b",
        r"\brevised\s+to\b",
        r"\bcorrected\s+to\b",
    )
)

_NUMERIC_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[-+−]\s*)?(?:\$\s*)?(?:[-+−]\s*)?\d+(?:[.,]\d+)?\s*%?"
    r"|\b(?:19|20)\d{2}\b"
    r"|\bq[1-4]\b"
    r"|\b(?:january|february|march|april|may|june|july|august|september|"
    r"october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|"
    r"nov|dec)\b",
    re.IGNORECASE,
)

_ANTONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"increase", "increases", "increased", "higher", "more", "raise",
               "raised", "grow", "grew", "growing", "expand", "expands",
               "expanded", "above", "exceed", "exceeds"}),
    frozenset({"decrease", "decreases", "decreased", "lower", "less", "reduce",
               "reduced", "shrink", "shrank", "cut", "below", "under", "drop",
               "dropped", "decline", "declined"}),
    frozenset({"allow", "allows", "allowed", "permit", "permits", "permitted",
               "must", "require", "requires", "required", "mandatory",
               "enable", "enabled", "include", "includes", "included"}),
    frozenset({"forbid", "forbids", "forbidden", "prohibit", "prohibits",
               "prohibited", "optional", "disallowed", "disable", "disabled",
               "exclude", "excludes", "excluded"}),
    frozenset({"always", "all", "every", "both"}),
    frozenset({"never", "none", "neither", "no"}),
    frozenset({"before", "earlier", "prior"}),
    frozenset({"after", "later", "subsequent"}),
    frozenset({"enabled", "active", "on"}),
    frozenset({"disabled", "inactive", "off"}),
    frozenset({"present", "exists", "available"}),
    frozenset({"absent", "missing", "unavailable"}),
)


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _words(text: str) -> list[str]:
    folded = str(text or "").casefold().replace("\u2019", "'")
    folded = re.sub(r"n't\b", " not", folded)
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", folded)


def _content_words(text: str) -> frozenset[str]:
    return frozenset(w for w in _words(text)
                     if w not in _STOPWORDS and len(w) > 1)


#: Only true filler words are dropped from the ordered comparison; referentials
#: (this/that/these/those), comparatives (than/more/most), modals and negation
#: stay — dropping them made a swapped comparison or a changed referent look
#: like a restatement.
_SEQUENCE_FILLER: frozenset[str] = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "because", "reason", "reasons", "so", "therefore", "thus", "hence",
    "since", "which",
})


def _content_sequence(text: str) -> list[str]:
    """Ordered non-filler words, keeping one-character values (A vs B).

    A deterministic auto-pass requires the two sequences to be EQUAL, so a
    reversed comparison (``Vendor A is cheaper than B`` vs ``B is cheaper than
    A``) or a swapped option is never folded into an entailment by bag overlap.
    """
    return [w for w in _words(text) if w not in _SEQUENCE_FILLER]


def _negation_flags(text: str, tokens: frozenset[str]) -> bool:
    words = set(_words(text))
    return bool(words & _NEGATION_WORDS) or bool(
        tokens & (_NEGATION_WORDS - {"not", "no", "never", "none", "nothing"}))


def _has_update_marker(text: str) -> bool:
    folded = str(text or "").casefold()
    return any(p.search(folded) for p in _UPDATE_PATTERNS)


def _value_tokens(text: str) -> frozenset[str]:
    return frozenset(
        m.group(0).strip().casefold().replace("\u2212", "-").replace(" ", "")
        for m in _NUMERIC_RE.finditer(str(text or "")))


def _meaning_symbols(text: str) -> tuple[str, ...]:
    """Meaning-bearing symbols (``✓``/``✗``, arrows, currency) kept in place.

    Ordered, not a set: swappable symbols (``"Build A: ✓; Build B: ✗"`` vs
    ``"Build A: ✗; Build B: ✓"``) have the same symbol set and the same word
    sequence, so an unordered comparison would fold a real conflict to the
    auto-pass. Punctuation is deliberately excluded: a period added to a
    restatement is not a changed claim.
    """
    return tuple(ch for ch in str(text or "")
                 if unicodedata.category(ch).startswith("S"))


def _antonym_conflict(words_a: set[str], words_b: set[str]) -> bool:
    for group in _ANTONYM_GROUPS:
        in_a = words_a & group
        in_b = words_b & group
        if in_a and in_b and in_a != in_b:
            return True
        # Opposite sides of the same dimension.
        for other in _ANTONYM_GROUPS:
            if other is group:
                continue
            # Only count a pair when the two groups are declared opposites
            # by adjacency in the tuple (even/odd pairs), never arbitrary.
            if ((in_a and (words_b & other)) or (in_b and (words_a & other))) \
                    and _groups_opposed(group, other):
                return True
    return False


def _groups_opposed(a: frozenset[str], b: frozenset[str]) -> bool:
    try:
        ia, ib = _ANTONYM_GROUPS.index(a), _ANTONYM_GROUPS.index(b)
    except ValueError:
        return False
    # Groups are laid out as adjacent (positive, negative) pairs.
    return (ia // 2) == (ib // 2) and ia != ib


def _pair_texts(inp: Stage1Input) -> tuple[str, str]:
    """Recover A/B statement text from an input, dropping the provenance line."""
    if inp.a_text and inp.b_text:
        return inp.a_text, inp.b_text
    raw = str(inp.text or "")
    marker = "\nB: "
    if marker in raw:
        a, _, rest = raw.partition(marker)
        b = rest.split("\n\nProvenance:", 1)[0]
        return a.removeprefix("A: ").strip(), b.strip()
    return raw.removeprefix("A: ").strip(), ""


def _deterministic_probabilities(inp: Stage1Input) -> tuple[dict[str, float],
                                                           list[str], dict]:
    """The transparent calibrated fallback.

    Returns ``(probabilities, conflict_signals, features)``. The weights are the
    documented, deterministic calibration of the public fixture; they are
    monotonic in the direction the rules state — higher lexical/semantic overlap
    raises entailment, lower overlap raises neutral, and any conflict signal
    escalates rather than being scored into a write.
    """
    a_text, b_text = _pair_texts(inp)
    a_words, b_words = set(_words(a_text)), set(_words(b_text))
    tok_a = set(inp.a_tokens) or set(_content_words(a_text))
    tok_b = set(inp.b_tokens) or set(_content_words(b_text))
    if not tok_a or not tok_b:
        return ({"neutral": 0.5, "entailment": 0.5, "contradiction": 0.0,
                 "replacement": 0.0},
                [], {"overlap_coverage": 0.0, "cosine": float(inp.cosine)})
    inter = tok_a & tok_b
    union = tok_a | tok_b
    coverage = len(inter) / max(1, min(len(tok_a), len(tok_b)))
    jaccard = len(inter) / max(1, len(union))
    ans_a, ans_b = set(inp.a_answer), set(inp.b_answer)
    if ans_a and ans_b:
        answer_overlap = len(ans_a & ans_b) / max(1, min(len(ans_a), len(ans_b)))
    else:
        answer_overlap = 0.0
    cosine = max(0.0, min(1.0, float(inp.cosine or 0.0)))

    signals: list[str] = []
    neg_a = _negation_flags(a_text, frozenset(tok_a))
    neg_b = _negation_flags(b_text, frozenset(tok_b))
    if neg_a != neg_b:
        signals.append("negation_asymmetry")
    if _has_update_marker(a_text) or _has_update_marker(b_text):
        signals.append("update_marker")
    val_a, val_b = _value_tokens(a_text), _value_tokens(b_text)
    if val_a != val_b:
        signals.append("numeric_or_date_mismatch")
    if _meaning_symbols(a_text) != _meaning_symbols(b_text):
        signals.append("symbol_mismatch")
    if _antonym_conflict(a_words, b_words):
        signals.append("antonym_pair")
    # Shared slot with competing answer tokens: the two statements share most of
    # their content but differ on the answer words. Escalate — never decide.
    disjoint_answers = bool(ans_a and ans_b and not (ans_a & ans_b))
    if coverage >= 0.5 and disjoint_answers:
        signals.append("competing_values")

    z_entail = -2.4 + 4.2 * coverage + 2.0 * answer_overlap + 1.2 * cosine
    z_neutral = (-1.8 + 2.6 * (1.0 - coverage) + 1.4 * (1.0 - cosine)
                 + 1.0 * (1.0 - jaccard))
    p_entail = _sigmoid(z_entail)
    p_neutral = _sigmoid(z_neutral)
    # The mutating labels get a probability floor only from the conflict
    # signals, and the hard conflict gate escalates them anyway. Keeping the
    # numbers explicit makes the record auditable without letting a lexical
    # rule decide a write (#14924).
    seq_a = _content_sequence(a_text)
    seq_b = _content_sequence(b_text)
    if not signals and seq_a and seq_a == seq_b:
        # Exact ordered restatement (filler words only differ): the one case
        # the deterministic fallback may resolve with high confidence.
        probs = {
            "contradiction": 0.0,
            "replacement": 0.0,
            "entailment": 0.98,
            "neutral": 0.02,
        }
    elif signals:
        p_conflict = _sigmoid(2.0 + 1.5 * len(signals) + 1.5 * coverage)
        rest = max(0.0, 1.0 - p_conflict)
        scale = p_entail + p_neutral
        probs = {
            "contradiction": p_conflict,
            "replacement": 0.0,
            "entailment": rest * (p_entail / scale if scale else 0.5),
            "neutral": rest * (p_neutral / scale if scale else 0.5),
        }
    else:
        # No conflict cue: the two non-write labels share the mass.
        scale = p_entail + p_neutral
        probs = {
            "contradiction": 0.0,
            "replacement": 0.0,
            "entailment": p_entail / scale if scale else 0.5,
            "neutral": p_neutral / scale if scale else 0.5,
        }
    features = {
        "overlap_coverage": round(coverage, 4),
        "jaccard": round(jaccard, 4),
        "answer_overlap": round(answer_overlap, 4),
        "cosine": round(cosine, 4),
    }
    return probs, signals, features


# ── optional local / hosted scorers ────────────────────────────────────────

class Stage1BackendUnavailable(RuntimeError):
    """The optional backend cannot be constructed (runtime or artifact absent)."""


_NLI_LABEL_ALIASES = {
    "contradiction": "contradiction",
    "contradicts": "contradiction",
    "entailment": "entailment",
    "entails": "entailment",
    "neutral": "neutral",
}


def _model_label_map(raw_labels: object) -> dict[int, str] | None:
    """Validate an id2label mapping as a complete 3-class NLI map.

    Partial or ambiguous maps (e.g. ``not_entailment``, duplicate classes) are
    rejected so a degenerate map cannot collapse every logit onto one label.
    """
    if not isinstance(raw_labels, Mapping):
        return None
    out: dict[int, str] = {}
    for key, value in raw_labels.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            return None
        label = str(value or "").strip().casefold()
        mapped = _NLI_LABEL_ALIASES.get(label)
        if mapped is None or idx in out or mapped in out.values():
            return None
        out[idx] = mapped
    if (set(out.values()) != {"contradiction", "entailment", "neutral"}
            or set(out) != set(range(len(out)))):
        return None
    return out


def _cross_encoder_label_map(cross_encoder: object) -> dict[int, str] | None:
    config = getattr(getattr(cross_encoder, "model", None), "config", None)
    if config is None:
        config = getattr(cross_encoder, "config", None)
    return _model_label_map(getattr(config, "id2label", None))


def _onnx_label_map(config_files: Sequence[Path]) -> dict[int, str] | None:
    for config_file in config_files:
        if not config_file.is_file():
            continue
        try:
            cfg = json.loads(config_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001, RUF100
            return None
        if not isinstance(cfg, Mapping) or "id2label" not in cfg:
            return None
        return _model_label_map(cfg.get("id2label"))
    return None

class LocalNliScorer:
    """Lazy optional local NLI scorer (ONNX Runtime preferred, cross-encoder next).

    No model is downloaded here and no heavy import runs at module import: the
    backend resolves only when a model artifact/path is supplied. Any failure
    raises :class:`Stage1BackendUnavailable`, which :func:`build_stage1_gate`
    converts into the disclosed deterministic fallback.
    """

    def __init__(self, model: str | None = None, *,
                 onnx_path: str | None = None,
                 max_length: int = 512):
        self.model = model or os.environ.get(STAGE1_MODEL_ENV, "").strip() or None
        self.onnx_path = (onnx_path
                          or os.environ.get(STAGE1_ONNX_PATH_ENV, "").strip()
                          or (self.model if self.model and os.path.isdir(self.model)
                              else None))
        self.max_length = max_length
        self._kind = ""
        self._session = None
        self._tokenizer = None
        self._cross_encoder = None
        self._labels: dict[int, str] = {0: "contradiction", 1: "entailment",
                                        2: "neutral"}
        self._load()

    def _load(self) -> None:
        if self.onnx_path:
            self._load_onnx()
            return
        self._load_cross_encoder()

    def _load_onnx(self) -> None:
        root = Path(self.onnx_path)
        candidates = [root / "model.onnx", root / "onnx" / "model_quantized.onnx",
                      root / "onnx" / "model.onnx", root]
        model_file = next((p for p in candidates if p.is_file()), None)
        if model_file is None:
            raise Stage1BackendUnavailable(
                f"ONNX model artifact not found under {root}")
        labels = _onnx_label_map([
            model_file.parent / "config.json",
            root / "onnx" / "config.json",
            root / "config.json",
        ])
        if labels is None:
            raise Stage1BackendUnavailable(
                "ONNX model config.json with a complete 3-class "
                "contradiction/entailment/neutral id2label mapping is required")
        self._labels = labels
        try:
            import onnxruntime as ort  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001, RUF100
            raise Stage1BackendUnavailable(
                f"onnxruntime is not installed ({type(exc).__name__})") from exc
        tokenizer_file = root / "tokenizer.json"
        if not tokenizer_file.is_file() and model_file.parent != root:
            tokenizer_file = model_file.parent / "tokenizer.json"
        if not tokenizer_file.is_file():
            raise Stage1BackendUnavailable(
                f"tokenizer.json not found under {root}")
        try:
            from tokenizers import Tokenizer  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001, RUF100
            raise Stage1BackendUnavailable(
                f"tokenizers is not installed ({type(exc).__name__})") from exc
        try:
            self._tokenizer = Tokenizer.from_file(str(tokenizer_file))
            if hasattr(self._tokenizer, "enable_truncation"):
                self._tokenizer.enable_truncation(max_length=self.max_length)
            self._session = ort.InferenceSession(
                str(model_file), providers=["CPUExecutionProvider"])
        except Exception as exc:  # noqa: BLE001, RUF100
            raise Stage1BackendUnavailable(
                f"ONNX model could not be loaded ({type(exc).__name__}: {exc})") from exc
        self._kind = "onnx"
        self.model = self.model or str(root)

    def _load_cross_encoder(self) -> None:
        name = self.model
        if not name:
            raise Stage1BackendUnavailable(
                "no Stage-1 NLI model configured "
                f"({STAGE1_ONNX_PATH_ENV} / {STAGE1_MODEL_ENV} unset)")
        try:
            from .heavy_imports import import_cross_encoder
            CrossEncoder = import_cross_encoder()
        except Exception as exc:  # noqa: BLE001, RUF100
            raise Stage1BackendUnavailable(
                f"sentence-transformers/torch not installed "
                f"({type(exc).__name__})") from exc
        try:
            self._cross_encoder = CrossEncoder(name, max_length=self.max_length)
        except Exception as exc:  # noqa: BLE001, RUF100
            raise Stage1BackendUnavailable(
                f"cross-encoder {name!r} could not be loaded "
                f"({type(exc).__name__}: {exc})") from exc
        labels = _cross_encoder_label_map(self._cross_encoder)
        if labels is None:
            raise Stage1BackendUnavailable(
                f"cross-encoder {name!r} does not expose a complete 3-class "
                "contradiction/entailment/neutral id2label mapping")
        self._labels = labels
        self._kind = "cross-encoder"

    def _pair_text(self, inp: Stage1Input) -> tuple[str, str]:
        return _pair_texts(inp)

    def score(self, inputs: Sequence[Stage1Input]
              ) -> tuple[dict[str, dict[str, float]], dict]:
        if self._kind == "onnx":
            return self._score_onnx(inputs)
        return self._score_cross_encoder(inputs)

    __call__ = score

    def _score_onnx(self, inputs: Sequence[Stage1Input]
                    ) -> tuple[dict[str, dict[str, float]], dict]:
        out: dict[str, dict[str, float]] = {}
        for inp in inputs:
            a, b = self._pair_text(inp)
            enc = self._tokenizer.encode(a, b)
            ids = enc.ids
            feed = {
                "input_ids": [ids],
                "attention_mask": [enc.attention_mask],
            }
            if enc.type_ids and any(enc.type_ids):
                feed["token_type_ids"] = [enc.type_ids]
            input_names = {i.name for i in self._session.get_inputs()}
            kwargs = {k: v for k, v in feed.items() if k in input_names}
            logits = self._session.run(None, kwargs)[0]
            values = logits.tolist() if hasattr(logits, "tolist") else logits
            if (isinstance(values, (list, tuple)) and values
                    and isinstance(values[0], (list, tuple))):
                row = [float(x) for x in values[0]]
            elif isinstance(values, (list, tuple)):
                row = [float(x) for x in values]
            else:
                row = [float(values)]
            if len(row) != len(self._labels):
                raise Stage1BackendUnavailable(
                    f"ONNX model returned {len(row)} logits; expected "
                    f"{len(self._labels)} NLI classes")
            m = max(row)
            exps = [math.exp(x - m) for x in row]
            total = sum(exps) or 1.0
            probs: dict[str, float] = {}
            for idx, value in enumerate(exps):
                label = self._labels.get(idx)
                if label:
                    probs[label] = value / total
            out[inp.item_id] = probs
        return out, {"calls": 0, "cost_usd": 0.0, "local": True,
                     "inferences": len(inputs), "backend": "onnx",
                     "model": self.model}

    def _score_cross_encoder(self, inputs: Sequence[Stage1Input]
                             ) -> tuple[dict[str, dict[str, float]], dict]:
        pairs = [self._pair_text(inp) for inp in inputs]
        preds = self._cross_encoder.predict(pairs)
        out: dict[str, dict[str, float]] = {}
        for pos, inp in enumerate(inputs):
            raw = preds[pos]
            row = [float(x) for x in raw] if hasattr(raw, "__iter__") else [float(raw)]
            if len(row) != len(self._labels):
                raise Stage1BackendUnavailable(
                    f"cross-encoder returned {len(row)} logits; expected "
                    f"{len(self._labels)} NLI classes")
            m = max(row)
            exps = [math.exp(x - m) for x in row]
            total = sum(exps) or 1.0
            out[inp.item_id] = {
                self._labels.get(i, str(i)): exps[i] / total
                for i in range(len(row))
            }
        return out, {"calls": 0, "cost_usd": 0.0, "local": True,
                     "inferences": len(inputs), "backend": "cross-encoder",
                     "model": self.model}


class SeamNliScorer:
    """Optional cheap hosted Stage-1 scorer over ``s2_decision_seam.nli_scores``."""

    def __init__(self, *, provider: object = None, transport=None,
                 batch_size: int | None = None, timeout: float | None = None):
        self.provider = provider
        self.transport = transport
        self.batch_size = batch_size
        self.timeout = timeout

    def score(self, inputs: Sequence[Stage1Input]
              ) -> tuple[dict[str, dict[str, float]], dict]:
        from .s2_decision_seam import nli_stage1_scorer

        scorer = nli_stage1_scorer(
            provider=self.provider, transport=self.transport,
            batch_size=self.batch_size or 40,
            timeout=self.timeout or 30.0)
        rows = [(inp.item_id, inp.text, tuple(inp.offered)) for inp in inputs]
        dists, stats = scorer(rows)
        stats = dict(stats or {})
        stats["local"] = False
        stats["backend"] = "seam"
        unavailable = int(stats.get("unavailable") or 0)
        calls = int(stats.get("calls") or 0)
        stats["attempted"] = max(int(stats.get("attempted") or 0),
                                 calls + unavailable)
        if calls and not stats.get("cost_reported") and stats.get("cost_usd") is None:
            stats["calls_without_cost"] = int(
                stats.get("calls_without_cost") or 0) + calls
        return dists, stats

    __call__ = score


# ── the gate ───────────────────────────────────────────────────────────────

def _canonical(label: object) -> str:
    return str(label or "").strip().casefold()


def _normalise_probs(raw: Mapping[str, object] | None,
                     offered: Sequence[str]) -> dict[str, float] | None:
    if not isinstance(raw, Mapping):
        return None
    offered_by_canon = {_canonical(lbl): str(lbl) for lbl in offered}
    out: dict[str, float] = {}
    total = 0.0
    for lbl in offered:
        value = raw.get(lbl)
        if value is None:
            value = raw.get(_canonical(lbl))
        try:
            num = float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            return None
        if not math.isfinite(num) or num < 0.0:
            return None
        out[str(lbl)] = num
        total += num
    if total <= 0.0:
        return None
    # If the producer returned extra labels (e.g. an escape label) and the
    # offered mass is tiny, refuse rather than silently renormalising noise.
    extra = sum(
        float(v) for k, v in raw.items()
        if isinstance(v, (int, float)) and _canonical(k) not in offered_by_canon
        and math.isfinite(float(v)) and float(v) > 0.0)
    if extra > 0.0 and total < 0.5:
        return None
    return {k: v / total for k, v in out.items()}


class Stage1NliGate:
    """The calibrated Stage-1 triage gate (AD-2 / #17491)."""

    def __init__(self, *, scorer: Callable[[Sequence[Stage1Input]],
                                           tuple[dict[str, dict[str, float]], dict]]
                                           | None = None,
                 bands: Stage1Bands | None = None,
                 backend: str = "deterministic",
                 model: str | None = None,
                 degraded: bool = False,
                 degraded_reason: str | None = None):
        self._scorer = scorer
        self.bands = bands or bands_from_env()
        self.backend = backend
        self.model = model
        self.degraded = bool(degraded)
        self.degraded_reason = degraded_reason

    def _decide_from_probs(self, inp: Stage1Input,
                           raw_probs: Mapping[str, object] | None,
                           *, backend: str, model: str | None,
                           degraded: bool, degraded_reason: str | None,
                           features: Mapping | None = None) -> Stage1Decision:
        offered = list(inp.offered)
        probs = _normalise_probs(raw_probs, offered)
        if probs is None:
            return Stage1Decision(
                route="escalate", backend=backend, model=model,
                degraded=degraded, degraded_reason=degraded_reason,
                reason="backend returned no usable probability distribution; "
                       "escalated to batched Stage-2")
        ranked = sorted(probs.items(), key=lambda kv: (-kv[1], kv[0]))
        top_label, top_p = ranked[0]
        second_p = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = top_p - second_p
        canon = _canonical(top_label)
        base = {
            "backend": backend, "model": model,
            "degraded": degraded, "degraded_reason": degraded_reason,
            "probabilities": probs,
        }
        if canon in NON_WRITE_LABELS:
            if top_p >= self.bands.auto_pass_min and margin >= self.bands.min_margin:
                return Stage1Decision(
                    route="auto_pass", label=top_label, confidence=top_p,
                    reason=(f"confident non-write ({canon} {top_p:.3f}, "
                            f"margin {margin:.3f}) — no LLM call"),
                    **base)
            return Stage1Decision(
                route="escalate", label=None, confidence=top_p,
                reason=(f"non-write {canon} below auto-pass band "
                        f"({top_p:.3f} < {self.bands.auto_pass_min}, margin "
                        f"{margin:.3f})"),
                **base)
        if canon in MUTATING_LABELS:
            if top_p >= self.bands.propose_min and margin >= self.bands.min_margin:
                return Stage1Decision(
                    route="propose", label=top_label, confidence=top_p,
                    reason=(f"confident mutating proposal ({canon} {top_p:.3f}, "
                            f"margin {margin:.3f}) — routed to Stage-2 confirm"),
                    **base)
            return Stage1Decision(
                route="escalate", label=None, confidence=top_p,
                reason=(f"mutating {canon} below propose band ({top_p:.3f} < "
                        f"{self.bands.propose_min}, margin {margin:.3f})"),
                **base)
        return Stage1Decision(
            route="escalate", label=None, confidence=top_p,
            reason=f"label {top_label!r} is not a triage label; escalated",
            **base)

    def decide(self, inp: Stage1Input) -> Stage1Decision:
        decisions, _stats = self.decide_many([inp])
        return decisions[0]

    def decide_many(self, inputs: Sequence[Stage1Input]
                    ) -> tuple[list[Stage1Decision], dict]:
        """Route every pair; never raises.

        On a backend failure the gate falls back to the deterministic classifier
        for the whole batch and records ``degraded: true`` + the reason.
        """
        inputs = list(inputs)
        stats: dict = {
            "enabled": True,
            "backend": self.backend,
            "model": self.model,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "pairs": len(inputs),
            "auto_pass": 0,
            "propose": 0,
            "escalate": 0,
            "by_route": {},
            "local": True,
            "calls": 0,
            "attempted": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "prompt_cache_hit_tokens": 0,
            "cost_usd": 0.0,
            "cost_reported": False,
            "calls_without_cost": 0,
            "provider": None,
            "bands": self.bands.as_record(),
        }
        decisions: list[Stage1Decision] = []
        scored: dict[str, dict[str, float]] = {}
        score_stats: dict = {}
        backend = self.backend
        model = self.model
        degraded = self.degraded
        degraded_reason = self.degraded_reason

        if self._scorer is not None and inputs:
            try:
                scored, score_stats = self._scorer(inputs)
                if not isinstance(scored, Mapping):
                    raise TypeError("scorer returned a non-mapping")
                score_stats = dict(score_stats or {})
            except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
                scored, score_stats = {}, {}
                degraded = True
                backend = "deterministic"
                model = None
                degraded_reason = (
                    f"Stage-1 scorer unavailable ({type(exc).__name__}: {exc}) — "
                    "fell back to the deterministic calibrated classifier")
                stats["backend"] = backend
                stats["model"] = model
                stats["degraded"] = True
                stats["degraded_reason"] = degraded_reason
            else:
                if score_stats.get("backend"):
                    backend = str(score_stats["backend"])
                if score_stats.get("model"):
                    model = str(score_stats["model"])
                if score_stats.get("local") is False:
                    stats["local"] = False
                    stats["calls"] = int(score_stats.get("calls") or 0)
                    stats["attempted"] = int(score_stats.get("attempted") or 0)
                    stats["input_tokens"] = int(score_stats.get("input_tokens") or 0)
                    stats["output_tokens"] = int(score_stats.get("output_tokens") or 0)
                    stats["prompt_cache_hit_tokens"] = int(
                        score_stats.get("prompt_cache_hit_tokens") or 0)
                    stats["cost_usd"] = float(score_stats.get("cost_usd") or 0.0)
                    stats["cost_reported"] = bool(score_stats.get("cost_reported"))
                    stats["calls_without_cost"] = int(
                        score_stats.get("calls_without_cost") or 0)
                    stats["provider"] = score_stats.get("provider")
                    stats["model_served"] = score_stats.get("model_served")
                    stats["unavailable"] = int(score_stats.get("unavailable") or 0)
                    if int(score_stats.get("unavailable") or 0) and not scored:
                        degraded = True
                        backend = "deterministic"
                        model = None
                        degraded_reason = (
                            "Stage-1 backend unavailable "
                            f"({score_stats.get('unavailable_reason') or 'no answer'}) "
                            "— fell back to the deterministic calibrated classifier")
                if not scored and inputs:
                    degraded = True
                    degraded_reason = degraded_reason or (
                        "Stage-1 backend returned no probabilities — fell back "
                        "to the deterministic calibrated classifier")
                stats["backend"] = backend
                stats["model"] = model
                stats["degraded"] = degraded
                stats["degraded_reason"] = degraded_reason

        # Keep the model-scoring state immutable across the loop: a partial
        # batch (one missing score) must not relabel later model-scored pairs
        # as deterministic/degraded or downgrade their valid proposals.
        model_backend = backend
        model_name = model
        model_degraded = degraded
        model_degraded_reason = degraded_reason
        any_unscored = False
        for inp in inputs:
            raw = scored.get(inp.item_id) if isinstance(scored, Mapping) else None
            if raw is not None:
                dec = self._decide_from_probs(
                    inp, raw, backend=model_backend, model=model_name,
                    degraded=model_degraded,
                    degraded_reason=model_degraded_reason)
            else:
                any_unscored = True
                probs, signals, _features = _deterministic_probabilities(inp)
                _fallback_degraded = (bool(scored) or model_degraded
                                      or self.degraded)
                _fallback_reason = (model_degraded_reason or
                                    self.degraded_reason or
                                    ("some pairs lacked a Stage-1 model score — "
                                     "fell back to the deterministic classifier"
                                     if scored else None))
                dec = self._decide_from_probs(
                    inp, probs, backend=(
                        "deterministic" if not scored else "deterministic_fallback"),
                    model=None, degraded=_fallback_degraded,
                    degraded_reason=_fallback_reason)
                if signals:
                    # Conflict-shaped pair: escalate regardless of the scores;
                    # the deterministic fallback never auto-passes a conflict.
                    dec.route = "escalate"
                    dec.label = None
                    dec.confidence = 0.0
                    dec.signals = tuple(signals)
                    dec.reason = (
                        "deterministic fallback saw conflict signal(s) "
                        f"{', '.join(signals)} — escalated to batched Stage-2")
                elif dec.route == "auto_pass":
                    # Lexical unrelatedness cannot prove semantic
                    # compatibility ("requires private deployment" vs "was a
                    # standard rollout" shares almost no words and is a real
                    # contradiction), and bag overlap cannot see a swapped
                    # comparison ("Vendor A is cheaper than B" vs the reverse).
                    # The deterministic fallback therefore auto-passes ONLY a
                    # filler-varied restatement whose ordered content sequence
                    # is identical; everything else escalates to the batched
                    # Stage-2 model.
                    _a_text, _b_text = _pair_texts(inp)
                    seq_a = _content_sequence(_a_text)
                    seq_b = _content_sequence(_b_text)
                    if dec.label != "entailment" or not seq_a or seq_a != seq_b:
                        dec.route = "escalate"
                        dec.label = None
                        dec.reason = (
                            "deterministic fallback auto-passes only ordered "
                            "near-restatement entailments; escalated to batched "
                            "Stage-2")
                    else:
                        dec.reason = (
                            f"deterministic fallback auto-passed {dec.label} "
                            f"(confidence {dec.confidence:.3f}) — no LLM call")
                    dec.signals = ()
            # A deterministic fallback must never propose a mutating write.
            if dec.route == "propose" and dec.backend.startswith("deterministic"):
                dec.route = "escalate"
                dec.label = None
                dec.reason = ("deterministic gate cannot propose a mutating "
                              "label — escalated to batched Stage-2")
            decisions.append(dec)
            stats["by_route"][dec.route] = stats["by_route"].get(dec.route, 0) + 1
            if dec.route == "auto_pass":
                stats["auto_pass"] += 1
            elif dec.route == "propose":
                stats["propose"] += 1
            else:
                stats["escalate"] += 1
        if any_unscored and scored:
            stats["degraded"] = True
            stats["degraded_reason"] = (
                model_degraded_reason or
                "some pairs lacked a Stage-1 model score — fell back to the "
                "deterministic classifier")
        elif stats["degraded"] and stats["degraded_reason"] is None:
            stats["degraded_reason"] = model_degraded_reason
        return decisions, stats


def _resolve_scorer(backend: str) -> tuple[Stage1NliGate, str | None]:
    """Build the requested backend, or return the deterministic fallback gate
    plus the reason it was degraded."""
    if backend == "deterministic":
        return Stage1NliGate(backend="deterministic"), None
    if backend == "seam":
        try:
            from .s2_decision_seam import nli_stage1_scorer  # noqa: F401
            return Stage1NliGate(scorer=SeamNliScorer(), backend="seam",
                                 model="nli-stage1"), None
        except Exception as exc:  # noqa: BLE001, RUF100
            return (Stage1NliGate(
                backend="deterministic", degraded=True,
                degraded_reason=(f"seam Stage-1 backend unavailable "
                                 f"({type(exc).__name__}: {exc}) — using the "
                                 "deterministic calibrated classifier")), str(exc))
    if backend in ("onnx", "local", "cross-encoder", "auto"):
        try:
            local = LocalNliScorer()
            return (Stage1NliGate(
                scorer=local.score,
                backend="onnx" if local._kind == "onnx" else "cross-encoder",
                model=local.model), None)
        except Stage1BackendUnavailable as exc:
            # auto/deterministic-style fallback is the normal minimal-env path:
            # disclose it rather than pretending a model ran.
            return (Stage1NliGate(
                backend="deterministic", degraded=True,
                degraded_reason=(f"optional local NLI runtime/model artifact "
                                 f"unavailable ({exc}) — using the deterministic "
                                 "calibrated classifier")), str(exc))
        except Exception as exc:  # noqa: BLE001, RUF100
            return (Stage1NliGate(
                backend="deterministic", degraded=True,
                degraded_reason=(f"optional local NLI backend failed "
                                 f"({type(exc).__name__}: {exc}) — using the "
                                 "deterministic calibrated classifier")), str(exc))
    return (Stage1NliGate(
        backend="deterministic", degraded=True,
        degraded_reason=(f"unknown {STAGE1_BACKEND_ENV}={backend!r} — using "
                         "the deterministic calibrated classifier")), "unknown")


def build_stage1_gate(*, backend: str | None = None,
                      scorer: Callable[[Sequence[Stage1Input]],
                                       tuple[dict[str, dict[str, float]], dict]]
                                       | None = None,
                      bands: Stage1Bands | None = None) -> Stage1NliGate:
    """Construct the production gate (never raises).

    ``backend`` resolution: explicit kwarg > ``TORTOISE_S3_DISPATCH_STAGE1_BACKEND``
    > ``auto`` (local ONNX/cross-encoder if configured, else the deterministic
    calibrated fallback with a disclosed reason).
    """
    if scorer is not None:
        return Stage1NliGate(scorer=scorer, bands=bands, backend="injected")
    chosen = (backend or os.environ.get(STAGE1_BACKEND_ENV, "").strip().lower()
              or "auto")
    gate, _reason = _resolve_scorer(chosen)
    if bands is not None:
        gate.bands = bands
    else:
        gate.bands = bands_from_env()
    return gate


def stage1_enabled() -> bool:
    """Production wiring flag — default ON (AD-2), explicit ``=0`` disarms."""
    return env_flag(STAGE1_ENABLED_ENV, True)
