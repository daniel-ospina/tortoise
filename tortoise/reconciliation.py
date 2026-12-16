"""Reconciliation of the second divergence surface — Postgres (truth) ↔ FalkorDB (cache).

**§17.2 / #7952, epic #7879.** ``STORAGE-ARCHITECTURE.md`` §3 covers ONE
divergence surface — journal ↔ projection — with five mechanisms. The 2026-10-08
hybrid ruling (§2.0) adds a SECOND: the record is the truth and the graph is a
derived cache, so **``truth == cache`` must be checkable, not assumed**. This
module is that check.

**WHY A NUMBER AND NOT A BOOLEAN.** A boolean answer is strictly weaker in the
one direction that matters: ``False`` cannot distinguish *"the cache is behind
the record"* (a projection lag, cheap to repair) from *"the cache holds a node
the record does not"* (a **second writer** — the chokepoint §17.1/#7951 exists
to forbid, and the signature that the cache is no longer derived). It also
cannot distinguish either from "nothing was compared". Divergence is therefore
reported as **integer counts**, and the counts are separated by direction:

``checked``           node keys present in either side (the denominator)
``missing_in_cache``  in the record, absent from the cache  → the cache is behind
``extra_in_cache``    in the cache, absent from the record  → ⭐ a chokepoint
                      violation: something wrote the cache directly
``field_mismatches``  present on both sides, value differs   → a stale value
``form_normalized``   present on both sides, value differs in STORED FORM only
                      (a vector's ``float32`` width, or a boolean spelled
                      ``'true'`` in the record's ``text`` column) → reported
                      apart, so a faithful projection reaches zero without the
                      stored-form decision becoming invisible (#8615, #9184)
``divergent``         node keys differing in any of the ways above — a stored-form
                      normalization is NOT one of them: it reports AGREEMENT,
                      and says so through ``form_normalized``

**FAIL-CLOSED, because a reconciliation that cannot see both sides is not a
reconciliation.** :func:`reconcile` raises :class:`ReconciliationUnavailable`
when either side cannot be read, rather than returning a zero-divergence
report: an unreadable store reported as ``divergent == 0`` is the #1382 class —
a gate that cannot read its evidence reporting success. Callers that hold plain
views in hand use :func:`reconcile_views`, which has no such state.
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from .stored_form import (
    BOOLEAN_FORM_PROPS,
    STORED_VECTOR_PROPS,
    declared_boolean,
    declares_verbatim,
    narrow_to_stored_width,
)

#: How two sides relate for ONE property — the comparison's three outcomes.
FIELD_AGREE = "agree"
FIELD_FORM = "form"
FIELD_DIVERGENT = "divergent"

#: How many divergent keys a report carries verbatim. The COUNTS are the
#: contract; the sample exists so an operator can look, and is bounded so a
#: wholesale divergence does not build an unbounded payload.
SAMPLE_LIMIT = 20


class ReconciliationUnavailable(RuntimeError):
    """A side of the comparison could not be read — divergence is UNKNOWN.

    Raised rather than reported, so that "the record is unreadable" can never
    be rendered as "the two stores agree" (the #1382 class).
    """


def _canonical(value: object) -> object:
    """A comparable form for one property value.

    ``dict`` keys and ``set`` members have no order, so both are sorted; tuples
    and lists are compared by position. Numbers are compared by exact value —
    a tolerant comparator is a separate decision with its own recorded bounds
    (``tortoise/consistency.py``'s ``_values_equal`` is the precedent for the
    journal half), and silently adopting a tolerance here would hide small
    drifts this check exists to surface.

    ⛔ EXACT, WITH ONE STORAGE-FORM EXCEPTION THAT IS NOT A TOLERANCE. A vector
    property is held by the cache at the engine's ``float32`` width while the
    record holds the ``float64`` it was given, so an exact comparison of a
    FAITHFUL projection compares two different numbers and can never go green
    (#8615, measured: record ``[0.1, 0.2]`` vs cache
    ``[0.10000000149011612, 0.20000000298023224]``). :func:`_props_agree`
    narrows the TRUTH side to the width the projection writes — the same
    numbers in the store's own representation, not a magnitude anyone chose —
    and still compares EXACTLY. See :mod:`tortoise.stored_form` for the rule,
    why it is not a tolerance, and why the cache side is not narrowed.
    """
    # Python bool is an int subclass. Graph predicates distinguish true
    # from 1 and false from 0, including inside a property list. Only the
    # explicit BOOLEAN_FORM_PROPS exception below accepts alternate forms.
    if isinstance(value, bool):
        return (bool, value)
    # Preserve collection kind even when empty. An object must never
    # compare equal to a sequence of pairs (or an empty array).
    if isinstance(value, Mapping):
        return (dict, tuple(sorted((str(k), _canonical(v)) for k, v in value.items())))
    if isinstance(value, (set, frozenset)):
        return (set, tuple(sorted(repr(_canonical(v)) for v in value)))
    if isinstance(value, (list, tuple)):
        return tuple(_canonical(v) for v in value)
    return value


def _props_agree(prop: str, truth_props: Mapping, cache_props: Mapping) -> bool:
    """Do the two sides hold this property's value in agreement?

    ``True`` for either agreeing outcome :func:`_props_relation` reports
    (``FIELD_AGREE`` / ``FIELD_FORM``). Defined in terms of that ONE function so
    the whole-view comparison (:func:`_equal_view`), the focused count
    (:func:`divergent_key_count`) and the field counts in
    :func:`reconcile_views` cannot drift apart.
    """
    return _props_relation(prop, truth_props, cache_props) != FIELD_DIVERGENT


def _props_relation(prop: str, truth_props: Mapping, cache_props: Mapping) -> str:
    """How the two sides relate for ONE property — the comparison's ONE home.

    Both properties are PRESENT on both sides (the caller checks presence
    first — a ``None`` and an absence are a divergence, not agreement).

    ``FIELD_AGREE`` by exact value. ``FIELD_FORM`` when they agree only after a
    STORED-FORM rule normalises them — reported apart, so the decision is
    visible in the report rather than silently absorbed. ``FIELD_DIVERGENT``
    otherwise.

    Two stored-form rules, both from :mod:`tortoise.stored_form`:

    * **vectors** (:data:`STORED_VECTOR_PROPS`) — the truth side is narrowed to
      the width the cache stores, UNLESS either side declares
      ``embedding_verbatim``, in which case the value is stored un-narrowed and
      compared exactly (#8615). The marker is read through
      :func:`declares_verbatim`, NOT :func:`is_verbatim`'s truthiness: a record
      holding ``'false'`` means "the store narrows", and reading it truthily
      (``bool('false') is True``) would report a faithful ``f32`` cache as a
      permanent divergence — #8615's symptom reached through #9184's spelling.
      The CACHE side is never narrowed: the acceptance window is the exact
      rounding of the RECORD's value, a single point rather than the band a
      two-sided narrowing would allow. Both sides must be sequences for the
      narrowing to apply — a scalar under a vector property name is not a
      vector, and the exact comparison above has already decided it.
    * **boolean-valued properties** (:data:`BOOLEAN_FORM_PROPS`) — the record's
      column is ``text`` and the cache's property is a boolean, so the two sides
      are compared by the boolean they DECLARE (:func:`declared_boolean`), in
      both directions (#9184). A value outside the declared vocabulary keeps
      the exact comparison, so a genuinely different marker is still a
      divergence.
    """
    truth_value = truth_props[prop]
    cache_value = cache_props[prop]
    if _canonical(truth_value) == _canonical(cache_value):
        return FIELD_AGREE
    if prop in BOOLEAN_FORM_PROPS:
        truth_bool = declared_boolean(truth_value)
        if truth_bool is not None and truth_bool == declared_boolean(cache_value):
            return FIELD_FORM
    if prop not in STORED_VECTOR_PROPS or declares_verbatim(truth_props, cache_props):
        return FIELD_DIVERGENT
    if not isinstance(truth_value, (list, tuple)) \
            or not isinstance(cache_value, (list, tuple)):
        return FIELD_DIVERGENT
    # float() also accepts numeric strings and booleans. Width conversion
    # is valid only for actual numbers in the record vector.
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in truth_value):
        return FIELD_DIVERGENT
    narrowed = narrow_to_stored_width(truth_value)
    # `None` means the truth value is not a numeric vector: the store could not
    # have narrowed it either, so the exact comparison stands.
    if narrowed is not None and _canonical(narrowed) == _canonical(cache_value):
        return FIELD_FORM
    return FIELD_DIVERGENT


@dataclass(frozen=True)
class ReconciliationReport:
    """One reconciliation result. Every field but ``divergent_keys`` is a COUNT.

    There is deliberately no ``coherent`` / ``ok`` boolean: the decision to
    call a divergence acceptable (and at what threshold) belongs to the caller,
    and a convenience boolean is how a directional count stops being read.
    """

    checked: int
    divergent: int
    missing_in_cache: int
    extra_in_cache: int
    field_mismatches: int
    divergent_keys: tuple[str, ...] = ()
    truth_side: str = "record"
    cache_side: str = "cache"
    #: Fields that agree only after a STORED-FORM rule normalised them — the
    #: vector width (#8615) and the boolean form of ``embedding_verbatim``
    #: (#9184). Kept OUT of ``field_mismatches`` because a faithful projection
    #: must be able to reach zero, and kept as its OWN count because otherwise
    #: the decision would be invisible: a comparison that forgives a difference
    #: has to say so (#9184: *"surfaced as its own named count"*).
    #:
    #: ⚠️ APPENDED LAST on purpose (#9189 review): this class is frozen but not
    #: ``kw_only``, so a field inserted BEFORE the pre-existing defaulted ones
    #: silently re-binds a positional construction — ``ReconciliationReport(1,
    #: 0, 0, 0, 0, ("k",))`` would have put ``"k"`` in ``form_normalized`` and
    #: left ``divergent_keys`` empty, i.e. the new count would eat a caller's
    #: sample. Pinned by
    #: ``tests/test_reconciliation.py::test_a_positional_construction_keeps_its_pre_existing_fields``.
    form_normalized: int = 0

    def as_dict(self) -> dict:
        """The machine-readable shape (JSON-safe — tuples become lists)."""
        return {
            "truth_side": self.truth_side,
            "cache_side": self.cache_side,
            "checked": self.checked,
            "divergent": self.divergent,
            "missing_in_cache": self.missing_in_cache,
            "extra_in_cache": self.extra_in_cache,
            "field_mismatches": self.field_mismatches,
            "form_normalized": self.form_normalized,
            "divergent_keys": list(self.divergent_keys),
        }

    def render(self) -> str:
        """A one-line operator summary — divergence as a NUMBER, in context."""
        line = (
            f"{self.truth_side} vs {self.cache_side}: "
            f"{self.divergent} divergent of {self.checked} checked "
            f"(missing_in_cache={self.missing_in_cache}, "
            f"extra_in_cache={self.extra_in_cache}, "
            f"field_mismatches={self.field_mismatches}"
        )
        # Only when a stored-form rule actually forgave something: the default
        # line stays byte-identical for a comparison that needed no rule.
        if self.form_normalized:
            line += f", form_normalized={self.form_normalized}"
        return line + ")"


def reconcile_views(truth: Mapping[str, Mapping], cache: Mapping[str, Mapping],
                    *, sample_limit: int = SAMPLE_LIMIT,
                    truth_side: str = "record",
                    cache_side: str = "cache") -> ReconciliationReport:
    """Compare two keyed views of the same scope and COUNT the divergences.

    Both sides are ``{key: {property: value}}``. A missing side of a key is a
    divergence, not an absence to be skipped — that is the entire point (an
    unpresent key on one side is exactly what a second writer produces).

    A per-key value that is NOT a property mapping is compared WHOLE (the same
    comparison :func:`divergent_key_count` uses) rather than coerced to ``{}``:
    the coercion made two differing values — or a ``None``-valued property
    against an absent one — compare equal and report agreement, an impossible
    comparison reported as success (the #1382 class :func:`reconcile` refuses
    at the top level). ``field_mismatches`` counts such a value as ONE field.

    ``sample_limit`` bounds only the reported key sample; the counts are exact.
    """
    if sample_limit < 0:
        raise ValueError(f"sample_limit must be >= 0, got {sample_limit}")
    truth_keys = set(truth)
    cache_keys = set(cache)
    checked = len(truth_keys | cache_keys)

    missing_in_cache = 0
    extra_in_cache = 0
    field_mismatches = 0
    form_normalized = 0
    value_divergent = 0
    divergent_keys: list[str] = []

    def _sample(key: object) -> None:
        if len(divergent_keys) < sample_limit:
            divergent_keys.append(str(key))

    for key in truth_keys - cache_keys:
        missing_in_cache += 1
        _sample(key)
    for key in cache_keys - truth_keys:
        extra_in_cache += 1
        _sample(key)
    for key in truth_keys & cache_keys:
        truth_props = truth[key]
        cache_props = cache[key]
        if isinstance(truth_props, Mapping) and isinstance(cache_props, Mapping):
            # Field-by-field, and PRESENCE-AWARE: a property present with
            # value ``None`` on one side and absent on the other is a
            # divergence (`set(keys)` differs), not `None == None`.
            for prop in set(truth_props) | set(cache_props):
                if prop not in truth_props or prop not in cache_props:
                    field_mismatches += 1
                    continue
                relation = _props_relation(prop, truth_props, cache_props)
                if relation == FIELD_FORM:
                    form_normalized += 1
                elif relation == FIELD_DIVERGENT:
                    field_mismatches += 1
        elif not _equal_view(truth_props, cache_props):
            # An uncomparable per-key value cannot be counted field by field;
            # the whole value is one mismatch.
            field_mismatches += 1
        # Divergence is decided by the SAME comparison the focused count uses,
        # so `reconcile_views` and `divergent_key_count` cannot drift apart.
        if not _equal_view(truth_props, cache_props):
            value_divergent += 1
            _sample(key)

    return ReconciliationReport(
        checked=checked,
        divergent=missing_in_cache + extra_in_cache + value_divergent,
        missing_in_cache=missing_in_cache,
        extra_in_cache=extra_in_cache,
        field_mismatches=field_mismatches,
        form_normalized=form_normalized,
        divergent_keys=tuple(divergent_keys),
        truth_side=truth_side,
        cache_side=cache_side,
    )


def _equal_view(a: object, b: object) -> bool:
    """Whole-view equality, on the same per-property rule ``reconcile_views`` uses.

    Routed through :func:`_props_agree` rather than a second comparison, so the
    storage-form narrowing cannot exist on one path and not the other — the
    drift that would let the full reconciliation and ``divergent_key_count``
    disagree about the same two views.
    """
    if not isinstance(a, Mapping) or not isinstance(b, Mapping):
        return a == b
    if set(a) != set(b):
        return False
    return all(_props_agree(k, a, b) for k in a)


def reconcile(record_reader: Callable[[], Mapping[str, Mapping]],
              cache_reader: Callable[[], Mapping[str, Mapping]],
              *, sample_limit: int = SAMPLE_LIMIT,
              truth_side: str = "record",
              cache_side: str = "cache") -> ReconciliationReport:
    """Read BOTH sides and reconcile them — or raise.

    The two readers are the seam: until the record's own read path exists
    (#7970) and the cache is projected one way from it (#7971), the callers are
    free to supply any keyed view of the same scope. A reader that raises, or
    that returns something which is not a mapping, makes the comparison
    impossible — and an impossible comparison must not be reported as
    agreement.
    """
    def _read(reader: Callable[[], Mapping[str, Mapping]], side: str):
        try:
            view = reader()
        except Exception as e:
            raise ReconciliationUnavailable(
                f"{side} is unreadable ({type(e).__name__}: {e}) — divergence "
                f"is UNKNOWN, not zero") from e
        if not isinstance(view, Mapping):
            raise ReconciliationUnavailable(
                f"{side} did not return a keyed view "
                f"({type(view).__name__}) — divergence is UNKNOWN, not zero")
        return view

    truth = _read(record_reader, truth_side)
    cache = _read(cache_reader, cache_side)
    return reconcile_views(
        truth, cache, sample_limit=sample_limit,
        truth_side=truth_side, cache_side=cache_side)


def divergent_key_count(keys: Iterable[str], truth: Mapping[str, Mapping],
                        cache: Mapping[str, Mapping]) -> int:
    """A focused count over a NAMED key set — the continuous-check primitive.

    A full reconciliation over a large scope is expensive; a continuous check
    normally watches a declared sample (the nodes a write just touched). This
    counts how many of ``keys`` disagree, on the same canonical comparison, so
    the sampled check and the full one cannot drift apart.
    """
    count = 0
    for key in keys:
        if key not in truth or key not in cache or not _equal_view(truth[key], cache[key]):
            count += 1
    return count


def label_digest(view: Mapping[str, Mapping]) -> str:
    """A deterministic SHA-256 over one label's keyed view (#15905).

    Hashed over the SORTED ``(key, _canonical(props))`` pairs, so two views
    holding the same nodes hash identically regardless of the order they were
    scanned in. ``_canonical`` is the comparison's existing normalization (dict
    keys and set members sorted), so the digest and :func:`reconcile_views`
    agree about what "same" means — EXCEPT that the digest is EXACT: a
    stored-form difference (a float32 vector against the record's float64) is a
    digest mismatch even where the comparison reports form-AGREEMENT. The digest
    is a fast drift locator, not a second verdict.
    """
    canonical = tuple(
        (str(key), _canonical(view[key])) for key in sorted(view, key=str)
    )
    return hashlib.sha256(repr(canonical).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class KindDiff:
    """One label's divergence, for the kind-by-kind rebuild diff (#15905).

    ``truth_digest``/``cache_digest`` are the deterministic :func:`label_digest`
    of each side; they differ exactly when the two sides are not byte-identical
    in canonical form, which locates the drifted label before the counts are
    read. The counts are :func:`reconcile_views`'s — exact — and ``diff_keys``
    is the bounded first-N sample of the keys that differ (missing, extra, or
    value-divergent).
    """

    label: str
    truth_count: int
    cache_count: int
    truth_digest: str
    cache_digest: str
    missing_in_cache: int
    extra_in_cache: int
    field_mismatches: int
    diff_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompareResult:
    """The kind-by-kind rebuild diff: one :class:`KindDiff` per label (#15905).

    ``total_divergent`` is the exact divergent-key count across every label (the
    sum of each label's :func:`reconcile_views` ``divergent``), and ``checked``
    is the number of keys actually compared. ``is_parity`` is true only when
    something was compared AND nothing diverged: an empty record and an empty
    cache agree vacuously and MUST NOT read as parity (the #1382 / #8447 class
    :meth:`RecordReconcileResult.verdict` refuses with ``unanswerable`` for the
    same payload). There is no digest-based parity: a digest mismatch on a
    stored-form difference (vector width) is a byte difference, not a
    divergence, and only the comparison counts decide parity.

    ``not_hot`` carries the partial-declaration residency misses excluded from
    the comparison (the same figure :class:`RecordReconcileResult` reports), so
    the by-kind view cannot hide keys the declaration did not cover.
    """

    kinds: tuple[KindDiff, ...]
    total_divergent: int
    checked: int = 0
    not_hot: int = 0

    @property
    def is_parity(self) -> bool:
        """Clean rebuild parity — fail-closed on zero compared keys."""
        return self.checked > 0 and self.total_divergent == 0

    def as_dict(self) -> dict:
        """The machine-readable shape (JSON-safe — tuples become lists)."""
        return {
            "total_divergent": self.total_divergent,
            "checked": self.checked,
            "not_hot": self.not_hot,
            "is_parity": self.is_parity,
            "kinds": [
                {
                    "label": k.label,
                    "truth_count": k.truth_count,
                    "cache_count": k.cache_count,
                    "truth_digest": k.truth_digest,
                    "cache_digest": k.cache_digest,
                    "missing_in_cache": k.missing_in_cache,
                    "extra_in_cache": k.extra_in_cache,
                    "field_mismatches": k.field_mismatches,
                    "diff_keys": list(k.diff_keys),
                }
                for k in self.kinds
            ],
        }

    def render(self) -> str:
        """A per-label operator summary — the diff, one line per kind."""
        if not self.kinds:
            return "by-kind: nothing compared"
        if self.checked == 0:
            state = "UNANSWERABLE (nothing compared)"
        else:
            state = "PARITY" if self.is_parity else "DIVERGENT"
        lines = [
            f"by-kind: {state} "
            f"({self.total_divergent} divergent key(s) across "
            f"{self.checked} checked key(s), {len(self.kinds)} label(s))"
        ]
        if self.not_hot:
            lines.append(
                f"  not_hot={self.not_hot} — residency, not divergence")
        for k in self.kinds:
            state = "match" if k.truth_digest == k.cache_digest else "DIFFER"
            lines.append(
                f"  {k.label}: record={k.truth_count} cache={k.cache_count} "
                f"digest={state} missing_in_cache={k.missing_in_cache} "
                f"extra_in_cache={k.extra_in_cache} "
                f"field_mismatches={k.field_mismatches}"
            )
            if k.diff_keys:
                lines.append(f"    diff_keys={list(k.diff_keys)}")
        return "\n".join(lines)
