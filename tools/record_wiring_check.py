#!/usr/bin/env python3
"""Is the Postgres record WIRED? (#9188 / #9078, epic #7879)

WHY THIS EXISTS. `tortoise/record_projection.py` was complete, proven and
callable — and **nothing in production called its write half**. Measured on
#9078: its only importer was `supabase/tests/pglite/validate.mjs`, a test
harness. That is not a defect in any one function, so no unit test could see
it: the claim "the record is written in production" was true of the tests and
false of the product, and only a check that asks the *shape of the code base*
can say so. This is that check.

WHAT IT ASSERTS (exit 0 only when all three hold)

1. **A production caller exists.** Some module inside the shipped package
   (`tortoise/`) imports the record's write half and CALLS it. "Production" is
   not a path allowlist a probe can join: it is *the package that is
   installed*, so `tests/**`, `docs/evidence/**` and `supabase/tests/**` can
   never satisfy it — the issue's own words: *"a probe is the defect, not the
   fix."*
2. **Every one of the four ontology layers has a writer.** The layer tables are
   derived from `record_projection.RECORD_MUTATIONS` — the ONE declaration of
   journal→record — never from a hand-written list here. A second list is the
   second declaration that goes stale.
3. **The live caller writes a position it did not INVENT.** Two honest sources,
   and only two:

   a. **the journal's own ordinal** (`#9190`) — `EventLog.append` reports the
      record's position, the live door carries it (`seq=`), and the flag is
      `position=seq is not None`; or
   b. **the record's own allocator** (`#12894`) — when the door is called with
      `allocate=True`, the plan increments `public.record_cursor` and inserts
      the row carrying the number it issued, so a position row is written from a
      number that EXISTS (`position=True if allocate else seq is not None`).
      ⛔ (b) is accepted ONLY when the same call also binds `allocate=`; a
      `position=True` that merely mentions an `allocate` nobody passes is an
      invented number, i.e. exactly the defect this gate exists to catch.

   EVERY production call to that door must still PASS an ordinal (a body that
   uses a `seq` nobody supplies certifies nothing — `seq` defaults to `None`,
   which is the silent `position=False` this gate exists to catch), while every
   OTHER production call to a `position`-taking entry point must still pass the
   literal `position=False` — a number IT invents collides with a later replay's
   numbering on `(org_id, graph_id, seq)` in silence.

EXIT CODES — a signal that cannot be read is not a pass.

    0  wired: a production caller + a writer for every layer + the journal's own
       position on the live path and no invented one anywhere else
    1  NOT wired: no production caller, a layer with no writer, an invented
       position, or a live door that drops the ordinal
    2  CANNOT ANSWER: a module could not be parsed, or the fold could not be read

The tool is read-only and DB-free: it must run in every lane, including where
no Postgres exists.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    # #4053: this is an ENVIRONMENT failure, not a wiring verdict. `SystemExit(<str>)`
    # exits 1, which is NOT WIRED — so a check that never ran would be read by this
    # tool's own consumer as "the record is not wired", the exact mis-attribution the
    # sibling tool (`collision_preflight.py`) documents. Emit the message on stderr and
    # exit 2, CANNOT ANSWER. The constant is defined below; this guard necessarily runs
    # before it (and before the imports, #5128), so the value is spelled out with the
    # name in this comment rather than referenced.
    print(
        f"record-wiring-check: requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/record_wiring_check.py`",
        file=sys.stderr,
    )
    raise SystemExit(2)  # EXIT: CANNOT ANSWER — not 1 (NOT WIRED)

import argparse
import ast
import contextlib
import json
import sys
from contextvars import ContextVar
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE = REPO_ROOT / "tortoise"

#: The four ontology layers and the record tables each is made of. Layer 4
#: (procedural) owns NO table by construction — `20261012000004_record_
#: procedural.sql` is views over layers 1-3 ("The procedural layer is a
#: VIEW/READ — never a fourth table") — so the writer its `object_current_status`
#: view needs is the `object` row. Stated here because a maintainer looking for
#: a procedural TABLE must not find one.
LAYERS: dict[str, tuple[str, ...]] = {
    "event stream": ("event", "source", "session", "journal_event"),
    "semantic": ("object", "subject"),
    "epistemic": ("point", "relation"),
    "procedural": ("object",),
}

#: Tables a layer OWNS whose writer is a NAMED deferral rather than an
#: oversight. A table here is still REPORTED (it is never silently dropped from
#: `LAYERS`), but its absence does not fail the gate — the deferral is the
#: decision, and hiding it in a shorter table list is how a green gate came to
#: mean "layer 1 is written" while `public.record_event_stream` stayed empty
#: (#9231 review P2).
DECLARED_GAPS: dict[str, str] = {
    "journal_event": (
        "layer 1's relational truth set. Migration 20261012000001 defines "
        "layer 1 AS `public.journal_event` and 20261012000004 exposes it as "
        "`public.record_event_stream`. It is WRITTEN — by the fold's POSITION "
        "leg, from the ordinal `EventLog.append` reports (#9190), which the "
        "live door now carries through `write_live_record(seq=…)`. It has no "
        "`RECORD_MUTATIONS` entry because it is not a record TYPE mutation: it "
        "is the per-record index the layer rows are keyed from, so the writer "
        "derivation above cannot see it and this declaration is where it is "
        "named instead of being dropped from `LAYERS`."
    ),
}

#: The modules that ARE the record, never callers of it.
_RECORD_STEMS = frozenset({"record_projection", "record_writer"})

#: The names that mean "this file calls the record's write half" — and the
#: record module they must be reached THROUGH. A bare `replay`/`RecordWriter`
#: is not evidence: a module can hold a local helper of either name, or
#: construct a writer it never writes with. Only a binding that resolves to the
#: record module counts (via the module itself, an import alias, or a
#: `from … import`), so the check cannot go green on a name collision.
#: `replay` is here because `record_projection.replay` IS the write half — a
#: fourth door spelled that way writes record rows exactly as `write_records`
#: does (#9231 review P2).
_CALL_NAMES = frozenset({"write_live_record", "write_records", "write", "replay"})

#: The names that take a `position` parameter, so a call that omits
#: `position=False` writes an invented `journal_event.seq`. `replay`/
#: `replay_plan` are what the parameter actually lives on
#: (`record_projection.py`), `write_records`/`write` are the raw seam spellings,
#: and `write_live_record` is NOT here: it takes no `position` parameter — it
#: takes the ORDINAL (`seq`) and derives the flag internally
#: (`position=seq is not None`), which is the point of a single door.
_POSITION_NAMES = frozenset({"write_records", "write", "replay", "replay_plan"})

#: The ONE frame `write_live_record` may put between itself and the seam: the
#: bounded-retry wrapper (#14860). The door calls it instead of `write_records`
#: directly (a retry has to re-issue the WHOLE call, flags included), so the
#: position/allocate rules below must hold at THAT call too — otherwise the
#: flags would be verified at the door and silently dropped one frame in, which
#: is the same false PASS #12894 review cycle 3 measured, one frame out.
#: :func:`retry_wrapper_forwards_the_seam_flags` is the other half: it holds the
#: wrapper itself to forwarding those three flags unchanged.
_RETRY_WRAPPER = "_write_records_with_retry"

#: The one LIVE door: the helper every journal-append site calls. Its existence
#: is what the position check anchors on.
_LIVE_DOOR = "write_live_record"


def _iter_package_modules() -> list[Path]:
    return sorted(p for p in PACKAGE.rglob("*.py") if p.is_file())


class _PackageScan(NamedTuple):
    callers: list[dict[str, object]]
    parse_problems: list[str]
    position_problems: list[str]
    ordinal_problems: list[str]
    journal_skip_problems: list[str]


#: One scan slot per `check()` invocation; empty outside a check so a direct
#: rule call never reads a tree measured by an earlier call (#17750).
_SCAN_SCOPE: ContextVar[list[_PackageScan] | None] = ContextVar(
    "record_wiring_scan_scope", default=None)


def _scan_package() -> _PackageScan:
    """Read and parse each non-record package module once, running every
    per-module rule on that tree (#17750).

    `check()` asks four module-wide questions (production callers, position
    deferral, ordinal provenance, journal-skip forwarding). Each rule used to
    walk and parse the whole package itself, so one `check()` parsed every
    module four times and four checks consumed about a quarter of the required
    `test-record-postgres` budget. Findings stay per-rule and independent; only
    the read/parse is shared.
    """
    callers: list[dict[str, object]] = []
    parse_problems: list[str] = []
    position_problems: list[str] = []
    ordinal_problems: list[str] = []
    journal_skip_problems: list[str] = []
    for path in _iter_package_modules():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if path.stem in _RECORD_STEMS:
            continue
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            parse_problems.append(f"{rel}: could not be parsed ({exc})")
            continue
        # Neither resolution arm can reach the record module without one of
        # these names in the source; skip the AST walks for unrelated modules.
        if ("record_writer" not in source
                and "record_projection" not in source):
            continue
        names, modules, functions = _import_scan(tree)
        bindings = (modules, functions)
        scoped_calls = _calls_by_scope(tree)
        calls = [call for _scope, call in scoped_calls]
        if _imports_the_record(names) or modules or functions:
            called = sorted(_record_calls(tree, bindings=bindings, calls=calls))
            if called:
                callers.append({"module": rel, "calls": called})
        position_problems.extend(position_problems_for_module(
            tree, rel, bindings=bindings, calls=calls))
        ordinal_problems.extend(ordinal_argument_problems(
            tree, rel, bindings=bindings, scoped_calls=scoped_calls))
        journal_skip_problems.extend(journal_skip_forwarding_problems(
            tree, rel, bindings=bindings, scoped_calls=scoped_calls))
    return _PackageScan(callers, parse_problems, position_problems,
                        ordinal_problems, journal_skip_problems)


def _package_scan_results() -> _PackageScan:
    scope = _SCAN_SCOPE.get()
    if scope:
        return scope[0]
    results = _scan_package()
    if scope is not None:
        scope.append(results)
    return results


@contextlib.contextmanager
def _scan_scope():
    token = _SCAN_SCOPE.set([])
    try:
        yield
    finally:
        _SCAN_SCOPE.reset(token)


def _import_scan(tree: ast.AST) -> tuple[
        set[str], dict[str, str], dict[str, tuple[str, str]]]:
    """One AST walk for imported names AND record-module bindings."""
    names: set[str] = set()
    modules: dict[str, str] = {}
    functions: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
                stem = alias.name.split(".")[-1]
                if stem not in _RECORD_STEMS:
                    continue
                local = alias.asname or (
                    alias.name.split(".")[0] if "." in alias.name
                    else alias.name)
                modules[local] = stem
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module)
            for alias in node.names:
                names.add(alias.name)
                stem = alias.name.split(".")[-1]
                if stem in _RECORD_STEMS:
                    modules[alias.asname or alias.name] = stem
                    continue
                owner = (node.module or "").split(".")[-1]
                if owner in _RECORD_STEMS:
                    functions[alias.asname or alias.name] = (owner, alias.name)
    return names, modules, functions


def _imported_names(tree: ast.AST) -> set[str]:
    return _import_scan(tree)[0]


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _imports_the_record(names: set[str]) -> bool:
    """Does an import set reach `record_projection`/`record_writer`?"""
    for name in names:
        head = name.split(".")[-1]
        if head in _RECORD_STEMS:
            return True
    return False


def _record_bindings(
        tree: ast.AST) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """`({local module name: record stem}, {local function: (stem, name)})`.

    A door is not always spelled `record_writer.write_records(...)`. The
    ordinary Python spellings — `from .record_writer import write_records` then
    a bare call, `import tortoise.record_writer as rw` then `rw.write_records`,
    `from . import record_writer as rw` — are the SAME production call, and an
    earlier version of this check saw none of them because it matched only
    `Name.attr` where the name was literally `record_writer` (#9231 review P2).
    Resolving each module's own import table closes that without a second list
    of module names.
    """
    modules, functions = _import_scan(tree)[1:]
    return modules, functions


def _dotted(node: ast.AST) -> str | None:
    """`a.b.c` for a pure attribute chain rooted at a Name, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _resolve_record_call(
        call: ast.Call,
        modules: dict[str, str],
        functions: dict[str, tuple[str, str]],
) -> tuple[str | None, str | None]:
    """`(record stem, called name)` when `call` reaches the record module.

    The base expression decides: a module binding (`record_writer`, an import
    alias, `tortoise.record_writer`), a function imported straight out of the
    module, or a constructed `RecordWriter()` whose `.write(…)` is the seam.
    """
    func = call.func
    if isinstance(func, ast.Name):
        return functions.get(func.id, (None, None))
    if not isinstance(func, ast.Attribute):
        return None, None
    name = func.attr
    base = func.value
    if isinstance(base, ast.Name) and base.id in modules:
        return modules[base.id], name
    if isinstance(base, ast.Name) and base.id in _RECORD_STEMS:
        return base.id, name
    dotted = _dotted(base)
    if dotted:
        head = dotted.split(".")[-1]
        if head in _RECORD_STEMS:
            return head, name
        if dotted in modules:
            return modules[dotted], name
    if isinstance(base, ast.Call):
        owner, _ctor = _resolve_record_call(base, modules, functions)
        if owner is not None:
            return owner, name          # `record_writer.RecordWriter().write(…)`
    return None, None


def _record_calls(
        tree: ast.AST, *,
        bindings: tuple[dict[str, str], dict[str, tuple[str, str]]] | None = None,
        calls: list[ast.Call] | None = None) -> set[str]:
    """Calls reached THROUGH the record module (never a bare name collision)."""
    modules, functions = bindings or _record_bindings(tree)
    found: set[str] = set()
    for node in (calls if calls is not None else ast.walk(tree)):
        if isinstance(node, ast.Call):
            owner, name = _resolve_record_call(node, modules, functions)
            if owner is not None and name in _CALL_NAMES:
                found.add(name)
    return found


def find_production_callers() -> tuple[list[dict[str, object]], list[str]]:
    """Modules in the package that import AND call the record's write half."""
    results = _package_scan_results()
    return list(results.callers), list(results.parse_problems)


def layer_writers() -> tuple[dict[str, list[str]], list[str]]:
    """`{table: [record types]}` derived from the fold's own registry."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from tortoise import record_projection
    except Exception as exc:                          # unimportable fold
        return {}, [f"could not import tortoise.record_projection ({exc})"]
    registry = getattr(record_projection, "RECORD_MUTATIONS", None)
    if not registry:
        return {}, ["record_projection.RECORD_MUTATIONS is empty or missing"]
    writers: dict[str, list[str]] = {}
    problems: list[str] = []
    for record_type, spec in registry.items():
        mutations = spec if isinstance(spec, (list, tuple)) else (spec,)
        for mutation in mutations:
            tables, problem = _tables_of(mutation)
            if problem:
                problems.append(f"{record_type}: {problem}")
            for table in tables:
                writers.setdefault(table, []).append(record_type)
    return writers, problems


#: Effects whose table is IMPLICIT in the statement emitter (they carry no
#: `node`/`table` attribute), named here so the check sees every layer. A new
#: effect class that is missing from this map makes the check CANNOT-ANSWER
#: (exit 2) rather than quietly under-reporting a layer — the fail-closed
#: direction, and the reason this is a map and not a default.
_IMPLICIT_TABLES: dict[str, tuple[str, ...]] = {
    "RelationUpsert": ("relation",),
    "RelationDelete": ("relation",),
    # The refusal STAYS in the event stream: it writes no layer row by design
    # (NoRecordEffect, #9187/#9200 row 4).
    "NoRecordEffect": (),
}


def _tables_of(mutation: object) -> tuple[set[str], str | None]:
    """`({table}, None)` for a mutation, or `(set(), reason)` if unclassifiable.

    Structural first (any nested attribute carrying a `table`), then the
    declared implicit map. Anything else is a hole in this check, reported
    rather than assumed empty.
    """
    found: set[str] = set()
    effect = getattr(mutation, "effect", mutation)
    table = getattr(effect, "table", None)
    if isinstance(table, str) and table:
        found.add(table)
    for value in getattr(effect, "__dict__", {}).values():
        nested = getattr(value, "table", None)
        if isinstance(nested, str) and nested:
            found.add(nested)
    name = type(effect).__name__
    # `OpDispatch` (EntityMutated / PointsMerged) resolves its table from the
    # record's `op` via `table_for_label` — read the declaration rather than
    # guessing a layer.
    table_for_label = getattr(effect, "table_for_label", None)
    if isinstance(table_for_label, dict):
        found.update(t for t in table_for_label.values() if isinstance(t, str) and t)
    if name in _IMPLICIT_TABLES:
        found.update(_IMPLICIT_TABLES[name])
        return found, None
    if found:
        return found, None
    return set(), f"effect class {name!r} writes no table this check can see"


#: Where the LIVE door lives, stated once so the rule and its injectable seam
#: cannot disagree about the module they are talking about.
_LIVE_DOOR_REL = "tortoise/record_writer.py"


def retry_wrapper_forwards_the_seam_flags(
        source: str | None = None) -> list[str]:
    """The bounded-retry wrapper must forward the door's three seam flags (#14860).

    WHY THIS IS A SEPARATE RULE. `write_live_record` no longer calls
    `write_records(...)` directly: it calls `_write_records_with_retry(...)`,
    because a bounded retry has to re-issue the WHOLE call. That moves the seam
    call one frame away from the door, and every rule in
    :func:`live_door_writes_the_journals_position` is about the ARGUMENTS AT that
    call. Checking only the door's own bindings would bless a wrapper that bound
    `allocate=` and then discarded it — the flags verified at the door and gone
    one frame in, which is the false PASS #12894 review cycle 3 measured, moved
    one level down: on a cut-over graph the door would allocate nothing, prove
    no position, and write no row.

    So the wrapper's own seam call must pass each flag as the parameter of the
    same name — `position=position`, `first_seq=first_seq`, `allocate=allocate`.
    Not "an expression mentioning it": a wrapper that rewrites any of the three
    is deciding a value the door bound, which is the defect in slow motion.

    ``source`` is the INJECTION SEAM, same reason as its siblings: a rule that
    can only run against the compliant real tree cannot prove it FIRES.
    """
    if source is None:
        try:
            source = (REPO_ROOT / _LIVE_DOOR_REL).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return [f"{_LIVE_DOOR_REL} could not be read ({exc})"]
    try:
        tree = ast.parse(source, filename=_LIVE_DOOR_REL)
    except SyntaxError as exc:
        return [f"{_LIVE_DOOR_REL} could not be parsed ({exc})"]
    wrapper = next(
        (node for node in ast.walk(tree)
         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
         and node.name == _RETRY_WRAPPER),
        None,
    )
    if wrapper is None:
        return [
            f"{_LIVE_DOOR_REL} defines no {_RETRY_WRAPPER}() — the live door "
            f"calls it, so the seam moved and this check no longer holds the "
            f"flags it forwards"
        ]
    problems: list[str] = []
    calls = [
        node for node in ast.walk(wrapper)
        if isinstance(node, ast.Call) and _call_name(node) in _POSITION_NAMES
    ]
    if not calls:
        return [
            f"{_RETRY_WRAPPER}() calls no seam entry point — the retry wrapper "
            "is the only path the live door has to the record, so a wrapper "
            "that issues nothing writes nothing"
        ]
    for call in calls:
        bound = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        for flag in ("position", "first_seq", "allocate"):
            value = bound.get(flag)
            if isinstance(value, ast.Name) and value.id == flag:
                continue
            problems.append(
                f"{_RETRY_WRAPPER}() calls {_call_name(call)}(…) with "
                f"{flag}={ast.unparse(value) if value is not None else '<unset>'}"
                f" — the door binds `{flag}` and this wrapper is the only frame "
                f"between it and the seam, so it must forward "
                f"`{flag}={flag}` unchanged. A value invented or dropped here "
                "is a flag bound at the door and discarded one frame in, "
                "which is a switch that does nothing (#12894 review cycle 3)"
            )
    return problems


def live_door_writes_the_journals_position(
        source: str | None = None) -> list[str]:
    """The LIVE door must write layer 1 from the append's ordinal (#9190).

    `EventLog.append` reports the record's journal position, and that number IS
    `journal_event.seq` — the replay numbers records ``enumerate(records,
    start=1)`` over the same read, so a live write and a full replay give one
    record one number by construction. The door therefore has to (a) TAKE the
    ordinal (`seq`) and (b) bind `position` to `seq is not None`, never to a
    literal `False` (the pre-#9190 deferral, which left layer 1 empty on every
    live write) and never to a literal `True` (which would invent a number for
    a log that reported none — the collision #9190 exists to remove).

    Two ways to fail, both checked: the door is missing (the wiring moved and
    this tool must learn the new place), or its `write_records(...)` call does
    not bind `position` to the ordinal-derived expression.

    ``source`` is the INJECTION SEAM, and it exists because a rule that can
    only be run against the real tree is a rule whose firing cannot be proven:
    the tree complies, so every assertion about it stays green when this
    function's body is replaced by ``return []`` — the exact defect the sibling
    ``position_problems_for_module`` was given a synthetic tree to close, moved
    one level down (#9307 review F1). Defaults to reading the real module, so
    ``check()`` and the CLI keep the one call shape.
    """
    if source is None:
        try:
            source = (REPO_ROOT / _LIVE_DOOR_REL).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return [f"{_LIVE_DOOR_REL} could not be read ({exc})"]
    try:
        tree = ast.parse(source, filename=_LIVE_DOOR_REL)
    except SyntaxError as exc:
        return [f"{_LIVE_DOOR_REL} could not be parsed ({exc})"]
    door = next(
        (node for node in ast.walk(tree)
         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
         and node.name == _LIVE_DOOR),
        None,
    )
    if door is None:
        return [
            f"{_LIVE_DOOR_REL} defines no {_LIVE_DOOR}() — the live door "
            "moved, and this check no longer knows where the position rule "
            "lives"
        ]
    problems: list[str] = []
    calls = [
        node for node in ast.walk(door)
        if isinstance(node, ast.Call)
        and _call_name(node) in (_POSITION_NAMES | {_RETRY_WRAPPER})
    ]
    if not calls:
        return [
            f"{_LIVE_DOOR}() calls no seam entry point — nothing is written "
            "through the record module"
        ]
    for call in calls:
        bound = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        value = bound.get("position")
        first_seq = bound.get("first_seq")
        # ⛔ THE PRESENCE OF AN `allocate=` KEYWORD IS THE ARM, NOT THE SPELLING OF
        # ITS VALUE. This used to read `isinstance(allocate, ast.Name) and
        # allocate.id == "allocate"`, so `allocate=True`, `allocate=use_cursor`,
        # `allocate=self._allocate` and `allocate=bool(allocate)` all fell
        # through to the DERIVED arm — which accepts the ordinal pair — and the
        # gate returned `[]` (WIRED, exit 0) for a body that refuses EVERY write
        # at cut-over. Constructed and measured by a fresh-context review
        # (#12894 review cycle 3, P1): each of those four spellings produced
        # `[]` from this function while `replay_plan` refused the same call with
        # `allocate=True derives the position from the record's counter, so
        # start_seq must be left at 1`. A gate that has to recognise the NAME of
        # a value is a gate an edit to the expression defeats.
        #
        # The allocator pair below is the right requirement for ANY value,
        # because it is correct on BOTH arms: with `allocate` false it collapses
        # to exactly the ordinal pair, and with `allocate` true it is the only
        # binding `replay_plan` accepts. So a spelling this checker cannot
        # evaluate still cannot be blessed into a runtime refusal.
        allocate_bound = "allocate" in bound
        if not _is_position_from_ordinal(value, bound=bound):
            # ⛔ THE REMEDY IS PAIR-AWARE. Telling a caller whose body already
            # binds `allocate=` to "bind `position=seq is not None`" would send it
            # to the exact spelling the check just refused (measured: that
            # message was emitted for `position=seq is not None` beside
            # `allocate=allocate`).
            remedy = (
                "so bind `position=True if allocate else seq is not None` "
                "(with `allocate=` bound, the plain ordinal form refuses the "
                "`seq=None` population, because `replay_plan` refuses "
                "`allocate=True` with `position=False`)"
                if allocate_bound else
                "so bind `position=seq is not None`, or the record's allocator "
                "(#12894), so bind `position=True if allocate else seq is not "
                "None` AND `allocate=allocate`"
            )
            problems.append(
                f"{_LIVE_DOOR}() calls {_call_name(call)}(…) with "
                f"position={ast.unparse(value) if value is not None else '<unset>'}"
                " — the live path must WRITE layer 1 from a number that "
                f"EXISTS: {remedy}. A literal `False` is the "
                "pre-#9190 deferral (layer 1 stays empty on every live write); a "
                "literal `True` invents a number that collides with a later "
                "replay's numbering"
            )

        if allocate_bound:
            # ⛔ THE ALLOCATOR ARM's WATERMARK (#12894 review cycle 1, P1). `seq`
            # must NOT be forwarded here: `replay_plan` REFUSES
            # `allocate=True` with a caller watermark, so a body that passes
            # `first_seq=seq …` beside `allocate=allocate` refuses EVERY write
            # the moment a door is cut over — and every production site HAS a
            # `seq` from `log.append`, so that is not a corner. Measured before
            # this rule: the gate returned `[]` for exactly that body (a false
            # PASS on the gate whose whole job is to stop an invented ordinal).
            if first_seq is None or ast.unparse(first_seq) != _ALLOCATOR_FIRST_SEQ:
                problems.append(
                    f"{_LIVE_DOOR}() calls {_call_name(call)}(…) with "
                    f"allocate= and first_seq="
                    f"{ast.unparse(first_seq) if first_seq is not None else '<unset>'}"
                    f" — with `allocate=` bound the record issues the number, so "
                    f"`first_seq` must be `{_ALLOCATOR_FIRST_SEQ}`: forwarding "
                    f"the journal's ordinal is REFUSED by `replay_plan` on that "
                    f"arm (a cut-over door would write nothing at all)"
                )
        elif not _references_ordinal(first_seq):
            problems.append(
                f"{_LIVE_DOOR}() calls {_call_name(call)}(…) with "
                f"first_seq={ast.unparse(first_seq) if first_seq is not None else '<unset>'}"
                " — the ordinal the append reported (#9190) must be the number "
                "the row is keyed on, not a default and not an expression "
                "that merely mentions it"
            )
    return problems


#: `position=` spellings that write layer 1 from a number that EXISTS.
#: `seq is not None` — the journal's own ordinal (#9190). The allocator arm
#: (#12894) is checked separately because it is only honest when the SAME call
#: binds `allocate=`: `position=True if allocate else …` with no `allocate`
#: argument is an invented number wearing the arm's clothes.
_POSITION_FROM_ORDINAL = "seq is not None"
_POSITION_FROM_ALLOCATOR = "True if allocate else seq is not None"


def _is_position_from_ordinal(value: ast.expr | None,
                              *, bound: dict[str, ast.expr] | None = None) -> bool:
    """Is this `position=` bound to a position the caller did not invent?

    See :data:`_POSITION_FROM_ORDINAL` / :data:`_POSITION_FROM_ALLOCATOR`. The
    allocator form requires `allocate=` to be bound to the door's own parameter,
    so the arm cannot be claimed by a body that never receives it.

    ⛔ AND THE CONVERSE IS NOW ENFORCED TOO (#12894 review cycle 2, P2). When
    `allocate=` IS bound, `position=` must be the ALLOCATOR form — accepting the
    plain ordinal form there blessed a body this module exists to catch:
    `position=seq is not None` beside `allocate=allocate` passes a
    `position=False` the moment `log.append` could not prove a position, and
    `replay_plan` refuses `allocate=True` with `position=False`
    ("allocate=True writes the position rows … contradictory"), so EVERY write of
    the documented `seq=None` population (#9252) would be refused as
    `write_failed` with the WARNING "a replay heals the record" — the wrong
    remedy for a population that is repeatable, not a bug. MEASURED: the gate
    returned `[]` for exactly that body. The two arms are not interchangeable;
    the binding has to be judged as a PAIR.
    """
    if value is None:
        return False
    text = ast.unparse(value)
    # Any `allocate=` keyword makes this the allocator arm — see the call site's
    # comment: recognising the VALUE's spelling let four ordinary spellings slip
    # through to the derived arm and be blessed.
    allocate_bound = "allocate" in (bound or {})
    if allocate_bound:
        return text == _POSITION_FROM_ALLOCATOR
    return text == _POSITION_FROM_ORDINAL


#: The `first_seq=` forms that genuinely USE the append's ordinal. An
#: allow-list rather than a walk, because "mentions `seq`" is not "uses it":
#: `first_seq=1 if seq is not None else 1` mentions the ordinal, passes a
#: predicate built on `any(Name(id="seq"))`, and keys EVERY position row at
#: seq 1 — one row for a whole journal under `ON CONFLICT DO NOTHING`, i.e. the
#: "layer 1 is effectively empty" defect this whole rule exists to catch
#: (#9307 review P2). Add a form here when an honest one appears; the omission
#: is a false RED (noisy), never a false green (silent).
_ORDINAL_EXPRESSION_FORMS = frozenset({"seq", "seq if seq is not None else 1"})

#: The `first_seq=` form the ALLOCATOR arm must bind (#12894 review cycle 1).
#: With `allocate=` bound the record issues the number, so the caller's ordinal
#: has no meaning — and `replay_plan` raises rather than dropping it silently,
#: so a body forwarding `seq` refuses every write on a cut-over door. This is
#: therefore the ONLY accepted spelling when `allocate=` is bound: the ordinal
#: form above is a REFUSAL shape on that arm, not an alternative.
_ALLOCATOR_FIRST_SEQ = "1 if allocate else seq if seq is not None else 1"


def _references_ordinal(value: ast.expr | None) -> bool:
    """Does this expression USE the append's ordinal as the row's number?

    Deliberately not "is a bare Name": the honest spelling may be a conditional
    (`first_seq=seq if seq is not None else 1` — `write_records` needs a number
    even when the flag is off), and rejecting that shape would push a lane
    toward a literal default, which is the defect. What must be true is that the
    row's `seq` IS the ordinal, not merely that the expression mentions it.
    """
    if value is None:
        return False
    return ast.unparse(value) in _ORDINAL_EXPRESSION_FORMS


def position_problems_for_module(
        tree: ast.AST, rel: str, *,
        bindings: tuple[dict[str, str], dict[str, tuple[str, str]]] | None = None,
        calls: list[ast.Call] | None = None) -> list[str]:
    """Every `position`-taking record call in ONE module must bind `False`.

    The walker below feeds this the real tree; the tests feed it synthetic
    modules, which is the only way to prove the rule FIRES on a spelling that
    does not exist yet (asserting `position_problems == []` on the real tree
    only proves the rule is SATISFIED — a rule mutated to `return []` stayed
    green, #9231 review P2).
    """
    modules, functions = bindings or _record_bindings(tree)
    problems: list[str] = []
    for node in (calls if calls is not None else ast.walk(tree)):
        if not isinstance(node, ast.Call):
            continue
        owner, name = _resolve_record_call(node, modules, functions)
        if owner is None or name not in _POSITION_NAMES:
            continue
        bound = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        value = bound.get("position")
        if not (isinstance(value, ast.Constant) and value.value is False):
            problems.append(
                f"{rel}:{node.lineno} calls {name}(…) with "
                f"position={ast.unparse(value) if value is not None else '<unset>'}"
                " — a production caller that invents its own `seq` collides "
                "with a later replay's numbering (#9190), so it must pass the "
                "literal `position=False`. The LIVE door is the exception, and "
                "`live_door_writes_the_journals_position` holds it to the "
                "ordinal the journal reported"
            )
    return problems


def production_callers_defer_the_position() -> list[str]:
    """EVERY production call to a `position`-taking record entry point must pass
    `position=False` as a LITERAL.

    `live_door_writes_the_journals_position` reads only the body of the live
    door,
    so a FOURTH door that calls the seam directly — `write_records([...])`,
    `replay([...], conn)`, `RecordWriter().write([...])`, each of whose signature
    default is `position=True` — satisfies claim 1 (a production caller exists),
    is never visited by claim 3, and writes an invented `journal_event.seq` that
    collides with a later replay's numbering on `(org_id, graph_id, seq)` in
    silence (#9190; #9231 review P2). `replay` is named explicitly because it is
    the function the parameter actually lives on: a door spelled
    `record_projection.replay(...)` was invisible to BOTH checks.

    `write_live_record` is NOT held to this: it takes no `position` parameter —
    it takes the ORDINAL (`seq`) and derives the flag internally, which is the
    point of a single door (and what lets layer 1 be written on the live path).
    """
    return list(_package_scan_results().position_problems)


def live_call_sites_pass_the_ordinal() -> list[str]:
    """Every package call to the LIVE door must carry the append's ordinal.

    Claim 3 above parses the door's BODY, so it certifies that the door USES a
    `seq` it was given — and says nothing about whether anyone GIVES it one.
    `write_live_record(record)` is valid Python (`seq: int | None = None`), and
    it silently takes `position=False`, writes no position row, and leaves layer
    1 empty on live writes: the exact #9190 defect this gate exists to catch,
    with the gate still printing WIRED (#9307 review F2). Dropping the argument
    at one of the three doors, or adding a fourth door without it, is therefore
    invisible today and must not be.

    So the ORDINAL'S PROVENANCE is checked at every call site: the argument must
    be a name that is either (a) a REQUIRED parameter of the enclosing function
    (a door may forward the ordinal, but then an omission upstream is a
    `TypeError`, not a silent `None`) or (b) assigned in the same scope from a
    journal `append(...)` call (the append IS the ordinal's only source).
    """
    return list(_package_scan_results().ordinal_problems)


def the_door_reads_the_allocate_flag(
        module_path: Path | None = None) -> list[str]:
    """⛔ IS THE FLAG ACTUALLY READ ON THE DOOR'S PATH? (#13043 review P2-12).

    THE MEASURED DEFECT. Every claim above is about the POSITION's provenance,
    so this gate certified `record wiring — WIRED` over a tree where the allocate
    flag's plumbing had been deleted entirely: `allocate=True` from a caller, and
    the counter's number in the row, are both satisfied by a test harness. The
    flag is what makes the LIVE path allocate, and nothing static asserted it.

    Four facts about the flag's PLUMBING, plus a fifth about its FORWARDING —
    each independently falsifiable, and deleting any one of them is the shape a
    reviewer measured:

    1. ``RECORD_ALLOCATE_ENV`` is a module-level STRING constant;
    2. it is exported in ``__all__`` (an operator's tooling reads it by name);
    3. ``record_live_allocate`` calls the env parser (``*env_flag``) with THAT
       name as its first argument — a helper that returned a constant would pass
       a call-count check and is the defect;
    4. ``write_live_record`` assigns a name from a call to
       ``record_live_allocate`` in ITS OWN scope. A helper nobody calls on the
       door's path is the same as no helper;
    5. ⛔ THE BINDING MUST REACH THE WRITE (#13043 review V2, MEASURED). Fact 4
       is satisfied by a name that is bound and then DISCARDED: keeping
       ``allocate = allocate or record_live_allocate()`` and changing the
       door's ``write_records(…, allocate=allocate)`` to ``allocate=False``
       left this gate printing `record wiring — WIRED`. The class the gate
       exists to catch — a switch that does nothing — was restored while the
       gate stayed green, which is a FALSE PASS (category A). So the door's
       ``write_records`` call must forward one of the names fact 4 proved is
       bound from the flag.

    Read from SOURCE (`ast`), not by importing: the point is that the code that
    ships carries the wiring, and an import would execute the tree under test.
    """
    path = module_path or (PACKAGE / "record_writer.py")
    try:
        rel = path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        # A caller handed a file OUTSIDE the tree (a test's mutated copy): the
        # rule is about SOURCE, so the path only labels the problem.
        rel = path.name
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        return [f"{rel}: cannot be read to answer the flag question ({exc})"]

    problems: list[str] = []
    flag_value: str | None = None
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "RECORD_ALLOCATE_ENV"
                        for t in node.targets)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            flag_value = node.value.value
    if flag_value is None:
        problems.append(
            f"{rel}: no module-level `RECORD_ALLOCATE_ENV = \"…\"` constant — the "
            "allocate flag cannot be read by name, so the door cannot be armed "
            "and the operator tooling has nothing to print")

    exported = False
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__"
                for t in node.targets):
            with contextlib.suppress(Exception):
                exported = "RECORD_ALLOCATE_ENV" in ast.literal_eval(node.value)
    if not exported:
        problems.append(
            f"{rel}: `RECORD_ALLOCATE_ENV` is not in `__all__` — a tool that "
            "needs the flag's name would hard-code it (the drift P2-2 records)")

    functions = {node.name: node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    helper = functions.get("record_live_allocate")
    if helper is None:
        problems.append(
            f"{rel}: `record_live_allocate` is gone — nothing reads the flag")
    else:
        reads_flag = False
        for scope, call in _calls_by_scope(helper):
            if scope is not helper:
                continue
            name = _call_name(call) or ""
            if not name.endswith("env_flag") or not call.args:
                continue
            first = call.args[0]
            if ((isinstance(first, ast.Name) and first.id == "RECORD_ALLOCATE_ENV")
                    or (isinstance(first, ast.Constant)
                        and first.value == flag_value)):
                reads_flag = True
        if not reads_flag:
            problems.append(
                f"{rel}: `record_live_allocate` does not parse "
                "`RECORD_ALLOCATE_ENV` — a helper that answers without reading "
                "the environment cannot be turned on by an operator")

    door = functions.get("write_live_record")
    if door is None:
        problems.append(f"{rel}: `write_live_record` is gone")
    else:
        # The names the door binds FROM THE FLAG, in its own scope.
        flag_names: set[str] = set()
        for name, values in _assigned_targets_in(door).items():
            for value in values:
                if any((_call_name(call) or "").endswith(
                        "record_live_allocate")
                       for _scope, call in _calls_by_scope(value)):
                    flag_names.add(name)
        if not flag_names:
            problems.append(
                f"{rel}: `write_live_record` never binds a name from "
                "`record_live_allocate()` — the flag is read nowhere on the "
                "door's path, so the switch does nothing")
        else:
            # FACT 5 — the binding must REACH THE WRITE (#13043 review V2). A
            # name that is bound and then discarded satisfies every fact above
            # and is the same outcome as no flag at all.
            forwarded = False
            for scope, call in _calls_by_scope(door):
                if scope is not door:
                    continue
                name = _call_name(call) or ""
                # ⛔ THE FORWARDING CALL MAY BE ONE FRAME OUT (#14860).
                # `write_live_record` now calls `_write_records_with_retry`, which
                # re-issues the seam call on a bounded retry, so the flag reaches
                # the write through that wrapper. That is not a licence to drop
                # the check: `retry_wrapper_forwards_the_seam_flags` holds the
                # wrapper to forwarding `allocate=allocate` unchanged, so the two
                # rules together still prove the name bound from the FLAG reaches
                # `write_records(...)`. Without the wrapper arm this fact would
                # report a false NOT-WIRED on a correct tree — and a gate that
                # reds on correct code gets disabled (#10114's class).
                if not (name.endswith("write_records") or name == _RETRY_WRAPPER):
                    continue
                keyword = {kw.arg: kw.value for kw in call.keywords if kw.arg}
                value = keyword.get("allocate")
                if value is None:
                    continue
                referenced = {node.id for node in ast.walk(value)
                              if isinstance(node, ast.Name)}
                if referenced & flag_names:
                    forwarded = True
            if not forwarded:
                bound_names = ", ".join(sorted(flag_names))
                problems.append(
                    f"{rel}: `write_live_record` binds {{{bound_names}}} from "
                    "`record_live_allocate()` but never FORWARDS it to its "
                    "`write_records(...)` call — a bound-and-discarded flag is "
                    "a switch that does nothing, which is the same defect as a "
                    "flag that is read nowhere (pass `allocate=<that name>`)")
    return problems


def ordinal_argument_problems(
        tree: ast.AST, rel: str, *,
        bindings: tuple[dict[str, str], dict[str, tuple[str, str]]] | None = None,
        scoped_calls: list[tuple[ast.AST, ast.Call]] | None = None) -> list[str]:
    """The per-module half of :func:`live_call_sites_pass_the_ordinal`.

    Synthetic-module shaped (like :func:`position_problems_for_module`), because
    a rule that is only ever run against a complying tree cannot be proven to
    fire.
    """
    modules, functions = bindings or _record_bindings(tree)
    problems: list[str] = []
    for scope, call in (scoped_calls if scoped_calls is not None
                        else _calls_by_scope(tree)):
        owner, name = _resolve_record_call(call, modules, functions)
        if owner is None or name != _LIVE_DOOR:
            continue
        bound = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        value = bound.get("seq")
        where = f"{rel}:{call.lineno}"
        if value is None:
            problems.append(
                f"{where} calls {_LIVE_DOOR}() without `seq=` — the ordinal "
                "defaults to None, so the write silently takes "
                "`position=False` and layer 1 stays empty on a live write "
                "(#9190). Pass the append's own ordinal: `seq=<the value "
                "the journal append returned>`"
            )
            continue
        if not isinstance(value, ast.Name):
            problems.append(
                f"{where} calls {_LIVE_DOOR}() with "
                f"seq={ast.unparse(value)} — an expression the journal never "
                "reported. The ordinal is the append's return value, never a "
                "number this code computes (#9190)"
            )
            continue
        origin, detail = _name_origin(scope, value.id)
        if origin == "required-parameter":
            continue
        if origin == "appended":
            continue
        if origin == "optional-parameter":
            problems.append(
                f"{where} calls {_LIVE_DOOR}(…, seq={value.id}) where "
                f"`{value.id}` is a parameter of {_function_name(scope)}() "
                "WITH A DEFAULT — one caller omitting it becomes a silent "
                "`seq=None` and layer 1 stays empty (#9190). Make the "
                "parameter required, so the omission is a TypeError"
            )
        elif origin == "other":
            problems.append(
                f"{where} calls {_LIVE_DOOR}(…, seq={value.id}) where "
                f"`{value.id}` is assigned in {_function_name(scope)}() from "
                f"{detail}, not from a journal append — the position row would "
                "be numbered by something other than the journal (#9190)"
            )
        else:
            problems.append(
                f"{where} calls {_LIVE_DOOR}(…, seq={value.id}) where "
                f"`{value.id}` is neither an append result nor a required "
                f"parameter of {_function_name(scope)}() — this check cannot "
                "see where the ordinal came from, and an unreadable source is "
                "not a pass (#9190)"
            )
    return problems


#: The one spelling that PRODUCES a journal ordinal. `EventLog.append` returns
#: the record's position (#9190); nothing else may stand in for it.
_APPEND_NAME = "append"


def _function_name(scope: ast.AST) -> str:
    return getattr(scope, "name", "<module>")


#: The names a journal is bound under where a record is appended — `log` in
#: `sdk.py`, `self.log` in `api.py`, `api.log` in `mining.py`.
#:
#: The RECEIVER has to be a journal, not merely something with an `append`: a
#: list's `append` returns `None`, which the door maps to `position=False`, i.e.
#: layer 1 silently empty with no error, no counter and a `WIRED` verdict (#9307
#: review I1). Widening this list is a false RED (noisy) when an honest door
#: binds its journal under a new name; leaving it as "any `.append`" is a false
#: GREEN (silent), which is the direction this gate may not fail in.
_JOURNAL_RECEIVERS = frozenset({"log", "journal", "event_log"})


def _is_journal_append(value: ast.expr) -> bool:
    """Is this `<journal>.append(…)` — the ONE call that yields an ordinal?

    Name-only matching accepted `self._pending.append(rec)` (a list, returns
    `None`) and so certified a door that writes no position row at all (#9307
    review I1). The receiver is matched on its FINAL name, so all three shipped
    spellings — `log.append(…)`, `self.log.append(…)`, `api.log.append(…)` —
    resolve to a journal.
    """
    if not (isinstance(value, ast.Call) and _call_name(value) == _APPEND_NAME):
        return False
    func = value.func
    if not isinstance(func, ast.Attribute):
        return False  # a bare `append(…)` names no journal to have appended to
    receiver = func.value
    if isinstance(receiver, ast.Name):
        return receiver.id in _JOURNAL_RECEIVERS
    if isinstance(receiver, ast.Attribute):
        return receiver.attr in _JOURNAL_RECEIVERS
    return False


def _assigned_targets_in(scope: ast.AST) -> dict[str, list[ast.expr]]:
    """`{name: [value, …]}` for every simple assignment in `scope`'s OWN body.

    The many-names form of :func:`_assignments_in`, needed by the wiring gate's
    FORWARDING fact (#13043 review V2): the name a door binds the flag to is not
    necessarily `allocate`, so the rule cannot hard-code one name to look for.
    Same scoping reason as its sibling: a nested function's bindings are not this
    scope's.
    """
    found: dict[str, list[ast.expr]] = {}

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.Lambda)):
                continue  # a nested scope's bindings are not this one's
            if isinstance(child, ast.Assign):
                value, targets = child.value, child.targets
            elif isinstance(child, (ast.AnnAssign, ast.NamedExpr)):
                value, targets = child.value, [child.target]
            else:
                value, targets = None, []
            if value is not None:
                for target in targets:
                    if isinstance(target, ast.Name):
                        found.setdefault(target.id, []).append(value)
            visit(child)

    visit(scope)
    return found


def _assignments_in(scope: ast.AST, name: str) -> list[ast.expr]:
    """Every value assigned to `name` in `scope`'s OWN body.

    Scoped rather than `ast.walk(scope)`, for the reason `_calls_by_scope`
    exists: `ast.walk` enters a NESTED function, so a helper that happens to do
    `seq = log.append(record)` made an outer `seq = self._counter + 1` read as
    "the append's result" — and the gate printed `WIRED` for a door that
    computes its own number (#9307 review I1).
    """
    return _assigned_targets_in(scope).get(name, [])


def _calls_by_scope(tree: ast.AST) -> list[tuple[ast.AST, ast.Call]]:
    """`(enclosing scope, call)` for every call, per SCOPE.

    `ast.walk` cannot answer this: it enters a nested function and still
    reports the outer one as the enclosing scope, which would let a helper
    inside a door inherit the door's `seq`.
    """
    found: list[tuple[ast.AST, ast.Call]] = []

    def visit(node: ast.AST, scope: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.Lambda)):
                visit(child, child)
                continue
            if isinstance(child, ast.Call):
                found.append((scope, child))
            visit(child, scope)

    visit(tree, tree)
    return found


def _is_parameter(scope: ast.AST, name: str) -> bool:
    """Is `name` a parameter of this function, whatever its default? (#14002)

    The forwarding shape every door uses: the chokepoint's decision arrives as an
    argument and is passed straight through, so its provenance is the CALLER's
    write, not a value this scope invented. `_parameters` answers the same
    question; this reads as intent at the one call site that needs it.
    """
    return name in _parameters(scope)


def _parameters(scope: ast.AST) -> dict[str, ast.expr | None]:
    """`{parameter: default-or-None}` for one function signature."""
    args = getattr(scope, "args", None)
    if not isinstance(args, ast.arguments):
        return {}
    positional = [*getattr(args, "posonlyargs", []), *args.args]
    defaults: list[ast.expr | None] = [None] * (
        len(positional) - len(args.defaults)) + list(args.defaults)
    params: dict[str, ast.expr | None] = {
        arg.arg: default
        for arg, default in zip(positional, defaults, strict=True)}
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        params[arg.arg] = default
    return params


def _name_origin(scope: ast.AST, name: str) -> tuple[str, str]:
    """Where `name` comes from in `scope`: `(origin, detail)`.

    Origins: `required-parameter` · `optional-parameter` · `appended` ·
    `other` (assigned here, but not from an append) · `unknown`.

    `appended` needs EVERY binding of the name in this scope to be a JOURNAL
    append: one append among other assignments does not prove which value
    reached the call, and a single non-journal `.append`/computed value is a
    number the journal never reported. Over-strict is a false RED (noisy);
    under-strict is a silent empty layer 1 (#9307 review I1).
    """
    params = _parameters(scope)
    if name in params:
        default = params[name]
        return (("required-parameter", "") if default is None
                else ("optional-parameter", ast.unparse(default)))
    assigned = _assignments_in(scope, name)
    if assigned and all(_is_journal_append(value) for value in assigned):
        return "appended", ""
    if assigned:
        return "other", ", ".join(sorted({ast.unparse(v) for v in assigned}))
    return "unknown", ""


def _calls_with_enclosing_tests(
        scope: ast.AST) -> list[tuple[ast.Call, list[ast.expr]]]:
    """`(call, [tests of every enclosing `if`])` within ONE scope's own body.

    Per-scope for the reason :func:`_calls_by_scope` exists — `ast.walk` would
    let a nested helper's statements inherit the outer function's guards.

    ⚠️ It does NOT record WHICH BRANCH (body vs `orelse`) the call sits in, and it
    cannot honestly: `journal_skipped = False` appends, so a rule demanding the
    BODY would be wrong for every correct tree. What it proves is that the append
    is *behind the decision at all* — an append moved out of the guard is
    unconditionally reachable again. Which branch is right is pinned by
    behaviour, in `tests/test_14002_record_only_journal.py`. Stated because a
    check that overstates what it proves is a false PASS one level up.
    """
    found: list[tuple[ast.Call, list[ast.expr]]] = []

    def visit(node: ast.AST, tests: list[ast.expr]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.Lambda)):
                continue  # a nested scope's guards are not this one's
            if isinstance(child, ast.If):
                visit(child, [*tests, child.test])
                continue
            if isinstance(child, ast.Call):
                found.append((child, tests))
            visit(child, tests)

    visit(scope, [])
    return found


def _names_in(node: ast.AST) -> set[str]:
    """Every `ast.Name` id referenced under `node` (including attribute roots)."""
    return {child.id for child in ast.walk(node)
            if isinstance(child, ast.Name)}


def _call_names_in(node: ast.AST) -> set[str]:
    """The callee name of every call under `node`, INCLUDING `node` itself.

    `ast.walk(node)` yields `node` first, so an assignment whose value IS the
    call (`x = record_owns_position(…)`) is seen — which
    :func:`_calls_by_scope` deliberately is not, because it starts from the
    CHILDREN of what it is given. Using the wrong one made fact 1 of
    :func:`the_chokepoint_skips_the_append` red on a correct tree: the shape it
    was written for (`x = a or helper()`) is a BoolOp, not a bare Call.
    """
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = _call_name(child)
            if name:
                names.add(name)
    return names


def _is_append_call(call: ast.Call) -> bool:
    """An append that yields an ORDINAL: `<journal>.append(…)` or a bare `append()`.

    ⛔ The bare form is NOT `any function called append`: `record_sink.append(x)`,
    `list.append`, `self._pending.append(rec)` all return `None` and none of them
    is the journal. So the receiver form is delegated to
    :func:`_is_journal_append` (which checks the JOURNAL'S name), and the bare
    form is accepted only because it is the injected callable `live_write.write`
    takes as `append=` — the SDK's wrapper exists precisely so a door can count
    append failures AROUND the append.
    """
    if _is_journal_append(call):
        return True
    return isinstance(call.func, ast.Name) and call.func.id == _APPEND_NAME


def the_chokepoint_skips_the_append(module_path: Path | None = None) -> list[str]:
    """⛔ IS THE JOURNAL APPEND ACTUALLY BEHIND THE CUTOVER DECISION? (#14002).

    THE DEFECT THIS HOLDS SHUT. The fix for #14002 is that a CUT-OVER graph's
    write does not touch the JSONL — the record owns the ordinal, so there must
    not be a second allocator to agree with. Three ways that fix can be deleted
    while every other claim of this gate still holds, and all of them are silent:

    * the decision is replaced by a constant (``journal_skipped = False``) — the
      tree compiles, the append still happens, and the concurrency wedge returns
      exactly as it was;
    * the decision is kept and the append moved OUT of its guard — one line, and
      the file grows again while the flag and the counter both look right;
    * the decision is kept and dropped at the FORWARDING site — the seam then
      reads a ``seq=None`` it cannot tell from the #9307 unproven state, and
      every write on a cut-over graph is refused (`position_unverifiable`).

    Four facts, each independently falsifiable, all read from SOURCE (an import
    would execute the tree under test — and `live_write` imports half the
    package):

    1. ``live_write.write`` binds a name from a call whose callee ends in
       ``record_owns_position``;
    2. the module-level helper it calls ACTUALLY ASKS THE RECORD (its own body
       reaches a ``*record_owns_position`` call) — a helper answering a constant
       satisfies fact 1 and is the same defect as no helper;
    3. every journal ``append`` call in ``write`` sits inside an ``if`` whose test
       references that bound name — including the injected-callable form;
    4. the ``project(…)`` call in ``write`` forwards ``journal_skipped=<name>``.

    Fact 4's sibling for the other doors is
    :func:`journal_skip_forwarding_problems`, which reads the same property at
    every package call site of ``write_live_record``.
    """
    path = module_path or (PACKAGE / "live_write.py")
    try:
        rel = path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        # A caller handed a file OUTSIDE the tree (a test's mutated copy): the
        # rule is about SOURCE, so the path only labels the problem.
        rel = path.name
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        return [f"{rel}: cannot be read to answer the journal-skip question ({exc})"]

    functions = {node.name: node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    problems: list[str] = []
    door = functions.get("write")
    if door is None:
        # The chokepoint's name is the contract every door calls; a rename is a
        # change to that contract, not an internal detail.
        return [f"{rel}: `write` is gone — the chokepoint cannot be inspected"]

    # ── fact 1: the decision is MEASURED, not assumed ────────────────────────
    skipped: set[str] = set()
    for name, values in _assigned_targets_in(door).items():
        for value in values:
            if any(callee.endswith("record_owns_position")
                   for callee in _call_names_in(value)):
                skipped.add(name)
    if not skipped:
        problems.append(
            f"{rel}: `write` never binds a name from `*record_owns_position(…)` "
            "— the append is not conditional on the record owning the ordinal, "
            "so a cut-over graph keeps TWO allocators and the "
            "`position_divergence` wedge returns under concurrent writers "
            "(#14002)")

    # ── fact 2: the helper ANSWERS FROM the record, and RETURNS it ──────────
    # ⛔ CALLING IS NOT RETURNING (#14002 review cycle 4, P2). This fact used to
    # accept any helper whose body reached a `*record_owns_position` call, so
    # `record_owns_position(...)` followed by `return False` — the whole fix
    # disabled — satisfied it, and no DB-free leg drove the real helper either
    # (every chokepoint leg monkeypatches it), so the suite stayed green. The
    # returned EXPRESSION must now contain the call, which is the shape a
    # "plant the call, answer a constant" edit cannot fake.
    helpers = {name for name in functions if name.endswith("record_owns_position")}
    if helpers:
        for helper in helpers:
            node = functions[helper]
            returns = [child for child in ast.walk(node)
                       if isinstance(child, ast.Return) and child.value is not None]
            answers = [ret for ret in returns
                       if any((_call_name(call) or "").endswith(
                                  "record_owns_position")
                              for call in ast.walk(ret.value)
                              if isinstance(call, ast.Call))]
            if not answers:
                problems.append(
                    f"{rel}: `{helper}` never RETURNS the record's own "
                    "`record_owns_position(…)` answer — a helper that calls it "
                    "and answers a constant (or a bare `return False`) skips the "
                    "append for every graph, or appends on every graph, while "
                    "this gate and every DB-free leg stay green (#14002)")

    # ── fact 3: the append is behind the decision ────────────────────────────
    for call, tests in _calls_with_enclosing_tests(door):
        if not _is_append_call(call):
            continue
        referencing = [test for test in tests if _names_in(test) & skipped]
        if not referencing:
            problems.append(
                f"{rel}:{call.lineno} appends to the journal OUTSIDE the "
                f"cutover guard — `{_call_name(call)}` is reached whether or "
                "not the record owns the ordinal, which reintroduces the "
                "second allocator the cutover removes (#14002)")

    # ── fact 4: the decision REACHES the seam ────────────────────────────────
    forwarded = False
    for scope, call in _calls_by_scope(door):
        if scope is not door:
            continue
        func = call.func
        if not (isinstance(func, ast.Name) and func.id == "project"):
            continue
        bound = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        value = bound.get("journal_skipped")
        if value is not None and (_names_in(value) & skipped):
            forwarded = True
    if not forwarded:
        problems.append(
            f"{rel}: `write` calls `project(…)` without forwarding "
            "`journal_skipped=<the decision>` — the seam cannot tell \"no line, "
            "the counter owns the number\" from the #9307 unproven state, so "
            "EVERY write on a cut-over graph is refused "
            "(`position_unverifiable`) while the append is correctly skipped "
            "(#14002)")
    return problems


def journal_skip_forwarding_problems(
        tree: ast.AST, rel: str, *,
        bindings: tuple[dict[str, str], dict[str, tuple[str, str]]] | None = None,
        scoped_calls: list[tuple[ast.AST, ast.Call]] | None = None) -> list[str]:
    """The per-module half of :func:`live_call_sites_forward_the_journal_skip`.

    Synthetic-module shaped (like :func:`position_problems_for_module`), because
    a rule that only ever runs against a complying tree cannot be proven to fire.

    ⛔ A CONSTANT IS NOT A FORWARD (#14002 review, P2). Certifying on the
    KEYWORD'S PRESENCE alone let three mutants through — `journal_skipped=False`,
    `=True`, `=None` — and each is a real defect: a hard-coded ``False``
    re-creates the exact loss shape this change exists to prevent (the chokepoint
    skips the append, so the seam sees `seq=None`, reads it as the #9307
    unproven state, refuses `position_unverifiable`, and the write is in neither
    store — with the gate printing `WIRED`), and a hard-coded ``True`` forces
    allocation on a graph that is not cut over. The value must be a NAME, the
    same rule :func:`the_chokepoint_skips_the_append` fact 4 applies at the
    chokepoint.
    """
    modules, functions = bindings or _record_bindings(tree)
    problems: list[str] = []
    for scope, call in (scoped_calls if scoped_calls is not None
                        else _calls_by_scope(tree)):
        owner, name = _resolve_record_call(call, modules, functions)
        if owner is None or name != _LIVE_DOOR:
            continue
        bound = {kw.arg: kw.value for kw in call.keywords if kw.arg}
        value = bound.get("journal_skipped")
        if value is None:
            problems.append(
                f"{rel}:{call.lineno} calls {_LIVE_DOOR}() without "
                "`journal_skipped=` — on a cut-over graph the caller has no "
                "journal line to hand the seam, and a seam that is not told so "
                "refuses the write as `position_unverifiable` (counted, WARNed, "
                "permanent). Forward the chokepoint's own decision (#14002)")
            continue
        if not isinstance(value, ast.Name):
            problems.append(
                f"{rel}:{call.lineno} calls {_LIVE_DOOR}() with "
                f"journal_skipped={ast.unparse(value)!r} — a CONSTANT is not the "
                "chokepoint's decision: `False` re-creates the two-allocator "
                "loss (the append is skipped and the seam refuses the write as "
                "`position_unverifiable`, so it lands in neither store) and "
                "`True` forces allocation on a graph that is not cut over. "
                "Forward the name the chokepoint bound (#14002)")
            continue
        # ⛔ A NAME IS NOT PROVENANCE EITHER (#14002 review cycle 3, P3). A door
        # can bind a LOCAL constant (`journal_skipped = True`) a few lines above
        # the call and forward that name — the same two defects, one assignment
        # away, with the gate green. So the name must be either a PARAMETER of the
        # enclosing door (the forwarding shape the SDK uses) or bound in that
        # scope from a call whose callee is the chokepoint's decision.
        #
        # ⛔ AND A PARAMETER THAT IS REBOUND IS NOT A FORWARD EITHER (#14002
        # review cycle 8, F1). The arm below asks whether the NAME is in the
        # signature — and a name that is in the signature AND assigned a constant
        # in this scope is a REBIND, not a forward: the call still reads
        # `journal_skipped=journal_skipped`, the caller's decision is gone by the
        # time that name is read, and this gate certified it. That is the same
        # two defects one assignment away, reached through the arm that was
        # supposed to close it, so the parameter arm is skipped when this scope
        # ASSIGNS the name and the provenance check below decides instead (a
        # rebind from the chokepoint's own `*record_owns_position(…)` is still a
        # forward, and still passes).
        assigned = _assigned_targets_in(scope)
        if _is_parameter(scope, value.id) and value.id not in assigned:
            continue
        origins = assigned.get(value.id, [])
        if any(callee.endswith("record_owns_position")
               for origin in origins for callee in _call_names_in(origin)):
            continue
        problems.append(
            f"{rel}:{call.lineno} forwards `{value.id}` as `journal_skipped`, but "
            f"`{value.id}` is not an UNREBOUND parameter of "
            f"{_function_name(scope)}() nor bound from the chokepoint's "
            "`*record_owns_position(…)` decision in this scope — a parameter "
            f"this scope REBINDS (`{value.id} = …`), or a locally bound "
            "constant, is the same defect as a "
            "literal: `False` skips the append and gets every cut-over write "
            "refused, `True` forces allocation on a graph that is not cut over "
            "(#14002)")
    return problems


def live_call_sites_forward_the_journal_skip() -> list[str]:
    """Every package door forwards the CUTOVER DECISION to the live seam.

    Sibling of :func:`live_call_sites_pass_the_ordinal`, one flag over: that
    check holds every door to handing the seam the append's ordinal, and this one
    holds every door to telling it when there IS no ordinal because the record
    owns the position (#14002). They fail in opposite directions — a dropped
    ordinal writes a row-less record, a dropped skip refuses every write on a
    cut-over graph — and both are invisible without a static read of the call
    sites.
    """
    problems = the_chokepoint_skips_the_append()
    problems.extend(_package_scan_results().journal_skip_problems)
    return problems


def check() -> tuple[int, dict[str, object]]:
    """The whole gate: read the tree, import the fold, return `(exit code, report)`.

    The shared package scan is scoped to THIS invocation (`_scan_scope`) and
    reset in `finally`, so each call reads the current tree and a later call or
    direct rule call never sees a cached verdict (#17750). `check()` itself is
    not memoised across calls.
    """
    with _scan_scope():
        callers, parse_problems = find_production_callers()
        writers, fold_problems = layer_writers()

        gaps = []
        declared_gaps: list[dict[str, str]] = []
        for layer, tables in LAYERS.items():
            for table in tables:
                if writers.get(table):
                    continue
                deferral = DECLARED_GAPS.get(table)
                if deferral:
                    declared_gaps.append(
                        {"layer": layer, "table": table, "deferral": deferral})
                else:
                    gaps.append(
                        f"{layer} layer has NO writer: {table} is not written by "
                        "any record type in RECORD_MUTATIONS"
                    )
        # A STALE exemption is a FAILURE, not a permanent licence (#9231 review P2):
        # `DECLARED_GAPS` is the one lever that can turn this gate from exit 1 to
        # exit 0 (delete the sole failure a missing layer produces), so it must not
        # outlive the reason it was granted. The day `journal_event` gains a live
        # writer, #9190 is done and this entry has to go — silently keeping it would
        # hide the NEXT table that lost its writer.
        for table, deferral in DECLARED_GAPS.items():
            if writers.get(table):
                gaps.append(
                    f"DECLARED_GAPS is STALE: {table} HAS a writer now "
                    f"({', '.join(sorted(set(writers[table])))}), so the deferral "
                    f"({deferral.splitlines()[0][:60]}…) must be removed — a "
                    "standing exemption turns a future missing writer into a pass"
                )
        position_problems = (live_door_writes_the_journals_position()
                             + retry_wrapper_forwards_the_seam_flags()
                             + live_call_sites_pass_the_ordinal()
                             + production_callers_defer_the_position()
                             + the_door_reads_the_allocate_flag()
                             + live_call_sites_forward_the_journal_skip())

        report: dict[str, object] = {
            "production_callers": callers,
            "layer_writers": {t: sorted(set(types)) for t, types in writers.items()},
            "gaps": gaps,
            "declared_gaps": declared_gaps,
            "parse_problems": parse_problems,
            "fold_problems": fold_problems,
            "position_problems": position_problems,
        }

        if parse_problems or fold_problems:
            report["verdict"] = "CANNOT ANSWER"
            return 2, report
        if not callers:
            report["verdict"] = "NOT WIRED"
            report["reason"] = (
                "no module inside tortoise/ imports AND calls the record's write "
                "half — the record has no production call site (#9078)"
            )
            return 1, report
        if gaps or position_problems:
            report["verdict"] = "NOT WIRED"
            return 1, report
        report["verdict"] = "WIRED"
        return 0, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    args = parser.parse_args(argv)
    code, report = check()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
        return code

    callers = report["production_callers"]
    writers = report["layer_writers"]
    print(f"record wiring — {report['verdict']}")
    for key in ("parse_problems", "fold_problems"):
        for problem in report[key]:
            print(f"  ✗ unreadable: {problem}")
    if callers:
        for caller in callers:
            print(f"  ✓ caller: {caller['module']} → {', '.join(caller['calls'])}")
    else:
        print("  ✗ caller: none — no module in tortoise/ calls the write half")
    for layer, tables in LAYERS.items():
        written = [table for table in tables if writers.get(table)]
        if written:
            detail = ", ".join(
                f"{table} ({len(writers[table])} record types)" for table in written
            )
            print(f"  ✓ {layer:12s}: {detail}")
        else:
            print(f"  ✗ {layer:12s}: no writer for any of {list(tables)}")
    for problem in report["position_problems"]:
        print(f"  ✗ position: {problem}")
    for gap in report.get("declared_gaps", []):
        print(f"  ⚠ {gap['layer']:12s}: {gap['table']} — DECLARED GAP: {gap['deferral']}")
    if report.get("reason"):
        print(f"  reason: {report['reason']}")
    return code


if __name__ == "__main__":
    sys.exit(main())
