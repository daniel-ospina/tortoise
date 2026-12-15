"""Quantity as a flat, unit-explicit structural value (#15910 / pack_values.py).

Sibling of :mod:`tortoise.money` (#2782) and :mod:`tortoise.percent` (#11915),
and deliberately a SIBLING rather than a mode of either: ``money``'s invariant is
the pinned ISO 4217 minor-unit table, ``percent``'s is a bound
(``0 ≤ basisPoints ≤ 10000``), and a quantity's is an ARBITRARY but EXPLICIT
unit token at a bounded base-10 scale. Three different rules about what a number
may be, so three shapes — each stating its own rule where that unit lives.

Shape (``tortoise/pack_values.py`` declares the fields; ``docs/ONTOLOGY.md`` §4.1
keeps a value as flat sibling properties on the entity that carries it):

    quantityMinor     int   the mantissa, at the given scale (never a float)
    quantityExponent  int   0 … 9 — how many base-10 digits the mantissa is
                            scaled by (``42`` at 2 is 0.42)
    unit              str   the unit token: ``orgs``, ``seats``, ``api_calls``,
                            ``GB`` … a bare ASCII token, never prose
    verbatim          str   the exact source text — ONLY when derived from prose

⛔ **No temporal field.** A value carries no temporal slot of its own: the
instant is the CARRIER's valid-time start — ``when``/``validFrom`` on a Point,
``startedAt`` on an Event (#11827, §4.7).

⛔ **`verbatim` is derived-only (owner decision D4b).** A machine-supplied value
carries its ORIGIN instead (the ingest reference on the carrier), so there is no
fabricated-evidence path: this module validates a ``verbatim`` a caller
SUPPLIES, and never synthesises one.

Why an exponent instead of a float: FalkorDB stores no decimal type, and a
float mantissa cannot round-trip ``0.1 + 0.2``. ``quantityMinor`` with
``quantityExponent`` is the same representation ``money`` uses, minus the
currency table — a quantity's unit has no pinned per-unit exponent, so the
CALLER states the scale and this module bounds it.

Where the rule lives (the #11836 pattern, one home):

  * **refusal** is :func:`refuse_malformed_quantity`, called from the SDK's one
    props intake (``_sanitize_props``: every create/update props door — on a
    CREATE the caller's bag IS the state, on an UPDATE it is the state the write
    LEAVES, :func:`quantity_view_after_update`) and from the pipeline seam that
    bypasses that intake (``api.EventAPI._emit``, through
    :func:`refuse_malformed_quantity_in_payload` — that seam journals a RECORD, so
    the gate walks the payload rather than reading one flat bag);
  * **reading** is :func:`read_quantity_value`, and the refusal DELEGATES to it
    rather than restating the rule, so the write boundary and the read boundary
    cannot drift into disagreeing about what a quantity value is.

⚠️ STATED BOUND, not a claim of closure: like its siblings, this module grades
the value it is HANDED. A ``unit`` alone is ordinary quoting metadata (a legacy
``value`` + ``unit`` reading, e.g. a ``#11822`` fixture) and is deliberately NOT
read as a malformed quantity — :func:`read_quantity_value` states that.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from tortoise.money import PAYLOAD_MAX_DEPTH, VERBATIM
from tortoise.numeric_domain import numeric_alteration_reason

__all__ = [
    "QUANTITY_EXPONENT",
    "QUANTITY_MAX_EXPONENT",
    "QUANTITY_MINOR",
    "QUANTITY_MIN_EXPONENT",
    "QUANTITY_UNIT",
    "QUANTITY_VALUE_FIELDS",
    "UNIT",
    "QuantityValueError",
    "quantity_props",
    "quantity_view_after_update",
    "read_quantity_value",
    "refuse_malformed_quantity",
    "refuse_malformed_quantity_in_payload",
]

QUANTITY_MINOR = "quantityMinor"
QUANTITY_EXPONENT = "quantityExponent"
QUANTITY_UNIT = "unit"
#: Canonical alias, so a caller reading the shape's unit spelling does not have
#: to know which sibling's vocabulary it borrowed (#15899 PostHog uses it too).
UNIT = QUANTITY_UNIT

QUANTITY_MIN_EXPONENT = 0
#: Nine base-10 digits of scale is far beyond any operational count, and the
#: bound is what keeps ``10 ** exponent`` a cheap, exact integer division.
QUANTITY_MAX_EXPONENT = 9

#: The four declared sibling fields of one quantity value, in canonical order.
QUANTITY_VALUE_FIELDS: tuple[str, ...] = (
    QUANTITY_MINOR, QUANTITY_EXPONENT, QUANTITY_UNIT, VERBATIM,
)

#: The three fields that TOGETHER are the value. ``verbatim`` is a sibling that
#: carries no quantity, so it never engages the write gate on its own.
_QUANTITY_GROUP: tuple[str, ...] = (
    QUANTITY_MINOR, QUANTITY_EXPONENT, QUANTITY_UNIT,
)

#: A bare ASCII unit token: a letter, then up to 31 of letters/digits and the
#: separators a real unit uses (``api_calls``, ``GB/month``, ``req/s``).
#: ``fullmatch`` matters: with ``match`` the ``$`` also matches before a
#: trailing newline, so ``"orgs\n"`` would validate and split one unit into two.
_UNIT_RE = re.compile(r"[A-Za-z][A-Za-z0-9_./-]{0,31}")


class QuantityValueError(ValueError):
    """A present quantity field is malformed — never guess, refuse."""


def _validate_quantity_minor(value: Any) -> int:
    # ``bool`` is an ``int`` subclass; ``True`` is not a count.
    if isinstance(value, bool) or not isinstance(value, int):
        raise QuantityValueError(
            f"{QUANTITY_MINOR} must be an int at the given scale, "
            f"got {type(value).__name__}: {value!r}")
    # The store would silently CLAMP an int outside its INT64 domain (#4647),
    # and the predicate has ONE home (``numeric_domain``) — reuse, not a second
    # bound.
    reason = numeric_alteration_reason(QUANTITY_MINOR, value)
    if reason:
        raise QuantityValueError(reason)
    return value


def _validate_quantity_exponent(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not (QUANTITY_MIN_EXPONENT <= value <= QUANTITY_MAX_EXPONENT)
    ):
        raise QuantityValueError(
            f"{QUANTITY_EXPONENT} must be an int in "
            f"[{QUANTITY_MIN_EXPONENT}, {QUANTITY_MAX_EXPONENT}], got {value!r}")
    return value


def _validate_unit(value: Any) -> str:
    if not isinstance(value, str) or not _UNIT_RE.fullmatch(value):
        raise QuantityValueError(
            f"{QUANTITY_UNIT} must match [A-Za-z][A-Za-z0-9_./-]{{0,31}}, "
            f"got {value!r}")
    return value


def _validate_verbatim(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise QuantityValueError(
            f"{VERBATIM} must be the exact non-empty source text, got {value!r}")
    return value


def quantity_props(
    quantity_minor: int,
    *,
    unit: str,
    quantity_exponent: int = 0,
    verbatim: str | None = None,
) -> dict[str, Any]:
    """Build the flat quantity value fields for one measurement.

    Optional fields are OMITTED when absent rather than written as ``None`` —
    the projection's ``SET n += $props`` drops ``None`` anyway, and an explicit
    absence is what the shape asks for.

    There is no date parameter (#11827): the value's instant is the carrier's
    valid-time start, so a caller that knows when the quantity held sets
    ``startedAt``/``validFrom`` on the CARRIER — never a field here.
    """
    props: dict[str, Any] = {
        QUANTITY_MINOR: _validate_quantity_minor(quantity_minor),
        QUANTITY_EXPONENT: _validate_quantity_exponent(quantity_exponent),
        QUANTITY_UNIT: _validate_unit(unit),
    }
    if verbatim is not None:
        props[VERBATIM] = _validate_verbatim(verbatim)
    return props


def read_quantity_value(record: Mapping[str, Any]) -> tuple[int, int, str] | None:
    """Read ``(quantityMinor, quantityExponent, unit)`` or ``None`` if absent.

    Returns ``None`` when the record carries no quantity mantissa/scale — a
    non-quantity node in a mixed set.

    ⚠️ ENGAGEMENT IS THE MANTISSA OR THE SCALE, never the unit alone: a bare
    ``unit`` is ordinary metadata on a legacy ``value`` + ``unit`` reading (the
    shape ``#11822`` fixtures and older events hold), and treating that as a
    malformed quantity would refuse every one of them. A present-but-partial
    MANTISSA/SCALE — or a mantissa with no unit — IS malformed and is refused.
    """
    minor = record.get(QUANTITY_MINOR)
    exponent = record.get(QUANTITY_EXPONENT)
    unit = record.get(QUANTITY_UNIT)
    if minor is None and exponent is None:
        return None
    missing = [
        key for key, value in (
            (QUANTITY_MINOR, minor),
            (QUANTITY_EXPONENT, exponent),
            (QUANTITY_UNIT, unit),
        )
        if value is None
    ]
    if missing:
        raise QuantityValueError(
            f"incomplete quantity value — missing {', '.join(missing)}; a "
            "mantissa, a scale and a unit are one value")
    return (
        _validate_quantity_minor(minor),
        _validate_quantity_exponent(exponent),
        _validate_unit(unit),
    )


def quantity_view_after_update(
    stored: Mapping[str, Any], patch: Mapping[str, Any]
) -> dict[str, Any]:
    """The quantity view an UPDATE leaves on the node.

    The GROUP (``quantityMinor``/``quantityExponent``/``unit``) comes from
    ``stored`` and is then edited by ``patch``; the OPTIONAL member
    (``verbatim``) comes from ``patch`` ONLY — the same asymmetry
    :func:`tortoise.money.money_view_after_update` states, and for the same
    reason (a stored legacy ``verbatim`` must not make an unrelated update
    unwritable).

    A patch value of ``None`` DELETES the stored property, because the writers
    persist props with ``SET n += $props``. So a one-sided update must be graded
    on what will actually BE on the node: graded on the bag alone,
    ``update_entity(id, unit=None)`` looks like "no quantity here" and is
    admitted while it REMOVES the unit from a well-formed value — the exact
    poisoning this gate exists to prevent.

    Only the declared quantity members are carried, so a caller's unrelated
    props never appear in the view (and can never be read as a quantity).
    """
    view: dict[str, Any] = {}
    for key in _QUANTITY_GROUP:
        if key in patch:
            if patch[key] is not None:
                view[key] = patch[key]
        elif stored.get(key) is not None:
            view[key] = stored[key]
    if patch.get(VERBATIM) is not None:
        view[VERBATIM] = patch[VERBATIM]
    return view


def refuse_malformed_quantity(props: Mapping[str, Any], *,
                             door: str = "") -> None:
    """Refuse, at the WRITE boundary, a quantity the READER would refuse.

    ``props`` is the quantity view to grade: for a CREATE that is the caller's
    bag, and for an UPDATE it is what the node will hold afterwards — build it
    with :func:`quantity_view_after_update`, never from the bag alone.

    Returns ``None`` when the view carries no quantity mantissa/scale — it
    inherits :func:`read_quantity_value`'s engagement rule, so a non-quantity
    prop bag, and a bare ``unit`` that belongs to a legacy reading, are both
    untouched. When a quantity IS present it applies exactly the reader's
    checks, plus (at this boundary only) the optional member's own validator.

    ONE HOME for the rule: this delegates to :func:`read_quantity_value` rather
    than re-deriving the checks. Failure is a hard refusal naming the field,
    never a strip-and-continue and never a coercion.
    """
    try:
        if read_quantity_value(props) is not None:
            supplied = props.get(VERBATIM)
            if supplied is not None:
                _validate_verbatim(supplied)
    except QuantityValueError as exc:
        where = f" ({door})" if door else ""
        raise QuantityValueError(
            f"quantity value refused at the write boundary{where}: {exc}. "
            "A value the reader refuses must not become durable state "
            "(#15910, the #11836 pattern)."
        ) from exc


def refuse_malformed_quantity_in_payload(payload: Any, *, door: str = "") -> None:
    """Refuse a malformed quantity ANYWHERE in a journal RECORD (#15910).

    The journal-first seam (``api.EventAPI._emit``) does not hand its props in
    one flat bag the way the SDK doors do: ``PointAdded`` nests the whole record
    under ``point=`` while ``EventRecorded`` also carries ``uses[]`` items. A
    gate that read only the top level is measurably INERT on the Point door —
    that is #11836 review Finding 1 for money, and the shape is identical here,
    so the walk is the same.

    ⚠️ ENGAGEMENT: each mapping the walk reaches is judged by
    :func:`refuse_malformed_quantity`, so a nested mapping is graded only if it
    carries a quantity mantissa/scale at all; every record this seam journals is
    a full snapshot, so the bag IS the state.

    ⚠️ SHAPE IS THE ONE OTHER TRIGGER, and it is not a quantity rule: a payload
    nested deeper than :data:`tortoise.money.PAYLOAD_MAX_DEPTH` is refused
    whether or not it carries a quantity at all, so a pathological payload is
    visible rather than silently unreadable.
    """
    # Local import: ``percent`` imports THIS module's members for the
    # shared-evidence rule, so a module-level import here would be a cycle.
    from tortoise.percent import refuse_shared_evidence

    seen: set[int] = set()
    stack: list[tuple[object, int]] = [(payload, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > PAYLOAD_MAX_DEPTH:
            where = f" ({door})" if door else ""
            raise QuantityValueError(
                f"the payload nests deeper than {PAYLOAD_MAX_DEPTH} levels, so "
                f"this gate cannot see what it holds — refused at the write "
                f"boundary{where}: flatten the payload or write the value "
                "through the props door (#15910)")
        if isinstance(node, (Mapping, list, tuple)):
            if id(node) in seen:  # a self-referential payload cannot loop us
                continue
            seen.add(id(node))
        if isinstance(node, Mapping):
            if QUANTITY_MINOR in node or QUANTITY_EXPONENT in node:
                refuse_malformed_quantity(node, door=door)
                # ``verbatim`` is ONE property on the carrier, so one record
                # that names a quantity beside a money/percent value with a
                # single evidence string must be refused here too.
                refuse_shared_evidence(node, door=door)
            stack.extend(
                (value, depth + 1) for value in node.values()
                if isinstance(value, (Mapping, list, tuple)))
        elif isinstance(node, (list, tuple)):
            stack.extend(
                (item, depth + 1) for item in node
                if isinstance(item, (Mapping, list, tuple)))
