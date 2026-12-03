"""Business-logic constraints DECLARED BY PACKS — the modular seam (#14924).

⭐ Why this module exists. Exclusivity is not a property of two sentences; it is a
property of the *business* the sentences describe. A fund may take 60 % of one
budget and another 70 %, and nothing in either sentence says they conflict — the
conflict is that one budget cannot be spent twice. Which things pool, what a pool's
bound is, and which slots take exactly one value are **competency questions of the
domain**, so they belong to the pack that declares the domain's kinds — never to code.
This module is how a pack says so, and it is the ONE reader of that declaration.

⛔ **Nothing here is arithmetic.** The kinds are a closed set whose *meaning* is
fixed in code; a pack supplies the INSTANCE (which kind is the pool, what its bound
is, in what unit, over which scope). That split is the whole point: a pack cannot
introduce a new arithmetic, and code cannot invent a business rule.

⛔ **A kind that is accepted but not implemented is worse than a refused one** — the
pack's author would believe the engine is enforcing a rule it never checks. So
:data:`CONSTRAINT_KINDS` is exactly what
:mod:`tortoise.constraint_incompatibility` computes, and anything else is a LOAD
error naming what is missing.

⚠️ **The two CARDINALITY kinds are the exception, and it is stated here rather than
left to a reader's inference** (#14978 review NEW-5). `exclusive` and `singleOwner`
are answered by :func:`slot_cardinality` — "can this kind hold one value?", decided
once per kind instead of once per pair by a model — and that function has NO caller
outside the unit tests at this head (#14978 review round 42, P2: an earlier wording named
`evals/claim-relations`, and `rg` finds it only under `tests/`). **Neither the capture
path nor the eval consults it yet**, so a pack declaring either is validated and honoured
by nothing. They
are kept in the vocabulary because refusing them would delete a designed feature;
the wiring is tracked on #14924. `sumBound` and `capacity` are computed and gated;
the cardinality half is not.

Declaration (beside `relations:` under `ontology:`, because a constraint is a
statement about the pack's own kinds):

```yaml
ontology:
  constraints:
    - id: allocation-targets            # unique inside the namespace
      type: sumBound                    # sumBound | capacity | exclusive | singleOwner
      "on": portfolio:allocationTarget  # the kind whose instances are the terms
      bound: 100                        # sumBound: the ceiling
      unit: pct                         # sumBound: the unit the terms are in
      comparator: "<="                  # "<=" or "<"; 100 % is a ceiling, < is a limit
      scope: [period]                   # what must MATCH to compare two statements
      description: >-
        Allocation targets across one mandate share one 100 % budget.
    - id: licence-seats
      type: capacity
      "on": dev:licence
      bound: 20                         # the capacity, in `unit`
      unit: seat
      capacityByUnit: {seat: person}    # demand stated in these units counts against it
      description: A seat licence admits one person; demand above it cannot be met.
    - id: one-owner-per-account
      type: singleOwner
      "on": venture:fundingAgreement
      description: An account has one owner; two owners is a disagreement, not an addition.
```

⚠️ **The `on` key is QUOTED on purpose.** YAML 1.1 resolves an unquoted `on:` key to
  the boolean `True`, so a manifest written the natural way loads as `{True: …}` and
  every reader asking for `"on"` sees nothing — the template's own example failed
  `pack validate` with "missing `on`" until this was found (#14978 review round 9).
  Both spellings are read (`_row_on`), so an existing manifest keeps working; the
  quotes are what stop a new author from depending on that fallback.
"""
from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

__all__ = [
    "CONSTRAINT_KINDS",
    "ConstraintSpec",
    "declared_constraints",
    "slot_cardinality",
    "validate_constraint_rows",
]

#: The closed set of constraint kinds. Each name fixes one piece of arithmetic (or
#: one cardinality) in :mod:`tortoise.constraint_incompatibility`; a pack names an
#: INSTANCE and can never add a kind by declaration. Adding a kind is a code change
#: with its own arithmetic and its own refusals — deliberately not a manifest edit,
#: so a pack cannot quietly widen what the engine will compute.
CONSTRAINT_KINDS: tuple[str, ...] = (
    "sumBound",     # terms of `on` bound to one pool must not exceed `bound` in `unit`
    "capacity",     # a capacity in `unit` against demand in a mapped unit
    "exclusive",    # instances of `on` cannot both hold (a declared mutual exclusion)
    "singleOwner",  # exactly one holder; the `exclusive` case with cardinality one
)

#: Kinds that are a CARDINALITY statement rather than arithmetic. They answer "can
#: this thing hold one value or many?" — the modular replacement for asking a model.
_CARDINALITY_KINDS = ("exclusive", "singleOwner")

_COMPARATORS = ("<=", "<")
#: ⛔ CLOSED TO WHAT IS ACTUALLY READ (#14924 review F5, NEW-4). `status` used to be
#: here and in the template's comment, validated and then never consulted by
#: `constraint_incompatibility._declared_verdict` — a pack declaring it passed
#: validation and changed nothing observable, which is the "accepted but not
#: implemented" hazard this module's own docstring says is worse than a refusal.
#: `currency` went the same way for a different reason: the branch that read it was
#: DEAD (its `unit in units_a and unit in units_b` conjuncts made `not (units_a &
#: units_b)` impossible) and `extract_quantities` never produces a money quantity at
#: all, so a currency could not mismatch here. Both are refused at load until
#: something computes them — and `currency` is refused with its REASON attached
#: (`_REFUSED_SCOPES`) rather than as merely unknown, so the pack author learns why
#: instead of guessing at a spelling.
_SCOPES = ("period",)

#: A scope a pack may plausibly reach for that the engine CANNOT honour, with the
#: reason. Refused at load with the reason attached rather than reported as merely
#: unknown.
_REFUSED_SCOPES: dict[str, str] = {
    "currency": ("money quantities are `value_normalizer`'s contract and this module "
                 "extracts none, so no declared rule could ever compare two "
                 "currencies — the scope would be a rule nothing computes"),
}

#: ⛔ THE IMPLICIT SHARE ID HAS ONE OWNER, AND IT IS NOT THIS MODULE (#14978 review
#: round 18, finding 7). This used to define `IMPLICIT_SHARE_CONSTRAINT =
#: "implicit:share_of_one_whole"` and export it — a SECOND spelling of a value
#: :mod:`tortoise.constraint_incompatibility` already owns as `SHARE_OF_ONE_WHOLE`,
#: which is the one every verdict actually carries. Nothing read this copy, so a rename
#: or edit of it was a silent no-op while the emitted `constraint:` value stayed the
#: other literal — the same "two spellings, one concept" defect this change fixed for
#: `sum_le`/`sumBound`. The constant was deleted rather than re-exported, because a
#: re-export still gives a pack reader two names to import from.


@dataclasses.dataclass(frozen=True)
class ConstraintSpec:
    """One declared business-logic constraint.

    ⛔ A field the chosen kind cannot use stays ``None`` rather than taking a
    plausible default, so a reader never mistakes absence for a value. ``scope``
    names what must MATCH before two statements are comparable at all — the set is
    :data:`_SCOPES`, which is ``("period",)``: it is the difference between "these
    conflict" and "these are about different things", and the evaluation found five
    traps that turn on it. ⚠️ ``currency`` is NOT accepted (#14978 review round 3,
    finding 4): this docstring said "(a period, a currency)" while the module refuses
    it, which a pack author copying the example would hit as a load error. It is
    refused because the branch that read it was dead and this module never produces a
    money quantity — ``value_model`` owns money.
    """

    id: str
    kind: str
    on: str
    pack: str = ""
    bound: float | None = None
    unit: str | None = None
    comparator: str = "<="
    scope: tuple[str, ...] = ()
    capacity_by_unit: Mapping[str, str] = dataclasses.field(default_factory=dict)
    description: str = ""

    def as_record(self) -> dict:
        """The JSON-able shape that rides a decision record."""
        row: dict[str, Any] = {"id": self.id, "kind": self.kind, "on": self.on}
        if self.pack:
            row["pack"] = self.pack
        if self.bound is not None:
            row["bound"] = self.bound
        if self.unit:
            row["unit"] = self.unit
        if self.kind == "sumBound":
            row["comparator"] = self.comparator
        if self.scope:
            row["scope"] = list(self.scope)
        if self.capacity_by_unit:
            row["capacityByUnit"] = dict(self.capacity_by_unit)
        if self.description:
            row["description"] = self.description
        return row


def _row_on(row: Mapping) -> str:
    """A constraint row's `on` value, from EITHER key spelling.

    ⛔ PyYAML PARSES AN UNQUOTED `on:` KEY AS THE BOOLEAN `True` (#14978 review round
    9, finding 1). YAML 1.1 resolves `on`/`off`/`yes`/`no` as booleans, so a manifest
    holding

    ```yaml
      - type: sumBound
        on: myapp:allocationTarget
    ```

    loads as `{True: 'myapp:allocationTarget'}` — and every reader asking for `"on"`
    gets `None`. Measured at `cfe05183`: the template's OWN documented example, pasted
    verbatim into a freshly scaffolded pack, failed `pack validate` with
    *"missing `on` (the kind the constraint ranges over)"* — an error naming a key that
    IS in the file. The suite could not see it because every constraint in
    `tests/test_14924_nand_constraint.py` is a Python dict, where `"on"` is a string.

    Both spellings are accepted rather than only the quoted one: the unquoted form is
    what a YAML author writes by default and what the template itself taught, so
    refusing it would keep the trap alive for every existing manifest. The teaching
    artefacts quote the key for the same reason — so a new author never writes the
    form that only works by this fallback.
    """
    value = row.get("on")
    if not str(value or "").strip():
        value = row.get(True)  # YAML 1.1: an unquoted `on:` key is the boolean True.
    return str(value or "").strip()


def validate_constraint_rows(rows: Iterable[Any], namespace: str,
                            declared_kinds: Iterable[str] | None = None) -> list[str]:
    """Errors for a manifest's ``ontology.constraints`` block.

    Fail-closed and specific: a malformed constraint is a LOAD error. A constraint
    that cannot be read is worse than none — the pack's author believes the engine
    enforces something it does not.

    ``declared_kinds`` is this pack's own kind vocabulary (the union of the five
    ``KIND_FIELDS`` axes). It is OPTIONAL because callers that hold no vocabulary cannot
    grade ``on`` — but when it IS supplied, a ``on`` naming a kind in THIS pack's own
    namespace that the pack never declares is a load error rather than a rule that can
    never fire (#14978 review round 42, P2). Registered relations are already resolved
    this way; constraints were not, so ``on: myapp:kindThisPackNeverDeclares`` validated
    clean in every direction.
    """
    errors: list[str] = []
    seen: set[str] = set()
    known_kinds = {str(k) for k in (declared_kinds or ()) if str(k).strip()}
    for i, row in enumerate(rows or ()):
        where = f"{namespace}.constraints[{i}]"
        if not isinstance(row, Mapping):
            errors.append(f"{where}: must be a mapping")
            continue
        cid = str(row.get("id") or "").strip()
        if not cid:
            errors.append(f"{where}: missing `id`")
        elif cid in seen:
            errors.append(f"{where}: duplicate id {cid!r}")
        else:
            seen.add(cid)
        kind = str(row.get("type") or row.get("kind") or "").strip()
        if kind not in CONSTRAINT_KINDS:
            errors.append(
                f"{where}: unknown type {kind!r} — one of {list(CONSTRAINT_KINDS)}. "
                "A pack names an INSTANCE of a kind; it cannot add a kind, because "
                "the arithmetic behind each kind lives in code with its own refusals")
            continue
        if not _row_on(row):
            errors.append(
                f"{where}: missing `on` (the kind the constraint ranges over) — "
                'quote the key as "on" if your YAML front end folds it to a boolean')
        elif declared_kinds is not None:
            # ⛔ `on` IS RESOLVED, NOT MERELY PRESENT (#14978 review round 42, P2). The
            # only arm was a presence test, so a constraint could name a kind its own
            # pack never declares and validate "✓ Clean" — the "accepted but not
            # implemented is worse than a refused one" hazard this function exists to
            # prevent. Scoped to THIS pack's namespace on purpose: a bare name or another
            # pack's namespace may resolve against the installed catalog, which this
            # validator is not given, and guessing there would be a false block.
            target = str(_row_on(row) or "").strip()
            prefix, _, bare = target.partition(":")
            if bare and prefix == namespace and bare not in known_kinds:
                errors.append(
                    f"{where}: `on` names {target!r}, but this pack declares no kind "
                    f"{bare!r} in its own namespace — the constraint can never fire. "
                    f"Declared kinds: {sorted(known_kinds)}")
        # ⛔ `comparator` is validated for EVERY kind that consumes it (#14978 review
        # NEW-6). It used to be checked inside the `sumBound` branch alone while
        # `_declared_verdict`'s capacity branch read it too — so `comparator: banana`
        # (or `>`, or `==`) passed load and silently meant `<`, changing the verdict
        # rule for a pair of EQUAL values from "no verdict" to "verdict". The module
        # promises a malformed declaration is a LOAD error, not a silently disabled
        # (or silently strengthened) rule.
        comp = str(row.get("comparator") or "<=").strip()
        if comp not in _COMPARATORS:
            errors.append(f"{where}: comparator must be one of {list(_COMPARATORS)}")
        if kind == "sumBound":
            if row.get("bound") is None:
                errors.append(f"{where}: `sumBound` needs `bound`")
            else:
                errors.extend(_bound_errors(row.get("bound"), where, "sumBound"))
            if not str(row.get("unit") or "").strip():
                errors.append(f"{where}: `sumBound` needs `unit`")
            else:
                errors.extend(_unit_errors(row.get("unit"), where))
        if kind == "capacity":
            if row.get("bound") is None:
                errors.append(f"{where}: `capacity` needs `bound`")
            else:
                errors.extend(_bound_errors(row.get("bound"), where, "capacity"))
            if not str(row.get("unit") or "").strip():
                errors.append(f"{where}: `capacity` needs `unit`")
            else:
                errors.extend(_unit_errors(row.get("unit"), where))
            mapped = row.get("capacityByUnit")
            if mapped is not None and not isinstance(mapped, Mapping):
                errors.append(f"{where}: `capacityByUnit` must be a mapping of capacity unit → demand unit")
            elif isinstance(mapped, Mapping) and mapped:
                # ⛔ AN INERT MAPPING IS A LOAD ERROR, NOT A SILENTLY DEAD RULE (#14978
                # review round 9, finding F4b). `_declared_verdict` builds its demand
                # units as `{unit} | {value for key, value in mapped.items() if key ==
                # unit}` — it only reads entries KEYED BY THE CAPACITY UNIT. A mapping
                # keyed by anything else therefore contributes nothing and the rule
                # can never fire, while `validate_constraint_rows` reported success.
                # That is exactly the shape the F4 fix's own comment calls out: "a pack
                # author who followed the [wrong] shape got a rule that validated,
                # loaded, and never fired". Measured: `{person: seat}` and
                # `{wibble: wibble}` both validated clean, and the shipped direction is
                # `{seat: person}`.
                capacity_unit = str(row.get("unit") or "").strip()
                if capacity_unit and capacity_unit not in mapped:
                    errors.append(
                        f"{where}: `capacityByUnit` has no entry keyed by the capacity "
                        f"unit {capacity_unit!r} — it is inert as written. The key is "
                        f"the CAPACITY's unit and the value is the demand unit that "
                        f"counts against it (e.g. `capacityByUnit: {{{capacity_unit}: person}}`)")
                else:
                    # ⛔ AND THE MAPPED VALUES ARE UNITS TOO (#14978 review round 42, P1):
                    # a demand unit the extractor cannot produce makes that entry inert in
                    # exactly the way a dead `unit` does, and the arithmetic builds its
                    # demand set from these values — so `{seat: people}` was a rule that
                    # loaded clean and never matched a real quantity.
                    for _key, _value in mapped.items():
                        errors.extend(_unit_errors(_value, f"{where}.capacityByUnit[{_key}]"))
        scope = row.get("scope")
        if scope is not None:
            values = [scope] if isinstance(scope, str) else list(scope)
            for s in values:
                name = str(s)
                if name in _REFUSED_SCOPES:
                    # ⛔ "unknown scope" is kept in the message on purpose: it is the
                    # phrase the closed-set arm greps for (`status` was refused with
                    # it), and a refused-with-a-reason scope must not read as a
                    # DIFFERENT failure class to a caller or a test.
                    errors.append(
                        f"{where}: unknown scope {[name]} — refused: "
                        f"{_REFUSED_SCOPES[name]}. The honoured scopes are {list(_SCOPES)}")
                elif name not in _SCOPES:
                    errors.append(f"{where}: unknown scope {[name]} — one of {list(_SCOPES)}")
    return errors


def _unit_errors(unit: Any, where: str) -> list[str]:
    """A ``unit`` the arithmetic can actually TYPE, or the reason it cannot.

    ⛔ A DEAD UNIT IS THE ``bound: "abc"`` DEFECT ONE FIELD OVER (#14978 review round
    42, P1), and it is the more insidious half: a non-numeric bound RAISES at read time,
    while a unit outside the extractor's vocabulary loads CLEAN and the rule simply never
    fires. Measured on the shipped engine's own closed set: a `sumBound` of 50 `pct`
    fires on `40 % + 30 %`, and the identical rule written `%`, `percent` or `PCT` is
    SILENT; a `capacity` of 40 `person` fires on `20 + 25 people`, and `people` — the
    spelling the template's OWN prose uses ("20 seats against 25 people") — is silent.
    ``nand_candidates``' declared-unit generator then contributes nothing either, because
    it compares the quantity's canonical unit against the declared string, so the pack
    believes a rule is enforced and neither the candidate source nor the arithmetic leg
    ever sees it, with no diagnostic anywhere.

    The set is imported from :mod:`tortoise.constraint_incompatibility` rather than
    re-spelled here, so the validator and the arithmetic cannot drift.
    """
    from .constraint_incompatibility import EXTRACTABLE_UNITS

    name = str(unit or "").strip()
    if name in EXTRACTABLE_UNITS:
        return []
    return [
        f"{where}: `unit` {name!r} is not one the arithmetic can type — one of "
        f"{sorted(EXTRACTABLE_UNITS)}. A unit outside that set loads clean and the rule "
        "can never fire (the canonical spellings are `pct`, `seat`, `person`, `hour`, "
        "`fte`, `day`, `slot`; write `people` as `person`)"]


def _bound_errors(bound: Any, where: str, kind: str) -> list[str]:
    """A ``bound`` the arithmetic can actually use, or the reason it cannot.

    ⛔ `"abc"` passed the first cut's `is None` check and then raised
    ``ValueError: could not convert string to float`` inside `_specs_from_rows`,
    which sits OUTSIDE `declared_constraints()`'s try — so a pack typo took the whole
    connection dispatch down instead of failing the load (#14978 review F5).

    ⛔ AND A NON-FINITE BOUND IS THE SAME DEFECT ONE FIELD OVER (#14978 review round 9,
    finding F4). `float("inf")` succeeds, so `.inf`, `inf` and `.nan` all passed this
    check — but the arithmetic converts with `Fraction(str(bound))`, and
    `Fraction('inf')` raises `ValueError`. The reader is then reached inside
    `_declared_verdict`, outside every `except`, so one pack typo loses the NAND stage
    for the whole capture — and, worse, the cross-arm veto reads an EMPTY held set and
    writes the extraction arm's NANDs unvetted. A bound that no expression can carry
    is refused at load, loudly, exactly like `"abc"`.
    """
    try:
        numeric = float(bound)
    except (TypeError, ValueError):
        return [f"{where}: `{kind}` `bound` must be a number, got {bound!r}"]
    if not math.isfinite(numeric):
        return [
            f"{where}: `{kind}` `bound` must be a FINITE number, got {bound!r} — "
            "the arithmetic compares with exact fractions and cannot hold an infinity"]
    return []


def _specs_from_rows(rows: Sequence[Mapping], namespace: str) -> list[ConstraintSpec]:
    out: list[ConstraintSpec] = []
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        kind = str(row.get("type") or row.get("kind") or "").strip()
        on = _row_on(row)
        if kind not in CONSTRAINT_KINDS or not on:
            # Validation rejects these at load; a registry that predates validation
            # is skipped rather than half-applied.
            continue
        bound = row.get("bound")
        if bound is not None:
            try:
                bound = float(bound)
            except (TypeError, ValueError):
                # ⛔ A BAD ROW IS SKIPPED, NOT RAISED (#14978 review F5). `float("abc")`
                # used to propagate out of `declared_constraints()` and out of
                # `dispatch_connections()`, whose docstring promises it never raises —
                # so one pack typo lost the connection dispatch for EVERY capture.
                # Validation refuses this at load (that is the loud path); this skip is
                # for a registry that reaches the leg without passing it.
                continue
        scope = row.get("scope")
        scope_values = ((str(scope),) if isinstance(scope, str)
                        else tuple(str(s) for s in (scope or ())))
        mapped = row.get("capacityByUnit") or {}
        if not isinstance(mapped, Mapping):
            mapped = {}
        out.append(ConstraintSpec(
            id=str(row.get("id") or f"{namespace}:{kind}:{on}"),
            kind=kind,
            on=on,
            pack=namespace,
            bound=bound,
            unit=(str(row["unit"]).strip() if row.get("unit") else None),
            comparator=str(row.get("comparator") or "<=").strip(),
            scope=scope_values,
            capacity_by_unit={str(k): str(v) for k, v in mapped.items()},
            description=str(row.get("description") or ""),
        ))
    return out


def declared_constraints(registry: Any = None) -> list[ConstraintSpec] | None:
    """Every pack-declared constraint, from the ONE process-wide pack catalog.

    ``None`` means the catalog could not be read. That is NOT "no constraints" — a
    caller must distinguish "this deployment declares none" (``[]``) from "I could
    not find out" (``None``), the same discipline
    :func:`tortoise.connection_dispatch.declared_relation_pairs` keeps.
    """
    try:
        if registry is None:
            # ⛔ `load_all` is a METHOD on `PackRegistry`, not a module function
            # (#14978 self-review, found while pinning F11). The original
            # `from .pack_registry import load_all` raised ImportError on EVERY
            # call, and the `except Exception` below turned that into `None` — the
            # documented "catalog could not be read" value. So no pack-declared
            # constraint was EVER loaded in production, `dispatch_connections`
            # appended its "could not be read" warning, and nothing reddened:
            # a silent, total failure of the pack seam this module exists for.
            # The idiom below is the one `curation.py` and `pack_state.py` use.
            from .pack_registry import PackRegistry, default_packs_dir

            registry = PackRegistry(default_packs_dir())
            registry.load_all()
        packs = list(getattr(registry, "packs", {}).values())
    except Exception:
        return None
    specs: list[ConstraintSpec] = []
    for pack in packs:
        rows = getattr(pack, "constraints", None) or ()
        specs.extend(_specs_from_rows(rows, getattr(pack, "namespace", "")))
    specs.sort(key=lambda s: (s.pack, s.id))
    return specs


def slot_cardinality(kind: str | None,
                     constraints: Sequence[ConstraintSpec] | None) -> str | None:
    """``"one"`` for a kind a pack DECLARED single-owner — else ``None``.

    This is the modular replacement for asking a model "can this thing hold one value
    or many?". A pack that declares ``type: singleOwner`` (or ``exclusive``) on a kind
    has answered that question for every pair about that kind, once, where the answer
    belongs. ``None`` means no pack answered — the caller falls back to asking, never
    to assuming.

    ⛔ ``None`` IS NOT "many", AND THERE IS NO ``"many"`` (#14978 review round 21,
    finding 5). This docstring used to promise ``"one"``/``"many"``, but the declared
    vocabulary has no token that says *many*: ``_CARDINALITY_KINDS`` is
    ``("exclusive", "singleOwner")`` and both narrow cardinality to one, so the
    implementation could only ever return ``"one"``. The contract is narrowed here
    rather than the function widened — inventing a ``"many"`` answer would assert
    something no pack said, which is the inference this seam exists to remove. A caller
    that needs to tell "declared many" from "nobody declared anything" cannot, today,
    and must treat both as "not answered".

    ⚠️ ``cardinality`` on a **relation** is a different declaration (it describes an
    edge's arity, and the evaluation found it is declared on 18 predicates and read by
    nothing). This function reads the CONSTRAINT side, which is the one that decides
    whether two values of a slot can coexist.
    """
    if not kind or not constraints:
        return None
    return "one" if any(c.kind in _CARDINALITY_KINDS and c.on == kind
                        for c in constraints) else None
