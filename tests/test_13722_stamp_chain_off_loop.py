"""#13722 — the capture provenance stamp chain must not run on the event loop.

WHAT THIS PINS. Issue #13722 is a private-beta launch blocker: `/health`'s
`loop_blocks` reported `max_age_s` 53.041, i.e. the single uvicorn worker's
event loop was blocked for 53 s, and the stack's leaf was the record fold
(`record_projection._ordered_column_ops` -> `record_writer.write_live_record`
-> `record_projection.replay`).

The measured cause is not a parse and not a prewarm: every live record write is
blocking Postgres round trips taken on the CALLER's thread (two tenant-prologue
statements, the cursor-presence read, the plan's statements, one commit), and the
capture handler's provenance stamp chain emits one record per stamped id. ⛔ THE
COUNT IS PER RECORD TYPE and the stamp's type is `PointRevised`, whose plan is TWO
statements (`UPDATE public.point` + the `journal_event` row) — SIX round trips,
not the SEVEN of the `PointAdded` shape, whose EXTRA plan statement is the
`node_identity` insert — the FIRST of that shape's three (identity row, point
row, `journal_event`), because `node_identity` is the composite-FK parent
(measured through `record_projection.replay_plan` at this
head: `PointRevised` -> 2, `PointAdded` -> 3). At N = 6: 53.041 s / (6 x
round-trip latency) = 1921 / 58 / 36.7 records at the 4.6 / 152.5 / 240.7 ms
latencies measured on the live box (1647 / 49.7 / 31.5 at N = 7);
`workload_in_flight` was observed at 19-32, so at the worst latency the wedge is
a few dozen records — the in-flight population's order, i.e. the stamp chains of
the captures in flight rather than a hidden blocker.

So the fix is to take that chain OFF the loop, and the pin is structural rather
than a wall-clock assertion (a timing assertion in a test rots into a pass, and
this one would also need a real Postgres). It asserts, for every
`_stamp_capture_provenance(...)` call in `hosted_api` — in CALL position, under a
bare name or as an `obj.name` attribute, since the door population resolves its
callee through the same predicate every other arm uses — and, separately, that no
STATIC reference this pass can see binds, aliases, passes or otherwise reads that
name outside a call, since a `_prov = _stamp_capture_provenance; _prov(…)` alias, a
`getattr(…)` or a `.__call__(…)` is the same call under a spelling this walk cannot
follow. ⛔ THAT
SEAL IS STATIC-ONLY, exactly as the chain-name paragraph below states: a name
assembled from an unfoldable string (`eval("".join(["_stamp_capture",
"_provenance"]))`) or a computed `getattr` is OUTSIDE this pin and needs the
run-time guard in #14528:

1. the function that contains the call (its innermost enclosing function) is
   handed to `_run_off_loop(_CAPTURE_EXECUTOR, …)` — the #10893/#14086 house
   contract: the capture pool, bounded workers, contextvars copied per attempt,
   NOT `asyncio.to_thread`'s shared default executor (see `_run_off_loop`'s own
   comment) — so the per-id record writes do not run on the loop; and
2. that submission is AWAITED, so a raise in the worker still reaches the
   submitter's own `except` (#8501's non-fatal warning arm); and
3. the containing function is a SYNC `def`, because `_run_off_loop` runs `fn`
   synchronously inside the worker (`monitoring.confine_context`) — handed an
   `async def` it returns an unawaited coroutine object and NOTHING runs: no
   record, no append, no warning, no exception, and a green pin; and
4. the containing function is referenced **only as that submission's callable**
   — any other reference (an inline `_stamp_chain()`, a
   `_CAPTURE_EXECUTOR.submit(_stamp_chain)`) is a second way to run the chain
   and reds, however many submissions also exist elsewhere in the module; and
5. every submission of that function is REACHABLE — when ALL of them sit under a
   guard whose value is STATICALLY FALSE, no submission is ever reached and the
   chain runs nowhere. A dead-guarded duplicate beside a live submission is inert
   (it runs nothing) and stays green.

   ⛔ THE CRITERION IS "always false", NOT "CPython constant-folds it", and the
   difference is deliberate: a fixer disables a leg by making the guard false, so
   `[]` / `{}` / `{*()}` are as dead as `False` even though CPython evaluates them
   at run time. ⛔ "FOLDED" IS NOT THE CRITERION EITHER, and the earlier phrasing
   of this paragraph ("`dis` folds only a literal constant such as
   `False` / `0` / `()`") was false on the interpreter it names (review P3 at
   `b6d7bc716`, measured): CPython 3.12.3 also drops the body for `-0.0`,
   `not True`, `True and False` and `0 if True else 1`. What survives to run time
   is precisely the COLLECTION literals (`[]`, `{}`, `{*()}`) plus a run-time
   operand whose failing operand is a collection (`_x and []` — not `_x and False`,
   whose body the optimizer DOES drop) — which is why the pin grades "always
   false" instead.
   Graded, i.e. decided by `_literal_truth`: falsy and empty-collection literals
   (an unpack is decided by its OPERAND, so `{*()}` is empty and `{*{1}}` is not),
   signed numeric literals (`-0.0`), `f''`, a zero-argument builtin constructor
   (`set()`, `dict()`, `list()`, …), a comparison of literals (`1 < 0`, `1 == 2`).
   For `is`/`is not` identity, graded only where the PROGRAM decides it: a
   singleton operand (`None`/`True`/`False`), or two operands that cannot be the
   same object (`1 is 2`, `(1, 2) is (1, 3)`, `0.0 is 0`) — never two EQUAL
   non-singleton literals (`'ab' is 'ab'`, `() is ()`), whose identity is an
   interning detail that CPython happens to answer True and another
   implementation need not,
   `not X`, `and`/`or` over them, a conditional expression whose test — or whose
   two branches — decide it (`` X if False else Y ``, `` X if PAYLOAD else X ``,
   and an `if`-expression IN test position such as `` if (0 if True else 1): ``),
   a `match` case's `if` guard (`case _ if False:`), a `for`/`async for`
   iterable (`for _ in ():` never enters its body), a comprehension's
   generator iterables and `if` clauses (`[await … for _ in ()]`,
   `[await … for _ in _xs if False]`), and the ELSE branch of an always-TRUE
   `if`/`if`-expression (`if True: … else: await …` never runs the `else`).
   Ungraded: anything
   `_literal_truth` answers `None` for — a run-time constant (`if _FEATURE:`), an
   unpack of a run-time value, an arbitrary call, two equal non-singleton
   literals compared by `is`, and an expression-position short circuit
   (`False and await …`), where the submission sits inside the `BoolOp` rather
   than under an `if`/`while`/`for`/`if`-expression/match/comprehension guard.
   ⛔ ALSO UNGRADED, and the line is drawn at GUARDS on purpose: control flow
   that is not a boolean expression around the body — a `return`/`raise` before
   the submission, a `break`/`continue`, an `assert False` — is an
   unreachable-body question an expression grader cannot answer, so it is
   neither graded here nor implied by these arms; the run-time guard in #14528
   is its home. The same is true of a `while`'s `else` in BOTH polarities: it
   runs when the loop completes WITHOUT a `break`, so deciding it needs break
   analysis rather than an expression walk.

⛔ NESTING IS NOT THE PROPERTY, and a first cut of this file asserted it: the
chain already lives in `_report_capture`, a nested `async def`, and nesting a
coroutine changes nothing about which thread runs it (it is `await`ed on the
loop). That assertion was falsified against `origin/main` before it landed.

⛔ AND A SUBMISSION THAT NAMES NOTHING IS NOT A SUBMISSION (#14535). Properties
1-5 all decide on a NAME — a bare `def` name or an `obj.name` attribute whose
`.attr` matches — so a submission of an ATTRIBUTE that merely shares the chain's
name satisfied every one of them while the only real definition was never handed
to the pool; the pin reported "submitted and awaited" about a callable that does
not exist, and at run time the spelling raised at the CALLER's own argument
evaluation, on the loop — the existing `except` logged the non-fatal warning, and
what did not happen was any stamping: no record, no `PointRevised`, no eventId, no
chain (measured GREEN before `_unresolved_submissions` existed).
The spelling must therefore RESOLVE to a definition before it counts: an
attribute to a method of the class the submission's `self`/`cls` belongs to (bases
are NOT walked, so an inherited method REDs; any OTHER receiver SPELLING — `holder.x`,
`super().x`, `self.member.x` — is resolved module-wide, because the receiver's type is
not inferred, and a name only a SIBLING class defines is therefore ACCEPTED there even
though it raises `AttributeError` at run time — a declared limit of that leg, not a
claim the receiver was unknowable), a bare name to a
binding that is IN PLACE where the submission evaluates it — one of the
module-level forms this walk COLLECTS (a `def`, a `class`, an import, an
assignment; in place once the module body has FINISHED, which carries an
assumption stated just below), or a `def` in the same or an enclosing function
scope that has already executed. Where the walk cannot see, it REFUSES: a method
inherited from a BASE class REDs, whether that base is defined in this module or
in another, and so does a module-level binding form the collector does not
recognise — a `for` or
`with` target, a tuple or walrus target — because refusing a legal spelling is
friction on a pin, never a silent pass.

⛔ AN `except … as` TARGET IS NOT THAT FRICTION (round-15 finding 2, P3, measured):
its name is CLEARED when the handler ends (`exec` of the same source leaves it
unbound — the reference's own `finally: del N` translation), so refusing it is
CORRECT and a reader must not "fix" the over-block. ⛔ AND `del` IS NOT A BINDING
BUT IT IS NOT NOTHING EITHER (corrected, round-23): the RECEIVER collector gathers
`ast.Del` deliberately (`del self` leaves the name unbound, so the submission raises
`UnboundLocalError`), while the BARE-NAME leg answers "resolves" off the preceding
assignment and relies on the STRAY-REFERENCE arm. Reading this paragraph as "the
collector never sees `del`" would delete the receiver arm's `Del` clause and reopen
the fail-open it closes.

⛔ ASSUMED, and stated rather than implied (round-15 finding 1, P2, measured): the
module-level half is accepted on the premise that a submission first EVALUATES
after the module body has finished. No walk can see call sites, so a module that
RUNS the submitting function during import — a top-level `asyncio.run(…)` above the
`def` — reports GREEN over a `NameError`. That shape is DECLARED OUT OF SCOPE in
the resolver's docstring; the short-circuit is not made order-aware, because any
rule that did would RED legal trees whose top-level statements never reach the
submission.

WHAT WOULD RED IT. Reverting the chain to the loop (the pre-#13722 shape, no
submission at all) reds 1; a submission to a different pool reds 1; dropping the
`await` (`asyncio.ensure_future`, a bare un-awaited `_run_off_loop(...)`) reds 2;
turning the containing function into a coroutine function reds 3; and any second
reference to the chain — an inline `_stamp_chain()` beside a surviving (even
unreachable) submission, an extra inline call next to the real one, or
`_CAPTURE_EXECUTOR.submit(_stamp_chain)` — reds 4. Submitting
`self._stamp_chain` while the local `def` is never handed to the pool reds the
resolution arm (#14535).

⛔ WHY ARM 4 EXISTS AT ALL (review finding, measured on `/tmp` mutants): arms 1
and 2 asked whether an awaited submission **of that name** exists ANYWHERE, which
is satisfied by a submission on a dead branch or an unreachable path. Three
mutants that put the chain back on the loop therefore stayed GREEN — a leftover
`if … and False: await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)` above an
inline `_stamp_chain()`, the intended submission plus an extra inline call (run
twice, once on the loop), and `_CAPTURE_EXECUTOR.submit(_stamp_chain)` beside the
intended submission. Arm 4 closes that: it grades every REFERENCE to the chain,
not the existence of some submission.

⛔ THE ARMS ARE ASSERTED IN THAT ORDER, and the order is load-bearing. Property 3
is checked AFTER the submission and await arms — not first, and deliberately not
last (the mention count, the stray-reference and the dead-guard arms follow it) —
because the PRE-#13722 chain lives in `_report_capture`, a
nested `async def`, so a plain revert satisfies "the owner is an `async def`" and
a 3-check written first reds THERE — reporting "the chain silently does NOT run"
about a shape where it runs, inline on the loop, which is the 53 s wedge. The
submission arm must speak first for a revert; the `async def` arm must only speak
once submission and await hold (an `async def` that IS submitted and awaited still
reaches it, so nothing is lost by the reorder).

WHAT IT DELIBERATELY DOES NOT PIN. The number of round trips per record. That
number is a property of `record_projection.replay`'s plan and is measured (not
asserted) by `tests/test_9558_record_write_cost.py`'s prologue assertion and by
#13722's own before/after figures in the PR; #13722 item 2 (batching the plan's
per-record statements) would move it, and this file must not red when it does.
"""

from __future__ import annotations

import ast
import operator
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest

HOSTED_API = Path(__file__).resolve().parent.parent / "tortoise" / "hosted_api.py"

#: The stamp door the chain calls (imported at module scope by `hosted_api`).
_STAMP_DOOR = "_stamp_capture_provenance"

#: The binary comparison operators a literal `Compare` can carry, as Python
#: functions — so `1 < 0` is decided by EVALUATION rather than by shape.
_COMPARE_OP = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}

#: Zero-argument builtin constructors whose result is always EMPTY (falsy).
_EMPTY_CONSTRUCTORS = frozenset({
    "set", "frozenset", "dict", "list", "tuple", "str", "bytes", "int",
    "float", "complex", "bool",
})

#: `ast.FormattedValue.conversion` → the function the interpreter applies for it
#: (`-1` is "no conversion", and is absent from this map on purpose).
_FSTRING_CONVERSIONS: dict[int, Callable[[str], str]] = {
    ord("s"): str,
    ord("r"): repr,
    ord("a"): ascii,
}

#: The off-loop submission helper and the pool it must be given.
_OFF_LOOP = "_run_off_loop"
_OFF_LOOP_POOL = "_CAPTURE_EXECUTOR"


def _module() -> ast.Module:
    return ast.parse(HOSTED_API.read_text(encoding="utf-8"))


def _enclosing_functions(tree: ast.Module, target: ast.AST) -> list[str]:
    """The names of the functions enclosing ``target``, OUTERMOST first.

    ⛔ THE DOCSTRING USED TO SAY "innermost first", which is the inverse of what
    this returns (review cycle 12, P2, measured): ``walk`` appends a function's
    name as it DESCENDS, so the list grows outside-in and ``<target>`` is appended
    last — `['_capture_session_impl', '_report_capture', '_stamp_chain',
    '<target>']`. The submission arm keys on ``chain[-2]``, i.e. on this being
    outermost-first, so a reader trusting the old line would invert the invariant
    the assertion rests on. ``hosted_api.py``'s own comment states the same
    convention as "innermost LAST"; this docstring now agrees with it.
    """

    chain: list[str] = []

    def walk(node: ast.AST) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                chain.append(child.name)
                if walk(child):
                    return True
                chain.pop()
            else:
                if child is target:
                    chain.append("<target>")
                    return True
                if walk(child):
                    return True
        return False

    walk(tree)
    return chain


def _stamp_calls(tree: ast.Module) -> list[ast.Call]:
    """Every `_stamp_capture_provenance(...)` call in the WHOLE module.

    ⛔ THE CALL SHAPE IS RESOLVED THE SAME WAY EVERY OTHER ARM RESOLVES IT — all of
    them through `_callable_name`, which `_off_loop_submissions` now asks too (it
    used to hand-roll the same two shapes, and this docstring's first cut said it
    already asked). This walk matched `ast.Name` only, while an ATTRIBUTE is
    accepted elsewhere — so a second run of the stamp door spelled
    `hosted_api._stamp_capture_provenance(…)`, or `module._stamp_capture_provenance`
    after a rename-the-import, fell out of the graded population and this pin stayed
    GREEN with that call's record writes back on the event loop (measured on a
    `/tmp` copy of `hosted_api.py`: GREEN before this change, RED after). A
    `getattr`-built callee stays outside a static walk, as the header declares.
    """
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _callable_name(node.func) == _STAMP_DOOR
    ]


def _door_references_outside_call_position(
    tree: ast.Module,
) -> dict[int, str]:
    """`line -> node type` for every `_STAMP_DOOR` reference the call resolver did NOT grade.

    ⛔ A DOOR REACHED BY A SPELLING THE CALL WALK CANNOT RESOLVE IS STILL THE DOOR,
    and this is the ONE place that decides it. `_stamp_calls` resolves a call the
    same way every other arm in this file resolves a callable — through
    `_callable_name`, i.e. a bare `name` OR an `obj.name` attribute — so the door
    may appear as the `func` of a call in EITHER spelling; every other reference
    to it (bound to a variable, passed as an argument, read as `.__call__`) is a
    second way to reach the door that no arm above can follow and reds.

    ⛔ LIFTED OUT OF THE TEST SO IT CAN BE MEASURED (the widening of
    `_stamp_calls` to attributes was pinned by NOTHING). `c3955990` made this walk
    resolve `hosted_api._stamp_capture_provenance(…)` as well as a bare name —
    closing a real fail-open, since `_off_loop_submissions` already accepted an
    attribute — but the only population it ran over was the real `hosted_api.py`,
    which is ALL bare-name call positions. Nothing in the suite could tell the two
    cuts apart: reverting to the pre-`c3955990` `isinstance(node.func, ast.Name)`
    left `84 passed`, i.e. the next lane could silently re-open it.
    `test_the_door_arm_grades_every_spelling_the_call_resolver_accepts` is the
    population the shipped module cannot supply.
    """
    door_call_nodes = {id(node.func) for node in _stamp_calls(tree)}
    return {
        node.lineno: type(node).__name__
        for node in ast.walk(tree)
        if _refers_to(node, _STAMP_DOOR) and id(node) not in door_call_nodes
    }


def _off_loop_submissions(
    tree: ast.Module,
) -> list[tuple[int, str | None, str | None, bool]]:
    """Every `_run_off_loop(...)` in the module: (line, pool, fn, awaited).

    ⛔ THE CALLEE IS A BARE NAME, and that is DECLARED because this is ONE OF TWO
    sites where the `_run_off_loop` callee stays `ast.Name`-only (this one, and
    `_submitted_names`, whose population feeds the dead-guard arm): the door
    population and the `fn` ARGUMENT both go through `_callable_name`, which
    accepts `obj.name` as well,
    but an attribute-spelled CALLEE (`hosted_api._run_off_loop(…)`) is outside
    this population. Declared rather than widened because widening it would let a
    same-named attribute satisfy "the owner is submitted" for a local `def` that
    is never handed to the pool — the #14535 fail-open, which
    `_unresolved_submissions` now CLOSES for the `fn` argument by requiring a
    spelling to RESOLVE to a definition; widening the callee would spread that
    exposure to a second site. The direction is the SAFE one (measured): because
    `_submitted_names` cannot see that spelling either, the owner has no visible
    submission and arm 1 REDs, i.e. a false RED on a legal refactor rather than a
    silent pass. `test_the_submission_callee_spelling_is_declared_not_silently_widened`
    pins both halves so widening is a deliberate act here, not a silent one.
    """
    awaited = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
    }
    out: list[tuple[int, str | None, str | None, bool]] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == _OFF_LOOP
        ):
            continue
        args = list(node.args)
        pool = args[0].id if args and isinstance(args[0], ast.Name) else None
        fn = None
        awaited_here = False
        if len(args) > 1:
            # ⛔ THE CALLABLE SPELLING IS ASKED, NOT RE-SPELLED. This expression used
            # to hand-roll `Name`/`Attribute` here while `_callable_name` spelled the
            # same two shapes for the other arms — so a shape added to one side and
            # not the other would have made a legal attribute submission read as
            # `fn=None`, i.e. "never submits to `_run_off_loop`", a false RED on a
            # correct tree. One predicate, asked by every arm.
            fn = _callable_name(args[1])
            awaited_here = id(node) in awaited
        out.append((node.lineno, pool, fn, awaited_here))
    return out


def _callable_name(node: ast.AST) -> str | None:
    """The NAME a reference node spells — a bare `name`, or an `obj.name` — else ``None``.

    ⛔ ONE PREDICATE, ASKED BY BOTH ARMS (review note N1, measured).
    `_submitted_names`' docstring claimed its shapes were "resolved through
    `_refers_to`" while it spelled `(ast.Name, ast.Attribute)` on its own: two
    spellings that agreed by inspection only, so a shape added to one side would
    stop being a reference at all on the other and the grading would go silently
    fail-open. Both arms now resolve through THIS function, and
    `test_the_arms_agree_on_what_a_reference_is` measures the agreement on
    synthetic sources rather than trusting the prose.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _refers_to(node: ast.AST, name: str) -> bool:
    """Does `node` NAME the callable `name` — as a bare name OR as an attribute?

    ⛔ THIS EXISTS SO THE TWO ARMS CANNOT DISAGREE (measured FAIL-OPEN).
    `_off_loop_submissions` resolves its callable argument through
    `_callable_name`, so it accepts an ATTRIBUTE shape — `await
    _run_off_loop(_CAPTURE_EXECUTOR, holder._stamp_chain)` — as a submission, while
    the reference walk below matched `ast.Name` only. The two then disagreed: a
    mutant that moves the chain into a class method, calls `holder._stamp_chain()`
    INLINE and also submits it by attribute satisfied arms 1-3 and produced ZERO
    references, so this pin went GREEN with the chain running on the loop
    (measured: `1 passed`, rc=0). A walk that cannot see a reference the submission
    arm accepts is not a gate.
    """
    return _callable_name(node) == name


def _submitted_names(tree: ast.Module) -> list[ast.Name | ast.Attribute]:
    """The callable nodes that ARE an awaited off-loop submission's second argument.

    i.e. the second positional argument of every awaited
    `_run_off_loop(_CAPTURE_EXECUTOR, <name>)` — a bare name or an attribute whose
    `.attr` is the name (the same shapes `_off_loop_submissions` accepts, resolved
    through `_callable_name` so the two arms cannot drift apart — the sentence here
    used to name `_refers_to`, which this function did not call).
    """
    awaited = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
    }
    out: list[ast.Name | ast.Attribute] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == _OFF_LOOP
            and id(node) in awaited
        ):
            continue
        args = list(node.args)
        if (
            len(args) > 1
            and isinstance(args[0], ast.Name)
            and args[0].id == _OFF_LOOP_POOL
            and _callable_name(args[1]) is not None
        ):
            out.append(args[1])
    return out


def _unresolved_submissions(
    tree: ast.Module, owners: set[str],
) -> dict[int, str]:
    """`line -> spelling` for every submission OF AN OWNER whose callable resolves to NO definition.

    ⛔ A SUBMISSION THAT NAMES NOTHING IS NOT A SUBMISSION (#14535, measured).
    Every other arm agrees on a NAME — `_callable_name` answers the `id` of a bare
    `ast.Name` or the `.attr` of an `ast.Attribute` — so a submission of an
    ATTRIBUTE whose `attr` merely equals the chain's name satisfies arms 1-3 while
    the only real definition is never handed to the pool. Measured on this very
    checker before this arm existed: a module keeping its nested
    `def _stamp_chain` untouched and unreferenced, and submitting

        await _run_off_loop(_CAPTURE_EXECUTOR, self._stamp_chain)

    left the pin GREEN (`1 passed`). At run time the spelling raises at the CALLER's
    own argument evaluation — `hosted_api.py` binds no `self` anywhere at module scope
    and the enclosing functions (`_report_capture` at `:24958`,
    `_capture_session_impl`
    at `:23808`) take none, so `self` is UNBOUND and the raise is a `NameError`; in a
    tree where a module-level `self` DID exist it would be an `AttributeError`. Either
    way it raises BEFORE `_run_off_loop` is entered, on the loop, inside the capture's
    stamp `try:` (`hosted_api.py:25270-25289`) — and BOTH are `Exception`, so the
    mechanism below is the same. ⛔ WHERE IT SURFACES MATTERS, and this file said it
    wrong until a review measured it: the exception is caught by the caller's existing
    `except Exception`, which LOGS `session provenance stamp failed (non-fatal)` and
    appends to `extraction_warnings` — so a warning IS emitted; what is lost is the
    stamping itself (no record, no `PointRevised`, no eventId, no chain). The same
    `except` also carries a raise from INSIDE the worker (that is what the comment at
    `hosted_api.py:25271-25277` states), so the leaf site is the same either way; the
    claim here is only that the chain does not run — never that it fails silently — and
    property 5's claim ("every submission … is REACHABLE") is false about a callable
    that does not exist. `self._stamp_chain` is not a shape the shipped
    module has; it is the shape one typo or one refactor produces, and a gate that
    reads it as "submitted and awaited" is the silent-loss state this file exists
    to refuse.

    So a spelling must RESOLVE before it counts, and the namespace it resolves in
    is the one its SHAPE implies — a name graded in the wrong namespace is exactly
    the false pass above:

    * an `ast.Attribute` (`holder._stamp_chain`) resolves only to a METHOD, and in
      which CLASS depends on the receiver. When the receiver is `self`/`cls` inside a
      class body it must be a method of THE CLASS THAT BODY BELONGS TO — bases are NOT
      walked. ⛔ "SOME class in the file defines that name" is not resolution (review
      finding 4, P2, measured): `self._stamp_chain` submitted from a class that does
      NOT define it was GREEN as long as a SIBLING class happened to define a method by
      that name, while at run time `self` has no such attribute. The module-wide leg is
      kept for every OTHER receiver SPELLING. ⛔ "THE `self`/`cls` LEG IS THE ONE THAT CAN
      BE DECIDED" IS TRUE OF THE CLASS **AND OF THE BINDING** (round-19 finding, P2,
      FIXED in round 20): the leg picks the class by SPELLING and by the INNERMOST
      ENCLOSING CLASS, and round-19 measured that it did not check that the name IS that
      class's own instance parameter — a `self` REBOUND in the method (`self = point`,
      `for self in …`), or a `self`/`cls` that is a parameter of a nested
      `def`/`lambda`/`@staticmethod` inside the class body, resolved against the enclosing
      class and was ACCEPTED while the run raised at the submission's argument evaluation
      (full checker GREEN, run `AttributeError`). `_receiver_is_bound` now walks the
      function path from the class body to the submission and refuses each of those.
      ⛔ EACH CLAUSE NAMES THE ROW THAT REDS IT (so a deletion is never silent):
      `@staticmethod` → (27); a rebinding in a nested function → (28); `self = …` /
      `for self in …` in the METHOD body, order-aware → (29) and (39); a `match` capture →
      (30); `global self` → (31); the parameter must be POSITIONAL → (43) and
      FIRST → (35)/(36);
      annotation-only `self: T` binds nothing → (34); and the collector's other forms
      (`import … as`, `except … as`, `del`, walrus, `match {**rest}`, a nested `def`
      named `self`) → (38). ⛔ `nonlocal self` is NOT a rebinding of the instance — it
      re-binds to the ENCLOSING function's `self`, which IS the instance — so it is not
      collected and row (37) pins it GREEN. The forms that COUNT as a binding are
      therefore `_own_bindings`' set (`Store`/`Del` names, `import` aliases,
      `except … as`, `match` captures, walrus, `global`, nested `def`/`class` names), MINUS
      two deliberate exclusions: a COMPREHENSION target is its own scope (row (32)) and an
      annotation without a value binds nothing (row (34)). The ARITY of the callable is
      still DECLARED, not analysed — see the unbound-class-function paragraph below.
      ⛔ ONE NAMED GAP REMAINS, DECLARED rather than papered over: a `lambda` parameter
      named `self` is not inspected (`fn_info` records function nodes only), so a lambda
      that shadows the receiver is resolved against the class — the property survives today
      only because `await` cannot appear inside a lambda, and it is named here so a future
      reader does not read this leg as total. ⛔ TWO OVER-BLOCKS, BOTH
      DELIBERATE (measured, round 16),
      and the boundary is the class's OWN BODY, not inheritance: (a) `class Impl(Base)`
      submitting `self._stamp_chain` REDs even though the MRO resolves it at run time,
      because bases are not walked; and (b) an attribute supplied some other way —
      assigned in `__init__` (`self._stamp_chain = _build_chain()`), set via `setattr`,
      or provided by `__getattr__` — is not seen either, so it REDs too, although all
      three resolve at run time. Both need analysis this walk does not do
      (multiple-inheritance/dynamic-base and instance-attribute tracking), so the leg
      refuses rather than guesses. Friction on a pin, never a silent pass; do not
      "widen the prose" to cover it, and do not re-derive it as a bug.

      ⛔ AND THE MODULE-WIDE LEG ACCEPTS ONE SHAPE IT CANNOT GRADE, DECLARED rather than
      papered over (round 17, measured): the receiver's TYPE IS NOT INFERRED, so the leg
      is chosen by SPELLING — only a receiver written literally `self`/`cls` gets the
      class-scoped treatment, and everything else (`holder._stamp_chain`,
      `super()._stamp_chain`, `self.member._stamp_chain`) is resolved module-wide. So a
      `super().x` or a `self.member.x` whose name only a SIBLING class defines is
      ACCEPTED here while it raises `AttributeError` at run time. That is a LIMIT of this
      leg — an accepted fail-open, not a claim that the receiver was unknowable — and it
      is declared so a reader does not read "any OTHER receiver resolves against the
      module's classes" as a stronger guarantee than it is.

      ⛔ AND THE LITERAL `self`/`cls` LEG NEVER FALLS BACK TO THAT MODULE-WIDE SET WHEN
      THERE IS NO ENCLOSING CLASS (round-18 finding, P1, measured GREEN before the
      fallback was removed): a module-level `self = Holder()` beside a SIBLING class that
      defines the name resolved through it, while `Holder()` has no such attribute —
      "SOME class in the file defines it" one scope out from finding 4. Deciding it needs
      the receiver's type inferred from a module-level assignment, which is the analysis
      this walk declines everywhere else, so the leg refuses instead. ⛔ AND A METHOD IS A
      DIRECT STATEMENT OF THE CLASS BODY (round-18 finding 2, P3, measured): a `def`
      under `if`/`try` inside a class body REDs — the same conditional-binding boundary
      the module-level leg declares out of scope below, refused for the same reason
      rather than decided by guessing the branch, and pinned as RED by row (24) so
      widening it is deliberate. ⛔ AND A CLASS ATTRIBUTE HOLDING THE CALLABLE IS A
      DIFFERENT SHAPE, NOT THAT ONE (review finding, P2, measured):
      `_stamp_chain = _build()` in a class body is an UNCONDITIONAL statement — there is
      no branch to guess — and it resolves at run time. It is refused because THE WALK
      SEES CLASS-BODY METHODS, NOT ARBITRARY CLASS-BODY BINDINGS (`methods_of_class`
      collects `def`s from a class body's direct statements and nothing else), so it is an
      over-block of the same KIND as the two above — deliberately, not a bug. Pinned RED by
      row (25), as its own row, because row (24) does NOT cover it — measured in TWO
      states, named so the sentence is not read as one: with row (25)
      excised, widening `methods_of_class` to collect class-body `Assign` targets left the
      whole file green (128/128); at this head the same widening reds row (25) and nothing
      else. ⛔ AND AN UNBOUND CLASS FUNCTION IS ACCEPTED MODULE-WIDE (round-18 finding, P3,
      measured): `Holder._stamp_chain`, where `_stamp_chain` is an INSTANCE method,
      resolves here — and the pool does not supply the arguments that would make it
      work. ⛔ THE ARITY IS THE CALLER'S, NOT THE POOL'S (review finding, P2, measured):
      `_run_off_loop(executor, fn, /, *args, **kwargs)` takes arguments as OPTIONAL
      extras, and the SHIPPED submission passes none
      (`await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)` at `hosted_api.py:25277`,
      against `def _stamp_chain() -> None:` at `:25112`). So an unbound instance method
      raises `TypeError` missing `self` AND its parameter; hand the same spelling one
      extra argument and it binds that argument to `self` and raises `TypeError` for the
      next parameter. Either way the chain runs nowhere — the same harm this arm exists to
      refuse, and the arm's own message invites the spelling. Deciding it needs the call's
      ARGUMENTS and the method's arity and binding form, which this leg does not analyse,
      so it is DECLARED rather than guessed. ⛔ AND IT IS NOT ONLY THE MODULE-WIDE LEG
      (round-19, measured): the class-scoped leg accepts the same gap — a `@classmethod`
      handler submitting `cls._stamp_chain` where `_stamp_chain` is an INSTANCE method
      resolves `{}` here, while at run time `cls._stamp_chain` is the plain function and
      the call binds its first argument to `self`, so it raises `TypeError` and the chain
      runs nowhere. Row (26)'s `cls` fixture puts `@classmethod` on BOTH sides and
      therefore never exercises it. ⛔ AND THE `@staticmethod` ESCAPE IS NARROWER THAN IT
      LOOKS (review finding, P2, measured): `Holder._stamp_chain` under `@staticmethod`
      with NO PARAMETERS stays GREEN and is legal; a static method that declares one —
      `@staticmethod def _stamp_chain(point)` — is ALSO reported GREEN here and still raises
      `TypeError` (missing `point`), which is this same declared limit one spelling over,
      not an exempt spelling.
      ⛔ THE BINDING ITSELF IS NO LONGER ONE OF THESE LIMITS (round-20, P2, FIXED):
      `_receiver_is_bound` walks the function path and refuses a `@staticmethod` method
      spelling `self`/`cls`, a method whose first parameter is not the receiver, a
      receiver re-bound in the method body, and a receiver re-bound in a nested function.
      ⛔ THE CLAUSE MAP IS PER-DISJUNCT, AND IT IS MEASURED RATHER THAN CLAIMED (review
      finding, P2): the guard is
      `if is_static or not positional or positional[0] != receiver:` — the names are the
      CODE's, not a paraphrase; an earlier draft of this map spelled them `params`, which
      is not an identifier in the resolver. `is_static` is pinned by row (27) — its
      fixture spells `self` first, so ONLY that disjunct refuses it, and dropping it reds
      (27) alone (1 failed / 127 passed); `positional[0] != receiver` is pinned by row
      (35); the body re-bind and the nested re-bind are rows (29) and (28). ⛔ ONE
      DISJUNCT IS DELIBERATELY NOT PINNED: `not positional` (a method that takes NO
      parameter at all). No row submits from one, so nothing grades it as a clean
      refusal — but it is a LOUD gap, not a silent one: dropping the disjunct makes
      `positional[0]` raise `IndexError: list index out of range` at the guard (measured),
      never a `{}` PASS. The sibling POSITIONAL disjunct IS refused by a row — row (43)'s
      `*, self` fixture has an empty positional list. What remains declared here
      is ARITY only.
    * a bare `ast.Name` resolves only if the name is bound where the submission
      EVALUATES it: at MODULE level (a `def`, a `class`, an import, an assignment —
      in place once the module body has FINISHED, so line order cannot matter
      there), or by a `def` in the SAME lexical scope OR IN AN ENCLOSING FUNCTION
      scope that appears BEFORE the submission. ⛔ THE ORDER RULE APPLIES IN BOTH
      SCOPES (round-11 finding 1, P2, measured): a closure CELL is created with the
      inner function but stays EMPTY until the enclosing `def` statement executes,
      so a submission that evaluates first raises `NameError` at its own argument
      evaluation, in the caller — the
      arm reported PASS over that until the clause was applied to the prefix case
      too. "Reachable at call time regardless of line order" was false and is gone.
      ⛔ A CLASS SCOPE IS NOT ONE OF THOSE (round-7
      finding, measured): a `def` nested inside ANOTHER method binds in that
      METHOD's local scope, and a `def` in a CLASS body binds only in that CLASS's
      namespace — a bare name at a submission elsewhere sees neither, so both are
      `NameError` at the submission site and both RED here. ⛔ "Bound somewhere in
      the file" is not a resolver (review finding 1, P2, measured), and neither is
      "somewhere in the same scope" (finding 3, P3, measured): a `def` textually
      AFTER the submission in the same scope is a local the compiler has already
      claimed, so the earlier reference raises `UnboundLocalError` at the submission's
      argument evaluation, in the caller, and the chain runs nowhere. ⛔ AND THE LEG IS A
      PREFIX, NOT AN EQUALITY (finding 5, P2, measured):
      an enclosing-scope `def` is a closure cell the submission genuinely reaches,
      so refusing it reported "resolves to NO definition" about a real definition —
      a false RED on a legal hoist. ⛔ AND A DECORATED `def` IS NOT ONE OF THE
      DEFINITIONS EITHER SIDE RESOLVES (round-12 finding 1, P2, fail-open, measured
      GREEN before this gate): a decorator replaces the bound VALUE, so `@_kill def
      _stamp_chain(…)` returning `None` (or `@contextlib.contextmanager`) left the
      pool a non-chain callable while the name resolved — at MODULE level (`module_level`)
      and in a NESTED `def` (`def_scopes`) alike. Only `classmethod`/`staticmethod`
      keep the def a plain callable, the same rule the class sets apply; the
      free-function sites are reddened by row (44) and the method one by row (42).

    ⛔ DECLARED OUT OF SCOPE, so the boundary is not re-derived: a `def` under a
    CONDITIONAL in the same scope (`if flag: def _stamp_chain…` before the
    submission) can still be unbound when the branch is not taken, and deciding it
    needs the dataflow this file deliberately avoids. The line rule does not claim
    to cover it.

    ⛔ DECLARED OUT OF SCOPE (round-15 finding 1, P2, measured): WHEN the submission
    first evaluates. The module-level leg is a short-circuit over a set, so it cannot
    see the call site — a module whose body RUNS the submitting function during
    import, before the module-level `def` has executed, resolves GREEN while the run
    raises `NameError` and the chain runs nowhere. Deciding it needs module-body
    reachability analysis, which this walk does not do, and a rule that guessed
    conservatively would RED every tree whose top-level statements simply never
    reach the submission. Named here because `hosted_api.py` does not execute a
    capture during import and the shape is exotic — NOT because it is harmless.

    ⛔ DECLARED FRICTION, in the same direction (round-11 finding 1): a closure
    RETURNED from its enclosing function and called AFTER that function returns,
    with the `def` textually AFTER the submission, genuinely resolves at run time —
    the enclosing body has finished, so the cell is full when the closure runs. The
    line rule cannot see the call site, so it REDs that shape. Friction on a pin
    (the author hoists the `def`), never a silent pass — which is the direction
    this resolver takes everywhere it cannot see, and it is recorded here so the
    over-block is not re-derived as a bug.

    ⛔ THE POPULATION IS THE OWNERS, NOT EVERY CAPTURE-POOL SUBMISSION IN THE
    MODULE (measured on `hosted_api.py` when this arm was first written): the
    module hands other callables to `_CAPTURE_EXECUTOR` (`_write_capture_phase`,
    `_write_session_and_turns`, `sdk._create_event`,
    `sdk._materialize_session_source`, `_link_off_loop`, `build_master_list`,
    `_enrichment_read`) and two of them are ATTRIBUTE submissions whose owners are
    not in this pin's population at all. A module-wide rule therefore reported
    unreachable callables that are none of this pin's business — a gate reding
    about a seam it does not grade. Scoping to `owners` (the functions a stamp
    call lives in) keeps the claim and the measurement the same population.

    An unresolved spelling REDs rather than being ignored, and deliberately not
    dropped the way an unstamped pool send is dropped in
    `test_13722_projection_open_round_trips.py`: there, dropping under-counts a
    metric; here, dropping would leave `submitted` populated by a name no
    definition backs, which is the state this function exists to refuse.
    """
    # ⛔ A DECORATED `def` IS NOT A KNOWN CALLABLE (round-20 finding, P2, measured): the
    # sets below carry NAMES, and a DECORATOR replaces the name's VALUE. `@property` makes
    # `self._stamp_chain` the property's RESULT — not callable at all, and its body runs on
    # the caller's thread during argument evaluation, i.e. the #13722 wedge — while an
    # arbitrary decorator may return a wrapper, a coroutine function, or `None`. Both were
    # measured GREEN here while the run raised `TypeError`/never ran the chain, and neither
    # is one of the declared boundaries: the decorator is STATICALLY VISIBLE, merely unread.
    # Only the two decorators whose effect this walk DOES know keep the def a plain callable,
    # so only they are admitted; everything else is REFUSED — the direction this file takes
    # wherever it cannot see the value, and the same rule the module-level conditional-`def`
    # boundary states.
    # ⛔ AND THE RULE IS ABOUT THE `def` KEYWORD, NOT ABOUT METHODS (round-12 finding 1, P2,
    # FAIL-OPEN — measured GREEN here before this gate covered free functions): the check
    # used to be consulted only in the TWO CLASS SETS, so a decorated MODULE-LEVEL `def` and
    # a decorated `def` NESTED in the submitting function both kept resolving — `@_kill`
    # returning `None`, or `@contextlib.contextmanager`, left the submission GREEN while the
    # pool received `None` / a non-chain callable. Same harm as the method leg, one binding
    # form over, so the SAME gate is applied to `module_level` and to `def_scopes` below.
    # ⛔ THE DECLARED RESIDUAL: a decorated `ClassDef` is still admitted to `module_level`
    # (a class binding is not a callable handed to the pool; method resolution goes through
    # `methods_of_class`, which reads the CLASS BODY), recorded here so it is not re-derived.
    _CALLABLE_PRESERVING_DECORATORS = {"classmethod", "staticmethod"}

    def _is_plain_callable(node: ast.AST) -> bool:
        """True when `node`'s decorators leave the bound name a plain callable.

        Applied to every `def`/`async def` the walk can RESOLVE — class-body methods
        (round 20) and free/nested functions (round 12 finding 1) — because a decorator
        replaces the value in all three places.
        """
        return all(
            isinstance(decorator, ast.Name)
            and decorator.id in _CALLABLE_PRESERVING_DECORATORS
            for decorator in getattr(node, "decorator_list", []))

    class_methods = {
        id(child)
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        for child in node.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _is_plain_callable(child)
    }
    class_attrs = {
        node.name for node in ast.walk(tree) if id(node) in class_methods
    }
    # ⛔ AND WHICH CLASS (review finding 4, P2; keyed on the NODE by note 1, round 5): the
    # module-wide set answers "does some class define it", which is not what `self.x` asks —
    # and a NAME key let two same-named classes collapse, so `self.x` in one `Impl` resolved
    # against another `Impl`'s methods (measured GREEN).
    methods_of_class: dict[int, set[str]] = {
        id(node): {
            child.name for child in node.body
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and _is_plain_callable(child)
        }
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }

    # ── the bare-name namespace, resolved LEXICALLY (review finding 1, P2) ────────────────
    # ONE pass, because the rule needs every def's SCOPE PATH and a per-def walk would be
    # O(nodes x defs) on `hosted_api.py`. `submission_path` is filled for the submission
    # nodes we are about to grade; `def_scopes` holds each def's PARENT scope WITH ITS LINE,
    # because execution order inside one scope decides whether the reference can run at all.
    # "is this name visible at the submission site" asks.
    module_level: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # ⛔ A DECORATED MODULE-LEVEL `def` IS NOT A RESOLUTION (round-12 finding 1, P2,
            # measured GREEN before this gate): the decorator replaces the module binding
            # with its RESULT, so `@_kill def _stamp_chain(…)` leaves the pool a `None`
            # while the name still resolves here. Refused — the same rule the class sets
            # apply, and the same direction as every other value this walk cannot see.
            if _is_plain_callable(stmt):
                module_level.add(stmt.name)
        elif isinstance(stmt, ast.ClassDef):
            # ⛔ `ClassDef` IS HERE DELIBERATELY (round-10 P3-1, corrected in round 11): the
            # leg's contract is "is this name BOUND at module level", not "is it a
            # function", and a module-level `class` is a binding — so a bare-name
            # submission of one resolves, exactly as a `def`'s does. Round-10 recorded that
            # "no row can red it" because it reasoned about a module-level SUBMISSION (whose
            # `await` does not parse); the expressible shape is a submission inside a
            # function, which row (20) uses. All three arms of this leg are reddened now:
            # `def`/`async def` by (19), `from … import` by (14) and the dotted plain
            # `import` by (21), assignments by (18), `class` by (20).
            module_level.add(stmt.name)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            # ⛔ `.add` in a loop, NOT `set.update(…)`: the SDK privatisation sweep
            # (`tools/sdk_privatise.py --check`) counts every untyped `.update(` receiver
            # as a residue, and that count is a RATCHET — a set method spelled `.update(`
            # raises it and reds the `surface-guard` job. The receiver here is a `set`,
            # so the sweep's reading is a false positive, but the ratchet is the gate and
            # "do not add one" is satisfied by not spelling it that way.
            # ⛔ A PLAIN DOTTED `import` BINDS ITS ROOT ONLY (round-12 finding 2, P2,
            # measured with `symtable` on this host): `import pkg._stamp_chain` puts `pkg`
            # in the module namespace and NOTHING ELSE — `_stamp_chain` is not a name, so a
            # bare-name submission of it is a `NameError` at the submission's argument
            # evaluation. Taking the
            # LAST component (`split(".")[-1]`) invented that binding, which is this PR's
            # own fail-open shape one leg over: the NAME matched and the definition was
            # never bound. `from a.b import c` is different and already right — it binds
            # `c` (with no dot in `alias.name`), so it falls out of the same expression.
            for alias in stmt.names:
                module_level.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.Assign) or (
            isinstance(stmt, ast.AnnAssign) and stmt.value is not None
        ):
            # ⛔ AN ANNOTATION WITHOUT A VALUE BINDS NOTHING (round-13 finding 1, P2,
            # measured): `x: T` performs no assignment (PEP 526 — `exec("x: T")` leaves an
            # EMPTY namespace), so counting it INVENTED a module-level binding, exactly the
            # defect `split(".")[-1]` was one arm above. It REACHED a full PASS through the
            # `self`/`cls` leg WHILE that leg read `receiver.id in module_level` (the fallback
            # round 18 removed — see the leg's own note below): an annotation-only `self`
            # beside a class that DOES define the method resolved, over a `NameError`. ⛔ THAT
            # ROUTE IS GONE, so do not read this as describing the present — but do not credit
            # its removal for red-ing THIS shape either: it is RED for the ROUND-13 reason
            # below, not the round-18 one, and it stays RED with the fallback restored
            # (measured `{8: 'self._stamp_chain'}` in BOTH states), because an annotation-only
            # `self` is absent from `module_level` under either leg. What the round-18 refusal
            # reds is the BOUND `self = Holder()` shape — row (23). What pins the
            # annotation-only half today is row (22)'s bare-name leg (`name in
            # module_level`), which is unaffected.
            for target in (
                stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            ):
                if isinstance(target, ast.Name):
                    module_level.add(target.id)

    wanted = {id(node) for node in _submitted_names(tree)}
    # ⛔ A `self`/`cls` RECEIVER MUST BE BOUND TO THE INSTANCE, NOT MERELY SPELLED (round-20
    # finding, P2, measured GREEN before this check). The class-scoped leg used to ask only
    # "does the enclosing class define a method by that name", so a submission whose `self`
    # is NOT the instance passed: a `@staticmethod` handler spelling `self` (a `NameError`),
    # or a nested function that REBINDS `self` as its own parameter (`AttributeError`). Both
    # ran nowhere while the pin reported PASS — the harm this arm exists to refuse, one
    # nesting level in. So every function on the path from the class body to the submission
    # is inspected: the METHOD must take the receiver as its first parameter and not be a
    # `@staticmethod`, and no function nested between it and the submission may bind that
    # name at all. Everything here REFUSES on doubt — a rebound receiver is friction on a
    # pin, a false GREEN is the state the file exists to refuse.
    def _positional_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
        """The POSITIONAL parameters, in order — the only ones `self`/`cls` can be.

        ⛔ NOT THE FULL PARAMETER LIST (round-22 finding, P2, measured): folding
        `kwonlyargs`/`vararg`/`kwarg` into the same list let `async def handler(**self)` and
        `async def handler(*, self, point)` satisfy "the receiver is the first parameter"
        while at run time `self` is a `dict` (or a keyword) — a false GREEN, the direction
        this file exists to refuse.
        """
        a = fn.args
        return [p.arg for p in (*a.posonlyargs, *a.args)]

    def _own_bindings(
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> dict[str, list[int]]:
        """`name -> lines` bound in THIS function's own scope — nested scopes/comprehensions out.

        ⛔ THE COLLECTOR IS THE LIMIT OF WHAT `_receiver_is_bound` CAN SEE, so every form
        Python gives a name is loaded here: `Store`/`Del` names, `import` aliases,
        `except … as`, `match … as` (a `MatchAs`/`MatchStar`/`MatchMapping` capture is a
        STRING, not a `Store` Name — round-21 finding, P2, measured: `case _ as self:`
        re-bound the receiver while the arm stayed GREEN), and a `global` declaration (it
        does not bind, but it moves the name OFF this scope's instance — round-21 finding,
        P3, measured). ⛔ `nonlocal` IS NOT COLLECTED (round-22 finding, P3, measured): it
        re-binds to the ENCLOSING function's `self`, which is the instance, so treating it
        like `global` refused legal code. ⛔ A COMPREHENSION IS ITS OWN SCOPE and its target
        is NOT a binding here (round-21 finding, P3, measured: `[self for self in points]`
        in a method left the method's `self` untouched); a walrus inside one DOES bind out
        here, so its target is collected anyway. ⛔ AN ANNOTATION WITH NO VALUE BINDS
        NOTHING (round-22 finding, P2, measured — the same PEP 526 rule the module-level
        leg already applies at row (22)): `self: T` performs no assignment, so collecting
        its `Store`-shaped target refused an idiomatic legal method. ⛔ THE LINES ARE KEPT
        because the METHOD's own rebinding is ORDER-SENSITIVE (round-22 finding, P3): a
        `self = …` AFTER the submission runs later and resolves at run time, so it must not
        refuse (see `_receiver_is_bound`); a nested function's binding is not order-bounded
        and is refused on any line.
        """
        found: dict[str, list[int]] = {}

        def add(name: str, line: int) -> None:
            found.setdefault(name, []).append(line)

        def visit(node: ast.AST, in_comprehension: bool = False) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.Lambda):
                    # ⛔ A LAMBDA IS ITS OWN SCOPE (round-23 finding, P3, measured): a
                    # walrus inside it binds the LAMBDA's scope, so attributing that to the
                    # method refused a legal submission — an undeclared over-block.
                    continue
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
                ):
                    add(child.name, child.lineno)  # a binding HERE; its body is elsewhere
                    continue
                if isinstance(
                    child,
                    (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
                ):
                    visit(child, True)
                    continue
                if isinstance(child, ast.AnnAssign) and child.value is None:
                    visit(child.annotation, in_comprehension)
                    continue  # `self: T` binds nothing (PEP 526)
                if isinstance(child, ast.NamedExpr) and isinstance(
                    child.target, ast.Name,
                ):
                    add(child.target.id, child.lineno)  # binds in the ENCLOSING scope
                elif isinstance(child, ast.Name) and isinstance(
                    child.ctx, (ast.Store, ast.Del),
                ) and not in_comprehension:
                    add(child.id, child.lineno)
                elif isinstance(child, ast.alias):
                    add(child.asname or child.name.split(".")[0], child.lineno or 0)
                elif isinstance(child, ast.ExceptHandler) and child.name:
                    add(child.name, child.lineno)
                elif isinstance(child, ast.Global):
                    # ⛔ `.add`-in-a-loop, never `.update(…)`, keeps the SDK privatisation
                    # sweep (`tools/sdk_privatise.py --check`) from counting a residue — the
                    # same ratchet the `module_level` import arm is written around.
                    for nm in child.names:
                        add(nm, child.lineno)
                elif isinstance(child, (ast.MatchAs, ast.MatchStar)) and child.name:
                    add(child.name, child.lineno)
                elif isinstance(child, ast.MatchMapping) and child.rest:
                    add(child.rest, child.lineno)
                visit(child, in_comprehension)

        visit(fn)
        return found

    def _is_static(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return any(
            (ast.unparse(d).split(".")[-1] == "staticmethod") for d in fn.decorator_list
        )

    fn_info: dict[
        int, tuple[list[str], dict[str, list[int]], bool]
    ] = {}

    def _receiver_is_bound(
        path_ids: tuple[int, ...], receiver: str, owner_class: int | None,
        submission_line: int,
    ) -> bool:
        """Is `receiver` the INSTANCE of `owner_class` at this submission?

        ⛔ THE METHOD IS THE FUNCTION DIRECTLY AFTER THE INNERMOST ENCLOSING CLASS, NOT THE
        OUTERMOST FUNCTION ON THE PATH (round-21 finding, P2, measured as a false RED): a
        class nested inside a factory function — `def make_impl(): class Impl: def
        handler(self): …` — carries the factory FIRST on its path, and reading `fns[0]`
        graded the FACTORY's first parameter, so an ordinary legal tree was refused with
        "resolves to NO definition" (the defect row (8) exists to refuse).
        ⛔ AND THE RULE IS ORDER-INSENSITIVE ON PURPOSE (round-23 finding, P2, measured
        GREEN in a LOOP): straight-line order made `await …; self = point` legal, but the
        same two statements inside a `for`/`while` body re-bind the receiver and the SECOND
        iteration submits a non-instance — the full checker returned silently while `exec`
        raised `AttributeError` at the submission's own argument evaluation. So ANY
        rebinding of the receiver in the method refuses, wherever it sits: the later-
        rebinding shape is declared FRICTION (rename it or hoist it out of the method),
        which is the direction this file takes wherever it cannot see, and never a silent
        pass. Row (39) pins that friction; moving the rule back to a line comparison reopens
        the loop false GREEN and reds row (39).
        """
        if owner_class is None or owner_class not in path_ids:
            return False
        after_class = path_ids[path_ids.index(owner_class) + 1:]
        method_ids = [f for f in after_class if f in fn_info]
        if not method_ids:
            return False
        method = method_ids[0]
        positional, body_bindings, is_static = fn_info[method]
        if is_static or not positional or positional[0] != receiver:
            return False
        if receiver in body_bindings:
            return False
        for inner in method_ids[1:]:
            inner_positional, inner_body, _ = fn_info[inner]
            if receiver in inner_positional or receiver in inner_body:
                return False
        return True
    # ⛔ THE NESTING PATH IS ORDERED AND NODE-KEYED (round-6 finding F1, P2, measured). A
    # path of NAMES cannot express "this def is in ANOTHER class' method of the same name":
    # `A.handler` and `B.handler` collapse to `('handler',)` and a cross-class `NameError`
    # reads GREEN. Node ids are unique per definition, so a prefix test over them is exact.
    # The path interleaves functions and classes in nesting order, which is what lets a def
    # nested in a METHOD (a method local) resolve while a def in a CLASS BODY does not.
    submission_path: dict[int, tuple[int, ...]] = {}
    submission_class: dict[int, int | None] = {}
    def_scopes: dict[
        str, set[tuple[tuple[int, ...], int, bool]]
    ] = {}

    def walk(node: ast.AST, path: tuple[int, ...], cls_id: int | None,
             in_class_body: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if id(child) in wanted:
                    submission_path[id(child)] = path
                    submission_class[id(child)] = cls_id
                # ⛔ `_own_bindings` NEVER COLLECTS A PARAMETER (an `ast.arg` is not a
                # `Store` Name), so the recorded positional list is not "params minus
                # bindings": subtracting them erased exactly the REBINDING the set exists
                # to catch — `self = point` inside the method was subtracted back out as if
                # it were the parameter (measured in review).
                fn_info[id(child)] = (
                    _positional_names(child),
                    _own_bindings(child),
                    _is_static(child),
                )
                # ⛔ AND A DECORATED `def` IS NOT ONE OF THE DEFINITIONS THIS LEG
                # RESOLVES (round-12 finding 1, P2, measured GREEN for a decorated
                # module-level def and for one nested in the submitting function). The
                # name is still RECORDED elsewhere (`fn_info`, `submission_path`) so the
                # receiver leg grades it; what is withheld is the resolution claim.
                if _is_plain_callable(child):
                    def_scopes.setdefault(child.name, set()).add(
                        (path, child.lineno, in_class_body))
                walk(child, (*path, id(child)), cls_id, False)
            elif isinstance(child, ast.ClassDef):
                if id(child) in wanted:
                    submission_path[id(child)] = path
                    submission_class[id(child)] = cls_id
                walk(child, (*path, id(child)), id(child), True)
            else:
                if id(child) in wanted:
                    submission_path[id(child)] = path
                    submission_class[id(child)] = cls_id
                walk(child, path, cls_id, in_class_body)

    walk(tree, (), None, False)

    unresolved: dict[int, str] = {}
    for node in _submitted_names(tree):
        name = _callable_name(node)
        if name is None or name not in owners:
            # ⛔ NOT DEAD, AND NOT A "CANNOT HAPPEN" (review finding 2, P3): the shipped
            # module submits NON-OWNER callables through this same spelling
            # (`_write_capture_phase`, `_link_off_loop`, `_enrichment_read`), so this
            # `continue` EXECUTES on `hosted_api.py` — that is the population scoping the
            # paragraph above states, not an unreachable branch.
            continue
        if isinstance(node, ast.Attribute):
            receiver = node.value
            selfish = (isinstance(receiver, ast.Name)
                       and receiver.id in {"self", "cls"})
            if selfish:
                # ⛔ A `self`/`cls` RECEIVER IS DECIDED BY ITS OWN CLASS, and by nothing at
                # all when there is no enclosing class (round-5 finding F2, P2, measured):
                # `self._stamp_chain` in a MODULE-LEVEL function with a class elsewhere in
                # the file defining that name was GREEN — the module-wide rule this PR calls
                # "not resolution", and the shape the PR's OWN measured mutant has
                # (`_capture_session_impl` has no class path). With no enclosing class there
                # is nothing here that can decide the receiver's type (the module-level
                # `self = Holder()` binding is not type-inferred — see directly below).
                owner_class = submission_class.get(id(node))
                # ⛔ WITH NO ENCLOSING CLASS THE LEG REFUSES; IT DOES NOT FALL BACK TO THE
                # MODULE-WIDE SET (round-18 finding, P1, measured). The fallback used to be
                # `receiver.id in module_level and name in class_attrs` — which is the very
                # "SOME class in the file defines that name" rule finding 4 rejected one leg
                # up: with `self = Holder()` at module scope and a SIBLING class defining
                # `_stamp_chain`, `Holder` has no such attribute, so the submission raised
                # `AttributeError` at the caller's argument evaluation while the pin stayed
                # GREEN (`_unresolved_submissions` → `{}`, measured). Round-6 closed only the
                # case no class defines the name, which is why that decoy has to be a SECOND
                # class. Deciding it properly means inferring the receiver's type from a
                # module-level assignment, and that is exactly the receiver-type analysis this
                # walk declines for every non-`self` receiver (`holder._stamp_chain` is graded
                # module-wide by row (2)), so the leg refuses the way it refuses an inherited
                # method: friction on a pin, never a silent pass.
                resolves = (owner_class is not None
                            and name in methods_of_class.get(owner_class, set())
                            # ⛔ AND THE RECEIVER IS ACTUALLY BOUND (round-20, P2): a
                            # method defining the name is not enough — a `@staticmethod`
                            # handler spelling `self`, or a nested function rebinding it,
                            # leaves the receiver unbound and the submission raising at its
                            # own argument evaluation.
                            and _receiver_is_bound(
                                submission_path.get(id(node), ()), receiver.id,
                                owner_class, node.lineno))
            else:
                # A receiver whose type is not statically known (`holder`, `sdk`): the
                # module-wide set is all this walk has, and that is what keeps row (2) GREEN.
                resolves = name in class_attrs
        else:
            sub_path = submission_path.get(id(node))
            # ⛔ A CLASS BODY IS NOT A CLOSURE SCOPE (round-5 F1) AND A METHOD LOCAL IS ONE
            # (round-6 F1, P2, measured): the def's own `in_class_body` flag refuses the
            # former, and the ordered, node-keyed path prefix admits the latter without
            # letting `A.handler`'s def resolve `B.handler`'s submission.
            # ⛔ THE ORDER CLAUSE APPLIES TO THE ENCLOSING-SCOPE CASE TOO (round-11
            # finding 1, P2, measured): it used to be gated on `sub_path == path`, so a `def`
            # in an ENCLOSING function was accepted regardless of line order — and the
            # closure cell is EMPTY until that `def` statement runs, so
            # `run(inner)` above the `def` raised `NameError` at the submission's argument
            # evaluation while the
            # arm stayed silent (the same silent-loss state as row (6), one scope out).
            # `module_level` still short-circuits, because a module-level binding is in
            # place once the MODULE BODY has finished — that is row (19), and it assumes
            # the submission first evaluates after that point (a module that runs the
            # submitter during import is a declared gap, not a covered shape).
            resolves = name in module_level or any(
                not in_class_body and sub_path is not None
                and sub_path[:len(path)] == path
                and line < node.lineno
                for (path, line, in_class_body) in def_scopes.get(name, set()))
        if not resolves:
            unresolved[node.lineno] = ast.unparse(node)
    return unresolved


def _off_loop_references(tree: ast.Module, name: str) -> list[tuple[int, bool]]:
    """Every REFERENCE to `name` in the module: (line, is_the_submitted_one).

    ⛔ The legal reference is the second positional argument of an awaited
    `_run_off_loop(_CAPTURE_EXECUTOR, name)` — a bare name OR an attribute that
    resolves to it (see `_refers_to`) — and nothing else.
    `name(…)` is an inline run on the caller's thread; `_CAPTURE_EXECUTOR.submit(
    name)` is the same fire-and-forget defect under another helper (it skips
    `_run_off_loop`'s `confine_context` snapshot and is never awaited). Both are
    the #13722 wedge regardless of how many submissions also exist elsewhere in
    the module, so this grades EVERY reference rather than only calls.
    """
    submitted = {id(node) for node in _submitted_names(tree)}
    return sorted(
        (node.lineno, id(node) in submitted)
        for node in ast.walk(tree)
        if _refers_to(node, name)
    )


def _string_value(node: ast.AST) -> str | None:
    """The string a CONSTANT-FOLDABLE expression evaluates to, or ``None``.

    ⛔ SPLITTING THE LITERAL IS STILL SPELLING IT (review finding, P2, measured).
    The string arm below started as an exact `ast.Constant` compare, and the name
    assembled from fragments — `locals()["_stamp_" + "chain"]()`,
    `eval(f"{'_stamp'}{'_chain'}")()` — contains a literal equal to NO whole owner,
    so it stayed invisible to both this arm and the reference walk and the chain
    ran inline on the loop with the pin GREEN (measured on `/tmp` copies: `1
    passed` for each of five spellings). Folding what the interpreter would fold
    closes the whole family: `+` of string constants, and f-strings whose parts are
    themselves literal. Anything it cannot fold returns ``None``.

    ⛔ WHAT IS GRADED, AND WHAT IS NOT — stated because two earlier drafts of this
    paragraph claimed more than the code does. MEASURED on `/tmp` copies, all of
    them spliced beside the legal submission and grep-proven applied:

      RED (every spelling this pass can constant-fold) — the whole literal, `+` of
      literals, and a literal-part f-string:
        locals().get("_stamp_chain")()
        locals()["_stamp_" + "chain"]()
        eval(f"{'_stamp'}{'_chain'}")()
        eval(f"{chr(95)}_stamp_chain")()   # the whole literal survives inside

      GREEN (no arm sees it; do not read this as coverage) — any composition by an
      operator or call this pass does not fold, or any run-time-computed part:
        eval("%s%s" % ("_stamp", "_chain"))()
        eval("".join(["_stamp", "_chain"]))()
        eval("_stamp{}".format("_chain"))()
        eval("_stamp" + chr(95) + "chain")()

    So the boundary is "everything `_string_value` folds reds", NOT "every static
    spelling reds" — Python has unbounded ways to assemble a string, and a static
    pass cannot enumerate them. Closing the class properly needs a RUN-TIME guard
    (the chain must never execute on the loop thread), which is a different
    mechanism — filed as #14528 rather than claimed here.
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_value(node.left)
        right = _string_value(node.right)
        if left is None or right is None:
            return None
        return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue) and value.format_spec is None:
                inner = _string_value(value.value)
                if inner is None:
                    return None
                # ⛔ APPLY THE CONVERSION, DO NOT IGNORE IT (review note N2,
                # measured). `!r`/`!s`/`!a` run at RUNTIME, so folding the raw inner
                # value is wrong in BOTH directions: `f"{'_stamp_chain'!r}"`
                # evaluates to `"'_stamp_chain'"` — WITH quotes, so it does not name
                # the chain — while `f"{'_stamp_chain'!s}"` evaluates to the name
                # itself and does. Ignoring `conversion` reported RED on the first
                # (an over-block) and GREEN on the second (a fail-open of the arm
                # that exists to close fail-opens). `str`/`repr`/`ascii` are exactly
                # what the interpreter applies, computed here on the folded constant,
                # so the comparison is against the string the module actually holds.
                convert = _FSTRING_CONVERSIONS.get(value.conversion)
                parts.append(inner if convert is None else convert(inner))
            else:
                return None
        return "".join(parts)
    return None


def _identical_literals(left: object, right: object) -> bool | None:
    """Is `left is right` decided by the PROGRAM — and if so, which way?

    ⛔ `ast.literal_eval` hands back the AST's own `Constant` objects, so asking
    `left is right` of THEM measures the AST's object graph, not the program:
    `'ab' is 'ab'` is False of those objects while CPython shares one
    `LOAD_CONST` slot and RUNS the body — the false RED this arm was fixed for
    (review P2, measured).

    Decided, because no interning accident can change the answer:
      * either operand is a singleton (`None`/`True`/`False`) — their identity is
        the program's, so `None is None` is True and `None is not None` is False;
      * the operands CANNOT be the same object — their types differ (`0.0 is 0`)
        or their values differ (`1 is 2`, `(1, 2) is (1, 3)`). Identity implies
        equality, so `is` there is ALWAYS False and `is not` ALWAYS True, which
        is the "always false" criterion this file grades by. ⛔ Grading these
        `None` is a FAIL-OPEN, not caution: the pre-fix code reddened them
        correctly and a bare singleton test un-graded them (measured: `if 1 is
        2:` around the only submission → GREEN).

    Undecided (`None`): two EQUAL non-singleton literals — `'ab' is 'ab'`,
    `(1, 2) is (1, 2)`, `() is ()`. CPython merges equal constants into one code
    object so those bodies usually RUN, but the language does not require it (3.8
    emits a `SyntaxWarning` for `is` on literals for exactly this reason).
    ⛔ NOT CLOSED, and declared here so the arm is not over-read: `'ab' is not
    'ab'` is DEAD in CPython and stays GREEN, because grading it False would red a
    body that runs wherever the constants are not merged.
    """
    if left is None or left is True or left is False:
        return right is left
    if right is None or right is True or right is False:
        return False
    if type(left) is not type(right):
        return False
    # `==` is reflexive for every literal `ast.literal_eval` can build (it cannot
    # produce a NaN — `float("nan")` is a Call, not a literal), so "unequal ⇒ not
    # one object" is sound here; the reflexivity guard keeps that honest rather
    # than assumed.
    if left != left or right != right:  # pragma: no cover - unreachable for literals
        return None
    return None if left == right else False


def _bound_names(tree: ast.Module) -> frozenset[str]:
    """Every name this module BINDS — so a shadowed builtin is never a builtin.

    ⛔ A NAME IS NOT A BUILTIN (review P2, measured): `_literal_truth` answered
    "always false" for a zero-arg call of `list`/`set`/`dict`/… by NAME, so
    `def f(list): if list(): g()` — where the CALLER's `list` decides the guard —
    reported the body dead (measured: `[(3, 'list()')]`), the false-diagnosis
    class this arm exists to remove. The graded module binds none of the eleven
    names today (AST scan: zero), which is precisely why the hole would survive a
    refactor; the bound set is threaded into `_literal_truth` instead of relying on
    that census staying true.

    ⛔ WHAT IS PINNED, AND WHAT IS NOT — the earlier form of this sentence claimed
    "every name this module BINDS" while five of the arms below had no fixture, so
    deleting them stayed GREEN. Pinned by a row each: a parameter, a statement-level
    `Name(Store)`, a nested `def`, an `import … as`, a `match` capture. NOT pinned,
    and graded only in the over-block direction (a false RED, never a false pass):
    `*args`/`**kwargs`/keyword-only parameters, a class name, an `except … as`, a
    `MatchMapping` rest, and PEP-695 type parameters.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                names.add(arg.arg)
            if args.vararg is not None:
                names.add(args.vararg.arg)
            if args.kwarg is not None:
                names.add(args.kwarg.arg)
            if not isinstance(node, ast.Lambda):
                names.add(node.name)
        elif isinstance(node, ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.alias):
            names.add((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            # ⛔ A `match` CAPTURE PATTERN BINDS A NAME WITH NO `ast.Name(Store)`
            # NODE (review P2, measured): `case _ as set:` left `set` unbound, so
            # `if set():` inside that case reported the body dead although the
            # matched value decides it — the same false RED this set exists for.
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
        elif isinstance(node, (ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple)):
            # PEP 695: `def f[set]():` binds `set` in the type-parameter scope.
            names.add(node.name)
    return frozenset(names)


def _literal_truth(
    node: ast.expr, bound: frozenset[str] = frozenset(),
) -> bool | None:
    """The statically decidable truth of a literal-ish expression, or None.

    ⛔ `bound` IS THE MODULE'S BOUND-NAME SET (`_bound_names`), and it exists so a
    NAME is never mistaken for a builtin (review P2, measured): `_literal_truth`
    answered False for a zero-arg call of `list`/`set`/`dict`/… by NAME, so
    `def f(list): if list(): g()` — where the CALLER's `list` decides the guard —
    reported the body dead (measured: `[(3, 'list()')]`), the false-diagnosis class
    this arm exists to remove. The default keeps every direct call (and the unit
    rows) unchanged.

    ⛔ `None` means "not statically decidable" and the caller must NOT read it as a
    polarity. ⛔ AN UNPACK IS NOT "NO ITEM": `{*()}` is empty because the OPERAND is
    empty, `{*{1}}` is NOT empty, and `{*PAYLOAD}` is undecidable — so a starred
    element (and a dict's `**`, whose key is `None`) is decided by recursing on its
    value. Deciding it from the node's shape alone got both directions wrong in
    earlier cuts: `{*()}` read as truthy (so `not {*()}` redded although its body
    runs) and `{*{1}}` read as empty (so `if not {*{1}}:` greened although nothing
    runs there).
    """
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        # ⛔ AN UNPACK CAN MAKE A COLLECTION NON-EMPTY, so `any(not Starred)` is
        # wrong in BOTH directions: `{*{1}}` is non-empty (the operand is), and
        # `{*PAYLOAD}` is not decidable at all. Decide from the operand: any
        # plain element makes it non-empty; otherwise every unpack must be
        # statically EMPTY for the whole collection to be.
        members = [(_literal_truth(e.value, bound) if isinstance(e, ast.Starred) else True)
                   for e in node.elts]
        if any(m is True for m in members):
            return True
        return False if all(m is False for m in members) else None
    if isinstance(node, ast.Dict):
        spreads = [_literal_truth(value, bound)
                   for key, value in zip(node.keys, node.values, strict=True)
                   if key is None]
        if any(key is not None for key in node.keys):
            return True
        if any(s is True for s in spreads):
            return True
        return False if all(s is False for s in spreads) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        operand = _literal_truth(node.operand, bound)
        return None if operand is None else not operand
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        try:
            return bool(ast.literal_eval(node))
        except (ValueError, TypeError, SyntaxError):
            return None
    if isinstance(node, ast.JoinedStr):
        # `f''` has no values and is always the empty string; `f'{x}'` is not
        # decidable without evaluating `x`.
        return False if not node.values else None
    if isinstance(node, ast.Call):
        # ⛔ A ZERO-ARG BUILTIN CONSTRUCTOR IS A LITERAL IN DISGUISE: `if set():`
        # and `if dict():` are always falsy, and they are just as plausible a
        # "disable" as `if {}:` — measured GREEN before this arm existed. Any
        # argument, or any other callee, is undecidable.
        if (
            not node.args and not node.keywords
            and isinstance(node.func, ast.Name)
            and node.func.id in _EMPTY_CONSTRUCTORS
            and node.func.id not in bound
        ):
            return False
        return None
    if isinstance(node, ast.Compare):
        # A comparison of LITERALS is decided at all heads (`1 < 0` is never true),
        # even though CPython does not fold it — the criterion is "always false",
        # not "folded". `ast.literal_eval` alone does NOT accept a `Compare`, so the
        # operands are evaluated here and the chain applied explicitly; a chained
        # comparison (`0 < x < 1`) is evaluated pairwise, as Python does.
        try:
            left = ast.literal_eval(node.left)
            rights = [ast.literal_eval(c) for c in node.comparators]
        except (ValueError, TypeError, SyntaxError):
            return None
        operators = [type(op) for op in node.ops]
        comparators = [_COMPARE_OP.get(kind) for kind in operators]
        if any(fn is None for fn in comparators):
            return None
        # ⛔ `is` IS NOT DECIDED BY VALUE — see `_identical_literals` for the
        # criterion and for the two directions it has been wrong in: grading
        # equal literals from `literal_eval`'s objects false-REDded a body that
        # runs, and grading only singletons un-graded `1 is 2`, which is always
        # dead (review P2, measured both ways).
        answer = True
        for fn, kind, right in zip(comparators, operators, rights, strict=True):
            if kind is ast.Is or kind is ast.IsNot:
                identical = _identical_literals(left, right)
                if identical is None:
                    return None
                holds = identical if kind is ast.Is else not identical
            else:
                try:
                    holds = bool(fn(left, right))  # type: ignore[misc]
                except TypeError:
                    return None
            if not holds:
                answer = False
                break
            left = right
        return answer
    if isinstance(node, ast.IfExp):
        behaviour = _literal_truth(node.test, bound)
        if behaviour is not None:
            return _literal_truth(node.body if behaviour else node.orelse, bound)
        # Both branches deciding the SAME polarity decide the expression, whatever
        # the test is: `X if PAYLOAD else Y` with X and Y both false is always false.
        body, orelse = _literal_truth(node.body, bound), _literal_truth(node.orelse, bound)
        return body if body is not None and body == orelse else None
    if isinstance(node, ast.BoolOp):
        values = [_literal_truth(v, bound) for v in node.values]
        if isinstance(node.op, ast.And):
            if any(v is False for v in values):
                return False
            return True if all(v is True for v in values) else None
        if any(v is True for v in values):
            return True
        return False if all(v is False for v in values) else None
    return None


def _statically_false(
    test: ast.expr, bound: frozenset[str] = frozenset(),
) -> bool:
    """True when ``test`` is ALWAYS false — the body can never run.

    ⛔ THE CRITERION IS "always false", NOT "CPython constant-folds it". A fixer
    disables a leg by making the guard false, and `[]`/`{}`/`{*()}` are just as
    dead as `False` even though CPython evaluates them at run time. It DOES fold
    more than a bare constant (`-0.0`, `not True`, `True and False`), so "folded"
    is not the criterion either — the empty COLLECTION literals are what survive
    to run time, and grading them is what makes the arm catch the disable a fixer
    actually writes. `_literal_truth` is the one place that decides, so `not X`
    and `X` cannot disagree.
    """
    return _literal_truth(test, bound) is False


def _dead_guards(tree: ast.Module, target: ast.AST) -> list[tuple[int, str]]:
    """`(line, source)` of every enclosing guard that is ALWAYS FALSE.

    ⛔ THE CRITERION IS "always false", NOT "CPython folds it away" (the header
    states why), and the shapes graded are the GUARDS a submission can sit under:
    an `if`/`while` test, an `if`-expression's test, a `match` case's `if` guard,
    a `for`/`async for` iterable, a comprehension's generator iterables and
    `if` clauses, and the `else` branch of an always-TRUE `if`/`if`-expression
    (graded through the NEGATED test). The polarity comes from `_literal_truth` and
    nowhere else.

    ⛔ THAT LIST IS THE WHOLE CLAIM, and it is enumerated rather than summarised
    (review P2 at `343e7ce1`, measured): this docstring used to say "every shape a
    submission can hide under" while `for _ in (): await _run_off_loop(…)` — the
    exact silent-loss state the arm exists for, in loop form — stayed GREEN. A
    claim of coverage the walk does not have is the defect class this PR removes,
    so what is graded is listed, and what is NOT graded is declared: control flow
    that is not a guard expression (a `return`/`raise` before the submission, a
    `break`/`continue`, an `assert False`) is #14528's run-time guard, not this
    arm's, and anything `_literal_truth` answers `None` for is ungraded by
    construction.

    ⛔ `orelse` is NOT descended with the guard pushed: the else-branch of a
    statically-false `if` is exactly the branch that RUNS, and a `for` whose
    iterable is empty still runs its `else` (the else runs when the loop completes
    without `break`), so a submission in either is live and must not be reported.
    ⛔ THE ONE EXCEPTION IS THE FLIPPED POLARITY, and it is why the enumeration
    above lists it: when the test is statically TRUE the `else` IS the dead branch,
    so it is descended — under the NEGATED test, so one predicate decides both
    directions (`if True: … else: await …` reds; pinned by a row).
    """
    dead: list[tuple[int, str]] = []
    bound = _bound_names(tree)

    def walk(node: ast.AST, guards: list[tuple[int, ast.expr]]) -> None:
        if isinstance(node, ast.Match):
            # ⛔ A `case _ if False:` GUARD IS A DISABLE TOO (Python 3.12 shape, and
            # measured: the body's submission is never reached while the pin stayed
            # green). Each case's guard applies to that case's body only.
            walk(node.subject, guards)
            for case in node.cases:
                case_guards = guards
                if case.guard is not None:
                    walk(case.guard, guards)
                    case_guards = [*guards, (case.guard.lineno, case.guard)]
                for child in case.body:
                    walk(child, case_guards)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            # ⛔ A `for` HEADER IS A GUARD TOO (review P2 at `343e7ce1`, measured):
            # `for _ in ():` never enters its body, so a submission inside it is as
            # unreachable as one under `while False:` — the same silent-loss state,
            # in the loop form a fixer is most likely to write when disabling a
            # leg. The iterable is graded by `_literal_truth`, so `()`/`[]`/`set()`
            # are dead and `_xs`/`range(n)` are not.
            walk(node.iter, guards)
            for child in node.body:
                walk(child, [*guards, (node.iter.lineno, node.iter)])
            for child in node.orelse:
                walk(child, guards)
            return
        if isinstance(
            node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            # ⛔ …AND SO IS A COMPREHENSION'S CLAUSE (same finding):
            # `[await _run_off_loop(…) for _ in ()]` builds an empty list and the
            # submission never runs, and `… if False` filters every element. Each
            # generator's `iter` is evaluated at its own nesting level — the first
            # in the enclosing scope, a later one only once the earlier clauses
            # pass — so every clause is pushed as a guard for the ELEMENT (and for
            # every LATER clause), while each clause expression ITSELF is walked
            # under the guards already in force, because it runs before its own
            # condition is applied. ⛔ THE ELEMENT IS NOT THE ONLY PLACE A
            # SUBMISSION CAN SIT, and an earlier cut of this comment said it was
            # (review P2 at `f229af1`, measured): a call in a clause expression is
            # graded too, and the rows below put one in each — the nested-`iter`
            # row reds if a later clause is walked without the earlier guards, and
            # `[x for _ in () if (g(),)]` reds if clause expressions stop being
            # walked at all (the bare `if g()` row alone cannot: it expects `[]`
            # either way).
            element_guards = list(guards)
            for generator in node.generators:
                walk(generator.iter, element_guards)
                element_guards.append((generator.iter.lineno, generator.iter))
                for condition in generator.ifs:
                    walk(condition, element_guards)
                    element_guards.append((condition.lineno, condition))
            parts = (
                [node.key, node.value]
                if isinstance(node, ast.DictComp)
                else [node.elt]
            )
            for part in parts:
                walk(part, element_guards)
            return
        if isinstance(node, (ast.If, ast.IfExp)):
            # ⛔ `IfExp` is graded too: CPython folds `X if False else Y` to `Y` and
            # drops the `X` branch, so a submission in `X` is as gone as one under a
            # dead `if`.
            #
            # ⛔ AND THE OTHER BRANCH CAN BE THE DEAD ONE (review P2 at `f229af1`,
            # measured): when the test is ALWAYS TRUE the `else` is what never runs
            # — `if True: pass` / `else: await _run_off_loop(…)` is the same
            # silent-loss state with the polarity flipped, and walking `orelse`
            # unguarded reported NOTHING for it. The guard pushed there is the
            # NEGATION of the test, so the one `_statically_false` predicate decides
            # both directions instead of a second polarity rule.
            walk(node.test, guards)
            body = node.body if isinstance(node.body, list) else [node.body]
            orelse = node.orelse if isinstance(node.orelse, list) else [node.orelse]
            for child in body:
                walk(child, [*guards, (node.test.lineno, node.test)])
            else_guards = guards
            if _literal_truth(node.test, bound) is True:
                negated = ast.UnaryOp(op=ast.Not(), operand=node.test)
                ast.copy_location(negated, node.test)
                else_guards = [*guards, (node.test.lineno, negated)]
            for child in orelse:
                walk(child, else_guards)
            return
        if isinstance(node, ast.While):
            # ⛔ A `while`'s `else` is NOT graded in either polarity: it runs when
            # the loop completes WITHOUT a `break`, so deciding it needs break
            # analysis, which an expression grader cannot do. Declared ungraded in
            # the header rather than half-graded here.
            walk(node.test, guards)
            for child in node.body:
                walk(child, [*guards, (node.test.lineno, node.test)])
            for child in node.orelse:
                walk(child, guards)
            return
        if node is target:
            dead.extend(
                (line, ast.unparse(test))
                for line, test in guards
                if _statically_false(test, bound)
            )
            return
        for child in ast.iter_child_nodes(node):
            walk(child, guards)

    walk(tree, [])
    return dead


def _every_submission_dead_guarded(
    tree: ast.Module, owners: set[str],
) -> dict[str, list[tuple[int, str]]]:
    """`owner -> every enclosing dead guard`, for owners ALL of whose submissions are dead.

    ⛔ EVERY SUBMISSION, NOT ANY ONE OF THEM — and this function exists because
    that polarity was UNOBSERVABLE in the committed suite (review P1 at
    `343e7ce1`, measured). The previous cut inlined the decision as
    `if per and all(per)` inside the test, and the only population it ran over was
    the real `hosted_api.py`, which has exactly ONE submission and no enclosing
    guard: `per == [[]]`, where `any([[]])` and `all([[]])` are both `False`. So
    reverting the fix this PR's §1 is about — `all(per)` → `any(per)` — red no row,
    and the false RED it removed came straight back: a functionally CORRECT tree
    (a live awaited submission plus a leftover `if False:` duplicate beside it) was
    reported as "EVERY submission … sits under a STATICALLY-FALSE guard … the
    chain silently does NOT run". The fixture in
    `test_the_dead_guard_arm_fires_only_when_every_submission_is_dead` is the
    population the shipped module cannot supply: two submissions on one owner.

    An owner is ABSENT from the result when at least one of its submissions is
    reachable, because a dead-guarded duplicate runs nothing and is inert — it is
    not a second way to run the chain, which is what the reference arm grades.
    """
    by_owner: dict[str, list[ast.AST]] = {}
    for node in _submitted_names(tree):
        for owner in sorted(owners):
            if _refers_to(node, owner):
                by_owner.setdefault(owner, []).append(node)
    reported: dict[str, list[tuple[int, str]]] = {}
    for name, nodes in by_owner.items():
        per = [_dead_guards(tree, node) for node in nodes]
        # `per` holds one list per submission and `all(per)` is the decision: every
        # submission dead ⇒ True; one live submission (empty list) ⇒ False.
        if per and all(per):
            reported[name] = [guard for guards in per for guard in guards]
    return reported


def _unaccounted_mentions(
    tree: ast.Module, owners: set[str], source: str,
) -> dict[str, tuple[int, int]]:
    """`owner -> (textual mentions, graded AST nodes)` for every mismatch.

    ⛔ WHOLE-WORD, NOT SUBSTRING (review P2-2, measured): a substring count made
    `_stamp_chain_retry = None` — an identifier that merely EXTENDS the chain's
    name, the plausible refactor — add one occurrence with no node to grade, so a
    CORRECT tree redded with "builds the callable some way this pin cannot follow".
    `\b` counts the name where it is the name (`"_stamp_chain"` in a string, the
    `def` line, a reference) and not where it is a prefix of a longer identifier.

    Fail-closed where it is declared to be: a mention this walk cannot see as a
    node (a comment, a docstring, a string-built `locals().get("…")`) still
    counts. ⛔ NOT closed, and stated so the arm is not over-read: CONCATENATION
    (`"_stamp" + "_chain"`) has no contiguous occurrence to count.
    """
    unaccounted: dict[str, tuple[int, int]] = {}
    for owner in sorted(owners):
        graded = (
            [line for line, _submitted in _off_loop_references(tree, owner)]
            + [node.lineno for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name == owner]
        )
        occurrences = len(re.findall(rf"\b{re.escape(owner)}\b", source))
        if occurrences != len(graded):
            unaccounted[owner] = (occurrences, len(graded))
    return unaccounted


def _check_stamp_chain_off_loop(
    tree: ast.Module, source: str, label: str,
) -> None:
    """`_stamp_capture_provenance` must be called from a leg submitted off-loop.

    ⛔ THIS IS THE GATE ITSELF, LIFTED OUT OF THE TEST so a fixture can supply
    the failure populations the shipped module does not contain (the same reason
    `_every_submission_dead_guarded` and
    `_door_references_outside_call_position` were lifted). `tree`/`source` are the
    module under test (`source` is the text the mention count reads) and `label`
    names it in the messages.

    ⛔ NESTING IS NOT THE PROPERTY — this gate started as "the chain must not be
    in the handler's own body", and that assertion was FALSIFIED before it was
    committed: the stamp chain already lives in `_report_capture`, a nested
    `async def` inside `_capture_session_impl`, and nesting a coroutine changes
    nothing about which thread runs it (it is `await`ed on the loop). So the
    predicate is the SUBMISSION: the innermost function that contains a stamp
    call must be handed to `_run_off_loop(_CAPTURE_EXECUTOR, …)` AND awaited.

    The pre-#13722 shape (stamp calls reached inline from the loop) has no such
    submission, so it reds here; so does a submission to a different pool
    (`asyncio.to_thread`, the shared default executor `_run_off_loop`'s own
    comment explains why capture work must not ride), and so does a
    fire-and-forget submission (`async_ensure_future`, or an un-awaited call),
    which would lose the #8501 non-fatal warning arm and the ordering the
    handler relies on.
    """
    # ⛔ MODULE-WIDE ON PURPOSE (review cycle 4, P2): the walk used to start at
    # `_capture_session_impl` while the header claimed every stamp call in
    # `hosted_api`, so a stamp appended to any OTHER function of this module was
    # never looked at and the stated population was wider than the measured one
    # (a `/tmp` mutant that added an inline stamp elsewhere stayed green). All
    # four calls live in the handler today; the scan does not assume it.
    calls = _stamp_calls(tree)
    assert calls, (
        f"{label} no longer calls {_STAMP_DOOR} — if the stamp chain "
        "moved, this pin must move with it rather than be deleted (#13722)")

    owners = set()
    for call in calls:
        chain = _enclosing_functions(tree, call)
        # ⛔ A clean failure, not an `IndexError` (review residual 2): a stamp call
        # reachable outside any function leaves no enclosing function to submit,
        # so `chain[-2]` would raise before any assertion could name the reason.
        # Still RED either way; this only makes the message the useful one.
        assert len(chain) >= 2, (
            f"{_STAMP_DOOR} is called outside any function of {label}, so "
            f"there is no enclosing function to submit to {_OFF_LOOP}({_OFF_LOOP_POOL}, …) — "
            "the chain would run on the event loop, which is the #13722 wedge. Move "
            "it into a sync `def` and submit that.")
        owners.add(chain[-2])
    submissions = _off_loop_submissions(tree)
    submitted = {(pool, fn) for _line, pool, fn, _aw in submissions}
    awaited = {(pool, fn) for _line, pool, fn, aw in submissions if aw}

    # ⛔ THE SPELLING MUST RESOLVE TO A DEFINITION BEFORE IT COUNTS (#14535). This
    # arm sits BEFORE the name-uniqueness and submission arms on purpose: those two
    # are the arms a name-matching attribute satisfies, so a reader who is told
    # "the owner is submitted" must not have to discover afterwards that the
    # submitted thing does not exist. `_unresolved_submissions` carries the
    # measurement (a GREEN pin over a chain that runs nowhere) and the resolution
    # rule for each shape.
    unresolved = _unresolved_submissions(tree, owners)
    assert not unresolved, (
        f"a {_OFF_LOOP}({_OFF_LOOP_POOL}, …) submission in {label} hands the pool "
        f"a callable that resolves to NO definition: {sorted(unresolved.items())} "
        "(line: spelling). Every other arm here matches a NAME — a bare name or "
        "an `obj.name` attribute — so the spelling is accepted without asking what "
        "it resolves to, and at run time the spelling raises at the submission's OWN "
        "argument evaluation (in the caller, on the loop): the chain never runs, so "
        "there is no record, no `PointRevised` and no eventId, and this pin would "
        "stay GREEN (#14535). Submit the definition itself: a bare `def` name, or a "
        "method of the class the submission's `self`/`cls` belongs to (bases are not "
        "walked, so an inherited method REDs).")

    # ⛔ THE NAME MUST RESOLVE TO ONE DEFINITION (#13722 review cycle 7, P2). The
    # match above is on the function NAME, so a SECOND def with the same name — the
    # natural thing when a handler is cloned — is graded by the FIRST one's
    # submission. Measured on a `/tmp` copy: a module-level `def _stamp_chain()`
    # carrying an inline, never-submitted stamp left this pin GREEN, i.e. a copy of
    # the chain could run its per-id record writes on the loop with no gate
    # noticing. Uniqueness is what makes the name a key at all; the deeper fix
    # (keying on the definition node) needs a submission identifier the AST does not
    # carry, so this asserts the precondition instead of pretending to check it.
    def_counts = Counter(
        node.name for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    ambiguous = sorted(name for name in owners if def_counts[name] != 1)
    assert not ambiguous, (
        f"{_STAMP_DOOR} is called from {ambiguous}, whose name(s) resolve to "
        f"{ {name: def_counts[name] for name in ambiguous} } definitions in "
        f"{label} — a submission matches by NAME, so the other "
        "definition's submission would be accepted for this one and a second copy "
        "of the chain could run on the event loop unseen. Rename it, or re-derive "
        "this pin to key on the definition node (#13722)")

    for owner in sorted(owners):
        assert (_OFF_LOOP_POOL, owner) in submitted, (
            f"{_STAMP_DOOR} is called from {owner!r}, which no function of "
            f"{label} ever submits to {_OFF_LOOP}({_OFF_LOOP_POOL}, …) — "
            "so its per-id record writes (two prologue statements, the "
            "cursor-presence read, two plan statements and one commit = SIX "
            "blocking Postgres round trips for a `PointRevised`) run on the "
            "event loop, which is the 53 s `loop_blocks` "
            f"wedge #13722 exists to remove. Submissions found: {submissions}")
        assert (_OFF_LOOP_POOL, owner) in awaited, (
            f"{owner!r} is submitted to {_OFF_LOOP}({_OFF_LOOP_POOL}, …) but that "
            "submission is never awaited — the handler's own `except` is what "
            "keeps a stamp failure non-fatal (#8501/#1529), and a detached task "
            "moves that failure where nothing reports it (#13722)")

    # ⛔ SYNC, NOT `async def` (review finding 3) — ASSERTED AFTER SUBMISSION+AWAIT,
    # NOT FIRST, AND NOT LAST (the mention-count, stray-reference and dead-guard
    # arms follow it; review P3 at `807a1014` measured that this comment said
    # "LAST" about an arm three arms from the end). `_run_off_loop` hands
    # `fn` to `_submit_off_loop`, which runs it SYNCHRONOUSLY inside the worker
    # (`monitoring.confine_context`'s `ctx.run(fn, ...)`). Given a coroutine
    # function it returns an unawaited coroutine OBJECT — the future resolves to
    # that object, `_run_off_loop` returns it, and the chain never executes: no
    # record, no append, no warning, and every assertion above still passes, which
    # is why this arm is the ONLY thing that catches it.
    #
    # ⛔ WHY IT CANNOT GO FIRST: the pre-#13722 chain lives in `_report_capture`, a
    # nested `async def`, so checking this before the submission arm made a plain
    # REVERT red here with "the chain silently does NOT run" — the opposite of what
    # a revert does (it runs, inline on the loop, which is the 53 s wedge) — and
    # pointed a fixer at `_report_capture`'s signature instead of at the lost
    # submission. Asserting it after submission+await costs no coverage: an
    # `async def` that IS submitted and awaited passes the two arms above and still
    # reds here (mutation-verified).
    async_owners = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name in owners
    }
    assert not async_owners, (
        f"the stamp chain lives in {sorted(async_owners)}, an `async def` — "
        f"{_OFF_LOOP} runs its callable SYNCHRONOUSLY in the worker, so an "
        "async one is never awaited and the chain silently does NOT run "
        "(#13722)")

    # ⛔ EVERY REFERENCE MUST BE THE SUBMITTED ONE (review finding, P2, measured
    # on `/tmp` mutants). The arms above ask whether an awaited submission OF THAT
    # NAME exists SOMEWHERE — `submitted`/`awaited` are sets of `(pool, fn)` pairs,
    # so a submission on a dead branch (`if … and False: await _run_off_loop(…)`)
    # or on an unreachable path satisfies them while the chain runs inline. Three
    # mutants stayed GREEN against the three arms above: leftover submission +
    # inline `_stamp_chain()`, the intended submission PLUS an inline call (run
    # twice, once on the loop), and `_CAPTURE_EXECUTOR.submit(_stamp_chain)`
    # beside the intended submission (off this thread, but un-awaited and outside
    # `confine_context`).
    #
    # This arm needs no dataflow: the only legal reference to an owner in this
    # module is the callable argument of `_run_off_loop(_CAPTURE_EXECUTOR, owner)`
    # — a bare `ast.Name` OR an attribute, since `_refers_to` accepts both and the
    # two arms must not disagree about what a submission is — so every other
    # reference it finds is a second way to run the chain and reds.
    # All three mutants above red here; the shipped tree has exactly one reference
    # per owner, at the submission.
    # ⛔ INDIRECTION THE AST CANNOT SEE (same review finding, second measured
    # mutant): `_again = locals().get("_stamp_chain"); _again()` and
    # `getattr(self, "_stamp_chain")` build the callable from a STRING, so no
    # `ast.Name`/`ast.Attribute` node refers to it and the arm below reported zero
    # references — measured GREEN with the chain run a second time, inline, on the
    # loop. The defence is counting: every textual occurrence of an owner's name in
    # this module must be an AST node we graded (its definition, or a reference
    # above), so a string occurrence is an UNACCOUNTED one and reds. A COMMENT or
    # docstring mentioning the name in this module reds too — fail-closed on
    # purpose: a name worth mentioning is a name worth grading, and the message
    # says so.
    # ⛔ WHOLE-WORD ON PURPOSE (review P2-2, measured): the count is `\b…\b`, not
    # a substring count, so `_stamp_chain_retry = None` beside an untouched
    # submission stays GREEN. The first cut counted substrings and redded that
    # correct tree with "the extra mention builds the callable some way this pin
    # cannot follow" — a false report on the plausible refactor, i.e. the defect
    # class this PR exists to remove. What remain covered are the shapes the
    # message names: a string-built callable and a comment.
    unaccounted = _unaccounted_mentions(
        tree, owners, source)
    assert not unaccounted, (
        f"{_STAMP_DOOR}'s chain is named {unaccounted} time(s) in "
        f"{label} (textual, graded AST node) — the extra mention builds "
        "the callable some way this pin cannot follow as a reference (a string in "
        "`locals().get(…)`/`getattr(…)`, or a comment), so a second, on-loop run of "
        "the chain would be invisible here. Call it by name at its single "
        "submission, or re-derive this pin to follow that indirection (#13722)")

    stray = {
        owner: [line for line, submitted_here in _off_loop_references(tree, owner)
                if not submitted_here]
        for owner in sorted(owners)
    }
    stray = {owner: lines for owner, lines in stray.items() if lines}

    # ⛔ THE DOOR UNDER ANOTHER NAME IS STILL THE DOOR (review finding, P2,
    # measured). `_stamp_calls` resolves its callee through `_callable_name`, so a
    # bare `ast.Name` AND an `obj.name` attribute in call position are both in the
    # graded population (`_stamp_calls`' own docstring records why:
    # the attribute spelling was a measured fail-open until `c3955990`). What this
    # arm rejects is a reference to
    # the door OUTSIDE a call: `_prov = _stamp_capture_provenance; _prov(…)` inline
    # in the handler put the per-id record writes back on the loop with this pin
    # GREEN (`1 passed`, 4 of the 5 invocations seen); `getattr(mod,
    # "_stamp_capture_provenance")(…)` and `_stamp_capture_provenance.__call__(…)`
    # were green too. Every ARM above keys on the chain NAME, so a door reached
    # from a name they never see is invisible to all of them. This arm closes the
    # spelling: the door may appear ONLY as the `func` of a call — resolved, as
    # every other arm resolves a callable, through `_callable_name`, so a bare
    # `ast.Name` AND an `obj.name` attribute are both graded (an attribute call was
    # a measured fail-open until `c3955990`, and `_off_loop_submissions` had
    # accepted that shape all along). Binding it to a variable, passing it as an
    # argument, or reading `.__call__` reds. Measured cost today: zero (the four
    # calls are all bare-name call positions; the attribute spelling is pinned on a
    # synthetic source by `test_the_door_arm_grades_every_spelling_the_call_resolver_
    # accepts`, because the shipped module supplies no attribute call to grade).
    door_spellings = _door_references_outside_call_position(tree)
    # ⛔ AND NOT BY RENAMING IT AT THE IMPORT (same finding, the case the arm above
    # cannot see). `_refers_to` matches expression nodes, so `import … _stamp_
    # capture_provenance AS _prov` is invisible to it — the alias is an `ast.alias`,
    # not a Name — and a one-token edit then calls the door inline on the loop with
    # this pin GREEN (measured: `1 passed`; the plain import must stay legal, so
    # only an alias with an `asname` reds).
    aliased_imports = {
        node.lineno: node.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.alias)
        and node.name.split(".")[-1] == _STAMP_DOOR
        and node.asname
    }
    assert not aliased_imports, (
        f"{_STAMP_DOOR} is IMPORTED UNDER ANOTHER NAME at {aliased_imports} "
        "(line: asname) — every arm here keys on the spelling it can regex, so the "
        "aliased call is the same door under a name none of them watch, and its "
        "per-id record writes could run on the event loop unseen. Import it under "
        "its own name, or re-derive this pin to follow the alias (#13722; the "
        "run-time half is #14528)")
    assert not door_spellings, (
        f"{_STAMP_DOOR} is referenced OUTSIDE a call position at "
        f"{sorted(door_spellings.items())} (line: node) — an alias, a "
        "`getattr(…)`, or a `.__call__` is the SAME call under a spelling the arms "
        "above cannot follow, so its per-id record writes could run on the event "
        "loop with this pin GREEN. Call it in call position (a bare name or "
        "`obj.name` — both are graded), or re-derive "
        "this pin to follow that binding (#13722; the run-time half is #14528)")

    # ⛔ A CALLABLE BUILT FROM A STRING IS STILL A WAY TO RUN THE CHAIN (review
    # finding, P2, measured on `/tmp` mutants). The reference walk above sees
    # `ast.Name`/`ast.Attribute` NODES, so `locals().get("_stamp_chain")()` and
    # `getattr(_holder, "_stamp_chain")()` — both valid inline runs on the loop —
    # leave it reporting ONLY the legal submission, and the pin stayed GREEN
    # (`1 passed`, rc=0) for both. This arm closes the shape the walk cannot
    # follow: the owner's name must not appear as a STRING LITERAL in the module
    # at all — folded to its value first (`_string_value`), so `"_stamp_" +
    # "chain"` and a literal f-string count as the name. Fail-closed on purpose — a diagnostic string naming the chain reds
    # too, and a name worth spelling in a string is a name worth grading
    # explicitly. Measured cost today: zero (`grep` finds the name at its `def`
    # and at its submission, and nowhere else).
    # ⛔ THE FOLD AND THE WHOLE-WORD COUNT ARE COMPLEMENTARY, NOT RIVALS: the
    # count above catches a mention the walk cannot grade (including a comment),
    # and this arm catches the composed string a count of the WHOLE name cannot see
    # (`"_stamp_" + "chain"` has no contiguous occurrence). Both are kept.
    string_built = {
        owner: [node.lineno for node in ast.walk(tree)
                if _string_value(node) == owner]
        for owner in sorted(owners | {_STAMP_DOOR})
    }
    string_built = {owner: lines for owner, lines in string_built.items() if lines}
    assert not string_built, (
        f"{_STAMP_DOOR}'s chain name appears as a STRING LITERAL at "
        f"{string_built} (owner: lines) — a callable built from a string "
        "(`locals().get(…)`, `getattr(obj, …)`) is an inline run this pin's "
        "reference walk cannot see, so it could put the per-id record writes back "
        "on the event loop with this gate GREEN. Spell the call by name at its "
        "single submission, or re-derive this pin to follow that indirection "
        "(#13722)")
    assert not stray, (
        f"{_STAMP_DOOR}'s chain is referenced OUTSIDE its off-loop submission at "
        f"{stray} (owner: lines) — it runs on the caller's thread there, i.e. on "
        "the uvicorn event loop, which is the 53 s `loop_blocks` wedge #13722 "
        f"removes. A surviving {_OFF_LOOP}({_OFF_LOOP_POOL}, …) submission "
        "elsewhere does not make that path off-loop: pass the function to the "
        "awaited submission and delete every other reference (#13722)")

    # ⛔ A SUBMISSION UNDER A STATICALLY-FALSE GUARD IS NOT A SUBMISSION (review
    # finding, P2, measured on `/tmp` mutants). Arms 1-4 are all satisfied by a
    # module whose ONLY submission sits under `if True and False:` — the reference
    # is legal, awaited, on the right pool, and the owner is a sync `def` — while
    # the interpreter never reaches it: the chain never runs, so there is no
    # record, no `PointRevised`, no eventId on minted points and no non-fatal
    # warning, and every arm above stays green. That is the same silent-loss state
    # arm 3 rejects for `async def`, reached by "disabling" the offload instead of
    # mis-typing it. Run-time-constant guards stay ungraded (see the header).
    #
    # ⛔ EVERY SUBMISSION OF THE OWNER, NOT ANY ONE OF THEM (review finding, P2):
    # a first cut redded as soon as ONE submission sat under a folded-false guard,
    # so a functionally CORRECT tree — a live awaited submission plus a leftover
    # `if False:` duplicate beside it — was reported as "the chain silently does
    # NOT run", which is false there, and it sends a fixer hunting an unreachable
    # submission that does not exist. The silent-loss state is exactly "NO
    # submission of this owner is reachable", so the arm fires only when every one
    # of them is dead-guarded. A dead duplicate beside a live submission runs
    # nothing and is therefore inert — it is not a second way to run the chain,
    # which is what the reference arm grades.
    # ⛔ AND THE POLARITY IS PINNED, NOT JUST IMPLEMENTED (review P1 at
    # `343e7ce1`, measured): the decision lives in
    # `_every_submission_dead_guarded` because the shipped module — ONE unguarded
    # submission — cannot distinguish `all` from `any`; the two-submission fixture
    # below is that missing population, and `all`→`any` reds it.
    dead_guards = _every_submission_dead_guarded(tree, owners)
    assert not dead_guards, (
        f"EVERY submission of {_STAMP_DOOR}'s chain sits under a STATICALLY-FALSE "
        f"guard at {dead_guards} (owner: [(line, test)]) — each of those guards is "
        "ALWAYS FALSE (`_literal_truth` decided it), so no submission is ever "
        "reached and the chain silently does NOT run: no record, no "
        "`PointRevised`, no warning "
        "(#13722). Remove the dead guard rather than leaving the offload "
        "unreachable")


def test_every_stamp_call_runs_off_the_loop() -> None:
    """The shipped module satisfies EVERY property `_check_stamp_chain_off_loop` grades.

    ⛔ THE ARMS ARE PINNED SEPARATELY, because this module supplies none of the
    failure shapes: it has one live, awaited, unguarded submission, one reference
    and no alias, string or stray spelling. Deleting any ONE arm's `assert` from
    the checker therefore left this suite GREEN — measured, ELEVEN of eleven arms
    survived deletion (`stray`, `dead_guards`, `aliased_imports`, `ambiguous`,
    `string_built`, `door_spellings`, `submitted`, `awaited`, `async_owners`,
    `unaccounted`, and the `calls` arm that decides a stamp call exists at all),
    which is the same "the arm is pinned by
    nothing" class the review filed against `all(per)`. The checker is a FUNCTION
    so that population can be supplied by a fixture — the shipped module can only
    ever prove the arms do not false-RED — and
    `test_every_arm_reds_its_own_mutant` is where each one is proven to fire.
    """
    _check_stamp_chain_off_loop(
        _module(), HOSTED_API.read_text(encoding="utf-8"), HOSTED_API.name,
    )


#: The smallest source `_check_stamp_chain_off_loop` PASSES: one sync `def` chain
#: carrying one stamp call, one awaited submission of it on the capture pool, and
#: no other reference to the name. Every mutant below is this source with exactly
#: ONE violation spliced in, so the row that fires is the arm that owns it.
_VALID_OFF_LOOP_SOURCE = '''
def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler():
    await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)
'''

#: `(id, source, the substring of the message the arm that must fire produces)`.
#: ⛔ ONE ROW PER ARM OF THE CHECKER, and the substring is the arm's own words —
#: so a row pins WHICH arm fired, not merely that something did.
_OFF_LOOP_ARM_MUTANTS: list[tuple[str, str, str]] = [
    (
        # arm 1 — there is a stamp call at all (a deleted chain is not a pass).
        "no-stamp-call-left",
        '''
def _stamp_chain(point):
    point.touch()

async def handler():
    await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)
''',
        "no longer calls",
    ),
    (
        # arm 2 — the call has an enclosing function to submit (`chain[-2]`).
        "stamp-call-outside-any-function",
        '''
def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler():
    await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)

_stamp_capture_provenance(0)
''',
        "is called outside any function",
    ),
    (
        # arm 3 — the owner name resolves to ONE definition, or a submission
        # matches the wrong one (the `all(per)` bug in name form).
        "second-definition-of-the-chain-name",
        '''
def _stamp_chain(point):
    _stamp_capture_provenance(point)

def _stamp_chain(point):  # noqa: F811 — the fixture's whole point
    point.touch()

async def handler():
    await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)
''',
        "definitions in",
    ),
    (
        # arm 3b — a submission whose spelling resolves to NO definition is not a
        # submission (#14535). `self._stamp_chain` matches the chain's NAME while
        # the only `def` is never handed to the pool, so arms 1-3 are satisfied by
        # an AttributeError waiting to happen at the caller's argument evaluation.
        "submission-spells-an-attribute-no-class-defines",
        '''
class Holder:
    pass

def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler():
    await _run_off_loop(_CAPTURE_EXECUTOR, self._stamp_chain)
''',
        "resolves to NO definition",
    ),
    (
        # arm 4 — the chain is submitted to the capture pool at all.
        "chain-never-submitted",
        '''
def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler():
    pass
''',
        "ever submits to",
    ),
    (
        # arm 5 — the submission is awaited, so a raise still reaches the caller.
        "submission-not-awaited",
        '''
def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler():
    _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)
''',
        "never awaited",
    ),
    (
        # arm 6 — the chain is a SYNC def (`_run_off_loop` runs it synchronously).
        "chain-turned-into-a-coroutine-function",
        '''
async def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler():
    await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)
''',
        "an `async def`",
    ),
    (
        # arm 7 — the door appears only as the `func` of a call, in either
        # spelling; binding it to a variable is an inline run the arms cannot see.
        "door-bound-to-another-name",
        _VALID_OFF_LOOP_SOURCE
        + '''
_prov = _stamp_capture_provenance
''',
        "referenced OUTSIDE",
    ),
    (
        # arm 8 — nor may the import rename it (`_refers_to` cannot see an alias).
        "door-imported-under-another-name",
        _VALID_OFF_LOOP_SOURCE
        + '''
from tortoise.hosted_api import _stamp_capture_provenance as _prov
''',
        "IMPORTED UNDER ANOTHER NAME",
    ),
    (
        # arm 9 — the chain's name assembled as a foldable string. ⛔ It must be
        # the FRAGMENTED form: the whole literal is already caught by the
        # whole-word count, which is asserted earlier, so only `+`-folding
        # reaches this arm.
        "chain-name-assembled-from-fragments",
        _VALID_OFF_LOOP_SOURCE
        + '''
def _again(obj):
    getattr(obj, "_stamp_" + "chain")()
''',
        "appears as a STRING LITERAL",
    ),
    (
        # arm 10 — no SECOND reference to the chain (an inline call runs it on
        # the loop, however many submissions also exist).
        "additional-inline-reference",
        '''
def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler(point):
    await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)
    _stamp_chain(point)
''',
        "referenced OUTSIDE its off-loop submission",
    ),
    (
        # arm 11 — the submission is REACHABLE (every one of them, not any one).
        "only-submission-under-a-dead-guard",
        '''
def _stamp_chain(point):
    _stamp_capture_provenance(point)

async def handler():
    if False:
        await _run_off_loop(_CAPTURE_EXECUTOR, _stamp_chain)
''',
        "STATICALLY-FALSE",
    ),
    (
        # arm 12 — the name is not mentioned where the walk cannot grade it (a
        # comment here; the count is the fail-closed backstop for indirection).
        "chain-named-where-the-walk-cannot-grade-it",
        _VALID_OFF_LOOP_SOURCE
        + '''
# _stamp_chain is also reached some other way, allegedly
''',
        "time(s) in",
    ),
]


def test_the_checker_passes_the_minimal_valid_fixture() -> None:
    """The control: `_VALID_OFF_LOOP_SOURCE` violates nothing.

    ⛔ WITHOUT THIS ROW `test_every_arm_reds_its_own_mutant` COULD BE SATISFIED
    BY A CHECKER THAT RAISES ALWAYS — the mutants would all still red, and the
    "expected substring" assertion would be met by an arm that fires for the
    wrong reason only if the message matched. This row is the other side: the
    same checker, on a source with no violation, must return silently.
    """
    tree = ast.parse(_VALID_OFF_LOOP_SOURCE)
    _check_stamp_chain_off_loop(tree, _VALID_OFF_LOOP_SOURCE, "<fixture>")


@pytest.mark.parametrize(
    ("source", "expected"),
    [(source, expected) for _id, source, expected in _OFF_LOOP_ARM_MUTANTS],
    ids=[_id for _id, _source, _expected in _OFF_LOOP_ARM_MUTANTS],
)
def test_every_arm_reds_its_own_mutant(source: str, expected: str) -> None:
    """Every arm of the checker FIRES on its own violation — one row per arm.

    ⛔ THE PIN THE SHIPPED MODULE CANNOT SUPPLY (measured): `hosted_api.py` has
    one live, awaited, unguarded submission, so the arms that reject a stray
    reference, an aliased door, a string-built callable, a duplicate definition,
    a dead-guarded submission, an un-awaited submission, a coroutine-function
    chain and a mention the walk cannot grade all passed —
    and deleting each of ELEVEN assertions in turn left this suite GREEN,
    99 passed, at `9fd0ac474b`.
    A gate whose arms can be deleted one by one with nothing going red protects
    only the arms that happen to fire on today's tree.

    Each row carries the arm's OWN message fragment, so a row also pins which
    arm fired: two arms sharing one message would satisfy a row for the wrong
    reason.
    """
    tree = ast.parse(source)
    with pytest.raises(AssertionError) as raised:
        _check_stamp_chain_off_loop(tree, source, "<fixture>")
    assert expected in str(raised.value), (
        f"the arm named by {expected!r} did not fire; the checker said: "
        f"{str(raised.value)[:400]}")


#: A minimal module carrying one dead-guarded and one undecidable-guarded stamp
#: call behind a `match` — the shape an `if`-only walk cannot see.
_MATCH_SOURCE = '''
def dead(value):
    match value:
        case _ if False:
            _stamp_capture_provenance(1)

def live(value):
    match value:
        case _ if _flag:
            _stamp_capture_provenance(2)
'''


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        # A collection is decided by its OPERAND, not by its shape (P2-1).
        ("{*()}", False),
        ("{*{1}}", True),
        ("[*[1]]", True),
        ("{**{}}", False),
        ("{**{1: 2}}", True),
        ("{*_x}", None),
        ("{**_x}", None),
        # Literal shapes that are falsy without being folded by CPython.
        ("f''", False),
        ("f'{_x}'", None),
        ("set()", False),
        ("dict()", False),
        ("set(_x)", None),
        ("1 < 0", False),
        ("1 == 1", True),
        ("'a' in 'abc'", True),
        ("1 < _x", None),
        # `is`/`is not`: graded where the PROGRAM decides identity — a singleton
        # operand, or operands that cannot be one object — and nowhere else.
        # ⛔ NON-VACUOUS BOTH WAYS, measured: grading equal literals from
        # `ast.literal_eval`'s own Constant objects answered False for
        # `'ab' is 'ab'`, whose body CPython RUNS (a false RED, the defect class
        # this PR removes); a bare singleton test then answered `None` for
        # `1 is 2`, which is ALWAYS dead (a fail-open — `if 1 is 2:` around the
        # only submission went GREEN).
        ("None is None", True),
        ("None is not None", False),
        ("True is False", False),
        ("True is 1", False),
        ("1 is 2", False),
        ("(1, 2) is (1, 3)", False),
        ("0.0 is 0", False),
        ("'a' is 1", False),
        ("1 is 2 is 3", False),
        # Equal NON-singleton literals: CPython merges the constants so the body
        # runs, but the language does not require it — undecided, never False.
        ("'ab' is 'ab'", None),
        ("(1, 2) is (1, 2)", None),
        ("1000 is 1000", None),
        ("'ab' is not 'ab'", None),
        ("-0.0", False),
        ("(0 if True else 1)", False),
        ("None if False else None", False),
        # An `if`-expression decided by its TWO BRANCHES agreeing rather than by
        # its test (review P1 at `807a1014`: these two lines were the one arm with
        # no assertion, so deleting them left the suite green).
        ("0 if _x else 0", False),
        ("1 if _x else 1", True),
        ("0 if _x else 1", None),
        ("not {*()}", True),
        # ⛔ THE ALWAYS-TRUE POLARITY of `BoolOp`/`IfExp`, which only the bare
        # `True`/`False` rows above measured: deleting that polarity left the whole
        # suite GREEN (`117 passed`) while `if True or _flag: pass / else: <submit>`
        # reported nothing, i.e. a submission in the dead `else` of an always-true
        # guard went unreported. `and` needs ALL operands true, `or` needs ANY, and
        # an `if`-expression takes the branch its test decides.
        ("True and True", True),
        ("True or _flag", True),
        ("_x if False else True", True),
        # Undecidable — the caller must NOT read these as a polarity.
        ("_x", None),
    ],
)
def test_literal_truth_decides_the_shapes_the_dead_guard_arm_relies_on(
    expr: str, expected: bool | None,
) -> None:
    """The dead-guard arm is only as good as `_literal_truth`'s answers.

    ⛔ NON-VACUOUS, measured: on the pre-fix cuts every f-string, zero-arg
    constructor and literal comparison below answered `None`, so a submission
    under `if set():` / `if f'':` / `if 1 < 0:` stayed GREEN although its body can
    never run — the silent-loss state the arm exists to refuse. The `{*…}`/
    `{**…}` rows are the P2-1 fix, which read a spread from its operand instead of
    treating it as empty. The `0 if _x else 0` / `1 if _x else 1` rows pin the
    branch-agreement arm (deleting its two lines reds them AND
    `test_an_if_expression_guard_is_graded_as_a_guard`, whose dead leg is built from
    the same `0 if _x else 0` — measured: 3 failed), and
    `0 if _x else 1` is its control: disagreeing branches stay undecidable. The
    `None` rows pin the other direction: nothing may grade a run-time value, or a
    correct tree reds with a false diagnosis.
    """
    assert _literal_truth(ast.parse(expr, mode="eval").body) is expected


#: An `if`-expression guard around a submission whose test is a SAME-POLARITY
#: conditional — the shape `_dead_guards`' `IfExp` branch exists to grade.
_IFEXP_SOURCE = '''
def dead():
    _run_off_loop(_CAPTURE_EXECUTOR, chain) if (0 if _x else 0) else None

def live():
    _run_off_loop(_CAPTURE_EXECUTOR, chain) if (0 if _x else 1) else None
'''


def test_an_if_expression_guard_is_graded_as_a_guard() -> None:
    """An `if`-expression test is a guard, and a same-polarity one is ALWAYS false.

    ⛔ NON-VACUOUS, measured: dropping the `ast.IfExp` arm from `_dead_guards`
    (review P3 at `807a1014`: its docstring still said "every enclosing
    `if`/`while`") leaves the `dead` submission unguarded, so this reds. The
    `live` control pins the other direction — branches that DISAGREE are
    undecidable and must not be read as a polarity.
    """
    tree = ast.parse(_IFEXP_SOURCE)
    targets = {
        _enclosing_functions(tree, node)[-2]: node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == _OFF_LOOP
    }
    assert sorted(targets) == ["dead", "live"], targets
    assert [source for _line, source in _dead_guards(tree, targets["dead"])] == [
        "0 if _x else 0"]
    assert _dead_guards(tree, targets["live"]) == []


#: An identity guard around a submission: `1 is 2` cannot be one object, so that
#: body is ALWAYS dead and the arm must grade it; `'ab' is 'ab'` is the shape whose
#: body RUNS (one shared `LOAD_CONST`), so grading it would be a false RED.
_IDENTITY_SOURCE = '''
async def dead():
    if 1 is 2:
        await _run_off_loop(_CAPTURE_EXECUTOR, chain)

async def live():
    if 'ab' is 'ab':
        await _run_off_loop(_CAPTURE_EXECUTOR, chain)
'''


def test_a_literal_identity_guard_is_graded_end_to_end() -> None:
    """`if 1 is 2:` reaches the dead-guard arm; `if 'ab' is 'ab':` must not.

    ⛔ NON-VACUOUS, measured: dropping the identity decision from
    `_literal_truth`'s compare arm (grading `is` with `operator.is_` over
    `literal_eval`'s objects) leaves `dead`'s guard ungraded — so this reds — and
    a singleton-only test reds it too, because `1 is 2` is then undecidable. The
    `live` control pins the other direction: `'ab' is 'ab'` RUNS, so a pin that
    reds it is the false-RED defect this PR exists to remove.
    """
    tree = ast.parse(_IDENTITY_SOURCE)
    targets = {
        _enclosing_functions(tree, node)[-2]: node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == _OFF_LOOP
    }
    assert sorted(targets) == ["dead", "live"], targets
    assert [source for _line, source in _dead_guards(tree, targets["dead"])] == [
        "1 is 2"]
    assert _dead_guards(tree, targets["live"]) == []


def test_a_match_case_guard_is_graded_as_a_guard() -> None:
    """`case _ if False:` is a disable, and an `if`-only walk cannot see it.

    ⛔ NON-VACUOUS, measured: on the pre-fix `_dead_guards` the dead case returned
    NO guards (the walk entered the `match` through `iter_child_nodes` and never
    pushed the case guard), so a submission moved into an unreachable case stayed
    GREEN. The `live` control pins that an undecidable guard is not graded.
    """
    tree = ast.parse(_MATCH_SOURCE)
    targets = {
        node.args[0].value: node
        for node in _stamp_calls(tree)
    }
    assert [source for _line, source in _dead_guards(tree, targets[1])] == ["False"]
    assert _dead_guards(tree, targets[2]) == []


def test_the_mention_count_is_whole_word_and_still_fails_closed() -> None:
    """P2-2: a sibling identifier must not red a CORRECT tree; a string must.

    ⛔ NON-VACUOUS, measured: the pre-fix arm counted SUBSTRINGS, so appending
    `_stamp_chain_retry = None` beside an untouched submission made it RED with
    "the extra mention builds the callable some way this pin cannot follow" —
    false for that input, and the plausible refactor. The string row is the
    declared fail-closed arm that must survive the whole-word change.
    """
    source = HOSTED_API.read_text(encoding="utf-8")
    tree = ast.parse(source)
    owner = _enclosing_functions(tree, _stamp_calls(tree)[0])[-2]

    assert _unaccounted_mentions(tree, {owner}, source) == {}
    # A name that EXTENDS the chain's adds no graded node and must add no count.
    assert _unaccounted_mentions(
        tree, {owner}, source + f"\n{owner}_retry = None\n") == {}
    # A callable built from a STRING is invisible to the AST and stays fail-closed.
    unaccounted = _unaccounted_mentions(
        tree, {owner}, source + f'\n_again = locals().get("{owner}")\n')
    assert list(unaccounted) == [owner]
    assert unaccounted[owner][0] - unaccounted[owner][1] == 1


def _expr(source: str) -> ast.expr:
    """The single expression of a one-line source."""
    return ast.parse(source, mode="eval").body


def _call(tree: ast.Module, name: str) -> ast.Call:
    """The single `name(...)` call node of a synthetic module."""
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    ]
    assert len(calls) == 1, f"expected exactly one `{name}(...)` call, found {len(calls)}"
    return calls[0]


def _tree(lines: list[str]) -> ast.Module:
    """A synthetic module whose LINE NUMBERS are ``1..len(lines)``.

    Building the source from a list rather than a triple-quoted string keeps the
    line of each statement the arithmetic a reader expects, so the assertions below
    can name it (`(2, True)`) instead of being written to match a leading newline.
    """
    return ast.parse("\n".join(lines) + "\n")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # ─── FOLDED: the family the pre-#14522 exact-`ast.Constant` arm missed ───
        ('"_stamp_chain"', "_stamp_chain"),
        ('"_stamp_" + "chain"', "_stamp_chain"),
        ('"_stamp_" "chain"', "_stamp_chain"),
        ('f"{\'_stamp\'}{\'_chain\'}"', "_stamp_chain"),
        # `!s` on a str IS the str, so this one names the chain at run time…
        ('f"{\'_stamp_chain\'!s}"', "_stamp_chain"),
        # ─── NOT FOLDED: the declared boundary, owned by #14528 ───
        ('"%s%s" % ("_stamp", "_chain")', None),
        ('"".join(["_stamp", "_chain"])', None),
        ('"_stamp{}".format("_chain")', None),
        ('"_stamp" + chr(95) + "chain"', None),
        ('f"{chr(95)}_stamp_chain"', None),
        ('f"{\'_stamp_chain\':>20}"', None),
        # ─── …and these ADD characters, so they do NOT name it (review note N2) ───
        ('f"{\'_stamp_chain\'!r}"', repr("_stamp_chain")),
        ('f"{\'_stamp_chain\'!a}"', ascii("_stamp_chain")),
    ],
)
def test_string_value_folds_exactly_what_the_interpreter_folds(
    source: str, expected: str | None
) -> None:
    """`_string_value` returns the string the module would HOLD, or ``None``.

    ⛔ THE PIN THE REVIEW ASKED FOR (P2, measured). Everything `_string_value` can
    fold reds the string arm in the main test; a row that expects a VALUE returns
    ``None`` under the pre-#14522 arm (`isinstance(node, ast.Constant) and
    node.value == owner`), so reverting the fold reds HERE instead of leaving the
    suite green. Verified by mutation, not by reading: with `_string_value`
    restored to the constant compare this test drops to FIVE failures — the `+` row,
    the two-literal f-string row, and the `!s`/`!r`/`!a` rows (the whole-literal and
    the implicitly-concatenated rows are folded by the PARSER into one
    `ast.Constant`, so they pass under both arms; they are here to pin the fold's
    output, not to red on its removal) — and
    `test_a_string_built_callable_is_the_string_arm_that_sees_it` fails with it.

    The ``None`` rows matter in both directions. They pin the boundary the
    docstring declares — so a later "improvement" that starts guessing at run-time
    composition reds here rather than silently claiming coverage — and the `!r`/`!a`
    rows pin that the fold yields the string the interpreter yields, not the inner
    literal: folding `f"{'_stamp_chain'!r}"` to the bare name reported RED on a
    string that does not contain it (review note N2, measured).
    """
    assert _string_value(_expr(source)) == expected


def test_the_arms_agree_on_what_a_reference_is() -> None:
    """The submission arm and the reference walk see the SAME two shapes.

    ⛔ THE SECOND PIN THE REVIEW ASKED FOR (P2, measured). `_refers_to`'s widening
    from `isinstance(node, ast.Name)` — the measured fail-open this PR exists to
    close — and `_submitted_names`' matching widening were reachable only through
    the real module, which carries no attribute submission FOR THIS OWNER and no
    split spelling. A revert of either predicate therefore red nothing. These
    sources are the `tests/test_11609_write_containers.py:743` idiom: the
    Name-vs-Attribute distinction proved on source built for it, with the legal
    shape as the negative control (it must stay GREEN).
    """
    # The legal refactor `_refers_to`'s docstring blesses: an attribute submission.
    legal = _tree([
        "async def g(holder):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, holder._stamp_chain)",
    ])
    assert _off_loop_references(legal, "_stamp_chain") == [(2, True)]

    # …and the inline attribute call beside it, i.e. the mutant that ran on the
    # loop while the pre-fix walk reported ZERO references (measured, review m1).
    both = _tree([
        "async def g(holder):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, holder._stamp_chain)",
        "    holder._stamp_chain()",
    ])
    assert _off_loop_references(both, "_stamp_chain") == [(2, True), (3, False)]

    # The shipped spelling, for symmetry: a bare-name submission plus an inline call.
    named = _tree([
        "async def g():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        "    _stamp_chain()",
    ])
    assert _off_loop_references(named, "_stamp_chain") == [(2, True), (3, False)]

    # ⛔ AND THE TWO ARMS MUST NAME THE SAME NODES (review note N1). If
    # `_submitted_names` accepts a shape `_refers_to` cannot see, the submission is
    # a "reference" the walk never reports as submitted — the exact drift the
    # docstring claims is impossible. Measured here rather than asserted in prose.
    for tree in (legal, both, named):
        submitted = sorted(node.lineno for node in _submitted_names(tree))
        reported = sorted(
            line
            for line, is_submission in _off_loop_references(tree, "_stamp_chain")
            if is_submission
        )
        assert submitted and submitted == reported

    # ⛔ AND THE THIRD `_callable_name` CONSUMER, `_off_loop_submissions`, which
    # these fixtures reached only through `_off_loop_references`: reverting its
    # `_callable_name(args[1])` to a Name-only spelling stayed GREEN (`99 passed`)
    # and turned this LEGAL attribute submission into `fn=None` — i.e. "never
    # submits to `_run_off_loop`", the false RED its own comment says is impossible.
    # Measured: RED on the revert, GREEN shipped.
    assert _off_loop_submissions(legal) == [(2, _OFF_LOOP_POOL, "_stamp_chain", True)]

    # ⛔ AND WHAT MAKES A SUBMISSION LEGAL — its POOL and its AWAIT. Dropping either
    # test from `_submitted_names` left the suite GREEN (`117 passed`), and then a
    # SECOND run of the chain on the wrong pool — or a fire-and-forget one beside a
    # correct submission — was graded "submitted": the partial wedge arm 4 exists
    # to refuse came back invisibly, because arms 1/2 only judge a submission when
    # it is the only one.
    wrong_pool = _tree([
        "async def g():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        f"    await {_OFF_LOOP}(_SOME_OTHER_POOL, _stamp_chain)",
    ])
    assert [n.lineno for n in _submitted_names(wrong_pool)] == [2]
    not_awaited = _tree([
        "async def g():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        f"    {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert [n.lineno for n in _submitted_names(not_awaited)] == [2]


def test_a_submission_must_resolve_to_a_definition_not_merely_a_name() -> None:
    """#14535: a matching NAME is not a submission — a DEFINING shape is.

    ⛔ THE FALSE PASS THIS CLOSES, AND BOTH HALVES OF ITS DIRECTION.
    `_unresolved_submissions`' docstring carries the measurement (a GREEN pin over
    a chain that runs nowhere). What needs a pin of its own is the DIRECTION of the
    resolution rule: a fix that simply rejected every attribute would close the
    false pass by over-blocking the legal refactor `_refers_to` blesses — the safe
    direction, but still a gate that mis-grades real code. So all three shapes are
    asserted here: an attribute NO class in the module defines REDs, a CLASS METHOD
    submitted by attribute stays GREEN, and a bare name bound only by a method REDs
    (it is a `NameError` at run time — the same hole one spelling over).

    ⛔ ROW (1) IS THE SHIPPED CHECKER'S OWN MEASURED OUTPUT, not a hypothetical: at
    the head this arm was added to, `_check_stamp_chain_off_loop` returned silently
    on that source. The assertion on `_off_loop_submissions` above the raise keeps
    the row honest — if the fixture stops being a shape arms 1-3 accept, the row
    would no longer prove that a name match alone is not enough, and it would pass
    for the wrong reason.
    """
    # (1) THE MEASURED FALSE PASS. The local `def` exists and is never submitted;
    #     `self._stamp_chain` satisfies every name-matching arm on its own.
    false_pass = _tree([
        "class Holder:",
        "    pass",
        "",
        "def _stamp_chain(point):",
        f"    {_STAMP_DOOR}(point)",
        "",
        "async def handler():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _off_loop_submissions(false_pass) == [
        (8, _OFF_LOOP_POOL, "_stamp_chain", True)
    ], (
        "the fixture stopped being a shape arms 1-3 accept, so the row below no "
        "longer proves that a matching name is not enough on its own")
    assert _unresolved_submissions(false_pass, {"_stamp_chain"}) == {
        8: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            false_pass, ast.unparse(false_pass), "attr-no-definition")

    # (2) THE NEGATIVE CONTROL: the legal class-method refactor stays GREEN. Without
    #     this row, "reject every attribute submission" would satisfy row (1).
    legal = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "async def handler(holder):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, holder._stamp_chain)",
    ])
    assert _unresolved_submissions(legal, {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(legal, ast.unparse(legal), "attr-defined")

    # (3) THE BARE SPELLING IS GRADED IN ITS OWN NAMESPACE: a name bound only by a
    #     METHOD is not a module-scope `def`, so handing it to the pool is a
    #     `NameError` — accepted here, it would re-open row (1) one spelling over.
    method_only = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "async def handler():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(method_only, {"_stamp_chain"}) == {
        6: "_stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            method_only, ast.unparse(method_only), "bare-method-only")

    # (4) THE SAME HOLE ONE NESTING LEVEL IN (review finding 1, P2 — this fixture was GREEN
    #     before the lexical rule). A `def` nested inside ANOTHER METHOD is textually inside a
    #     class body, so it binds in that method's local scope and nowhere else: a bare name at
    #     module scope is still a `NameError`. A rule that answers "is the spelling bound
    #     somewhere in the file" accepts it; a resolver does not.
    nested_in_a_method = _tree([
        "class Holder:",
        "    def m(self):",
        "        def _stamp_chain(point):",
        f"            {_STAMP_DOOR}(point)",
        "",
        "async def handler():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(
        nested_in_a_method, {"_stamp_chain"}) == {7: "_stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            nested_in_a_method, ast.unparse(nested_in_a_method),
            "bare-nested-in-a-method")

    # (5) AND THE LEXICAL RULE IS NOT "MODULE LEVEL ONLY": the SHIPPED shape — a `def` nested
    #     in the same function that submits it — must stay GREEN, because that is exactly how
    #     `hosted_api.py` writes it. Without this row, "only module-level defs resolve" would
    #     pass rows (1)-(4) and red the real module.
    nested_in_the_submitter = _tree([
        "async def handler(point):",
        "    def _stamp_chain(p):",
        f"        {_STAMP_DOOR}(p)",
        "",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(
        nested_in_the_submitter, {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(
        nested_in_the_submitter, ast.unparse(nested_in_the_submitter),
        "bare-nested-in-the-submitter")

    # (6) SAME SCOPE, WRONG ORDER (review finding 3, P3 — GREEN before the line rule). A `def`
    #     textually AFTER the submission is a local the compiler has already claimed, so the
    #     earlier reference raises `UnboundLocalError` at its own argument evaluation and the chain runs
    #     nowhere. "Same scope" is not "reaches it"; only the ORDER is missing, and it is
    #     strictly more accurate to grade it — a def after its use in one scope is never
    #     executable, so this cannot false-RED a correct tree.
    def_after_use = _tree([
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        "",
        "    def _stamp_chain(p):",
        f"        {_STAMP_DOOR}(p)",
    ])
    assert _unresolved_submissions(def_after_use, {"_stamp_chain"}) == {
        2: "_stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            def_after_use, ast.unparse(def_after_use), "def-after-use")

    # (7) THE RECEIVER DECIDES THE ATTRIBUTE LEG (review finding 4, P2 — GREEN before this
    #     row). `self._stamp_chain` from a class that does NOT define it was accepted because
    #     a SIBLING class defines a method by that name; at run time `self` has no such
    #     attribute, so the caller's argument evaluation raises `AttributeError` and the
    #     chain runs nowhere (that raise lands in the caller's own `except`, which logs the
    #     non-fatal warning — what is lost is the stamping).
    receiver_blind = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "class Impl:",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        receiver_blind, {"_stamp_chain"}) == {7: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            receiver_blind, ast.unparse(receiver_blind), "receiver-blind")

    # (8) …AND A LEGAL CLOSURE CAPTURE IS NOT A FALSE RED (review finding 5, P2 — RED before
    #     this row). A `def` in an ENCLOSING function is a closure cell the submission really
    #     reaches, so an equality test on the scope path refused it with "resolves to NO
    #     definition" — a false statement about a real definition.
    closure_capture = _tree([
        "def outer(point):",
        "    def _stamp_chain(p):",
        f"        {_STAMP_DOOR}(p)",
        "",
        "    async def inner():",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        "",
        "    return inner",
    ])
    assert _unresolved_submissions(closure_capture, {"_stamp_chain"}) == {}

    # (9) A CLASS-BODY `def` DOES NOT RESOLVE A BARE NAME (round-5 finding F1, P2 — GREEN before
    #     this row). A Python class block is not a closure scope, so a bare name inside that
    #     class's methods is a `NameError`; the prefix test alone resolved it.
    bare_from_a_class_body = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(
        bare_from_a_class_body, {"_stamp_chain"}) == {6: "_stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            bare_from_a_class_body, ast.unparse(bare_from_a_class_body),
            "bare-from-a-class-body")

    # (10) A `self` RECEIVER WITH NO ENCLOSING CLASS (round-5 finding F2, P2 — GREEN before this
    #      row). `self` is not bound at module scope, so the reference is a `NameError` however
    #      many classes happen to define the method name — and this is the SHAPE the PR's own
    #      measured mutant has (`_capture_session_impl` has no class path).
    selfish_outside_a_class = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        selfish_outside_a_class, {"_stamp_chain"}) == {6: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            selfish_outside_a_class, ast.unparse(selfish_outside_a_class),
            "selfish-outside-a-class")

    # (11) A `def` NESTED IN THE SUBMITTING METHOD IS A METHOD LOCAL AND MUST STAY GREEN
    #      (round-6 finding F1, P2 — RED before this row, i.e. a REGRESSION against the
    #      pre-PR gate). Requiring an empty class path refused it with "resolves to NO
    #      definition" — false about a real definition.
    method_local = _tree([
        "class Impl:",
        "    async def handler(self, point):",
        "        def _stamp_chain(p):",
        f"            {_STAMP_DOOR}(p)",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(method_local, {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(
        method_local, ast.unparse(method_local), "method-local")

    # (12) …WHILE A CROSS-CLASS SAME-NAME PATH MUST RED (round-6 F1's stated TRAP: a path of
    #      NAMES collapses `A.handler` and `B.handler`, so the naive fix to (11) turns this
    #      genuine `NameError` GREEN). The path is node-keyed, so the two do not collapse.
    cross_class = _tree([
        "class A:",
        "    async def handler(self, point):",
        "        def _stamp_chain(p):",
        f"            {_STAMP_DOOR}(p)",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        "",
        "class B:",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(cross_class, {"_stamp_chain"}) == {
        9: "_stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            cross_class, ast.unparse(cross_class), "cross-class")

    # (13) A MODULE-LEVEL `self` BINDING DOES NOT MAKE THE RECEIVER DECIDABLE (round-6 finding
    #      F2, P3 — GREEN before this row; RESTATED round-18/19, measured). ⛔ CORRECTED IN
    #      ROUND 20: this row pins the SUPERSEDED single-clause fallback
    #      (`receiver.id in module_level` ALONE, replaced in round 6), not the two-clause one
    #      round 18 removed — measured, restoring the single-clause read turns this row GREEN
    #      while the two-clause read leaves it RED. The two-clause fallback
    #      (`… and name in class_attrs`) is pinned by row (23) ONLY. Here `self = Holder()` is
    #      module-bound, `Holder` defines nothing, the module has its own `def _stamp_chain`,
    #      and the submission still REDs, because the literal `self`/`cls` leg consults the
    #      CLASS the body belongs to and nothing else. ⛔ Rows (10) and (13) ride the same
    #      final rule ("no enclosing class ⇒ refuse"), so the `Holder`/`self = Holder()` setup
    #      is INERT; it is kept because it is the fixture the superseded rule mis-resolved.
    module_self = _tree([
        "class Holder:",
        "    pass",
        "",
        "self = Holder()",
        "",
        "def _stamp_chain(point):",
        f"    {_STAMP_DOOR}(point)",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(module_self, {"_stamp_chain"}) == {
        10: "self._stamp_chain"}

    # (14) THE `module_level` LEG HAS A REDDENING MUTANT AT LAST (round-6/7 note, uncovered
    #      leg). A name bound by a module-level IMPORT resolves a bare-name submission — and
    #      dropping `module_level` from the bare leg turns this row RED, so that leg is no
    #      longer pinned by nothing.
    imported_chain = _tree([
        "from somewhere import _stamp_chain",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(imported_chain, {"_stamp_chain"}) == {}

    # (15) THE MODULE-WIDE ATTRIBUTE LEG HAS A REDDENING MUTANT (round-8 finding, P3, fail-open
    #      direction). Every fixture that reached this branch was the row-(2) GREEN control, so
    #      `resolves = True` there left the whole suite green. A non-`self` receiver whose name
    #      NO class in the module defines is an `AttributeError` at that submission's
    #      argument evaluation, in the caller.
    receiver_unbacked = _tree([
        "def _stamp_chain(point):",
        f"    {_STAMP_DOOR}(point)",
        "",
        "async def handler(holder, point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, holder._stamp_chain)",
    ])
    assert _unresolved_submissions(
        receiver_unbacked, {"_stamp_chain"}) == {5: "holder._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            receiver_unbacked, ast.unparse(receiver_unbacked), "receiver-unbacked")

    # (16) A MODULE-LEVEL ASSIGNMENT BINDS THE RECEIVER'S NAME (round-10 P3-1's SHAPE, but
    #      this is the ATTRIBUTE leg, not the `Assign` arm — corrected round 11). `holder` is a
    #      module-level assignment, so `holder._stamp_chain` resolves through
    #      `class_attrs`; the reddening mutant is the attribute leg's
    #      `resolves = name in class_attrs` → `False`, which reds this row and
    #      row (2). The shape is real: `sdk = _build_sdk()` at module scope is how several
    #      seams take their receiver, which is exactly what row (13) then grades further.
    module_assign_receiver = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "holder = Holder()",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, holder._stamp_chain)",
    ])
    assert _unresolved_submissions(module_assign_receiver, {"_stamp_chain"}) == {}

    # (17) A `def` IN AN ENCLOSING FUNCTION SCOPE, TEXTUALLY AFTER THE SUBMISSION, REDs
    #      (round-11 finding 1, P2, fail-open — measured GREEN before the order clause was
    #      applied to the prefix case). The closure cell exists from the moment `inner` is
    #      created but is EMPTY until `def _stamp_chain` executes, so `run(inner)` above it
    #      raises `NameError` at the submission's argument evaluation and the chain runs nowhere — the same
    #      silent-loss state row (6) closes one scope in. Row (8) is the GREEN control that
    #      keeps this from being "reject every closure".
    closure_captured_after_call = _tree([
        "def outer(point, run):",
        "    async def inner():",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        "",
        "    run(inner)",
        "",
        "    def _stamp_chain(p):",
        f"        {_STAMP_DOOR}(p)",
        "",
        "    return inner",
    ])
    assert _unresolved_submissions(
        closure_captured_after_call, {"_stamp_chain"}) == {3: "_stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            closure_captured_after_call,
            ast.unparse(closure_captured_after_call),
            "closure-captured-after-call")

    # (18) THE `Assign` ARM OF `module_level` HAS A REDDENING MUTANT (round-11 finding 2, P3 —
    #      round 10 claimed this arm was pinned by row (16), and that measurement was not
    #      taken). A module-level assignment binding a BARE name the submission uses: deleting
    #      the `Assign`/`AnnAssign` arm of the `module_level` collector turns this row RED
    #      (`{}` → `{4: '_stamp_chain'}`).
    module_assign_bare = _tree([
        "_stamp_chain = _build_chain()",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(module_assign_bare, {"_stamp_chain"}) == {}

    # (19) …AND A MODULE-LEVEL `def` IS IN PLACE ONCE THE MODULE BODY HAS FINISHED, so it
    #      resolves even when it is textually AFTER the submitting function — which is why
    #      `module_level` must keep its `def`/`async def` arm (round-11 finding 2, P3: round 10
    #      asserted this arm was reddened by rows (5)/(8)/(11), which it is not). Dropping the
    #      `def`/`async def` half of the `module_level.add(stmt.name)` arm turns this row RED,
    #      because the enclosing-scope prefix now consults the
    #      order clause and this `def` is behind the submission in the file. The row is TRUE
    #      for any call made AFTER import, which is every call `hosted_api.py` makes; a module
    #      that calls `handler` DURING its own body is the declared when-does-it-evaluate gap.
    module_def_after_the_submitter = _tree([
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        "",
        "def _stamp_chain(p):",
        f"    {_STAMP_DOOR}(p)",
    ])
    assert _unresolved_submissions(
        module_def_after_the_submitter, {"_stamp_chain"}) == {}

    # (21) A PLAIN DOTTED `import` BINDS ITS ROOT, NOT ITS LAST COMPONENT (round-12
    #      finding 2, P2, fail-open — measured with `symtable` on this host:
    #      `import pkg._stamp_chain` → module symbols `['pkg']`). The arm added the last
    #      component, so a bare-name submission of `_stamp_chain` resolved GREEN while the
    #      name is not bound at all. Taking the ROOT (`split(".")[0]`) turns this row RED;
    #      row (14) still keeps `from somewhere import …` GREEN, and the `asname` case is
    #      unchanged because an `asname` IS the binding (`import pkg._stamp_chain as sc`
    #      binds `sc`, measured with `symtable`) — `alias.name` is the binding in NEITHER
    #      dotted spelling, which is why the split has to pick the root.
    #      ⛔ ASSERTED ON THE RESOLVER ALONE, like row (14): a module with NO definition of
    #      the name trips the earlier "the stamp chain moved" arm instead, so the full
    #      checker's message here would grade that arm rather than this one.
    dotted_plain_import = _tree([
        "import somewhere._stamp_chain",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(
        dotted_plain_import, {"_stamp_chain"}) == {4: "_stamp_chain"}

    # …and the `asname` spelling of the SAME import is a real binding, so the row is about
    # the root rule and not about dotted imports as a class.
    dotted_import_aliased = _tree([
        "import somewhere._stamp_chain as _stamp_chain",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(dotted_import_aliased, {"_stamp_chain"}) == {}

    # (22) AN ANNOTATED ASSIGNMENT BINDS, AN ANNOTATION ALONE DOES NOT (round-13 findings
    #      1 and 2, P2/P3, measured): `x: T = v` is a module-level binding; `x: T` performs
    #      no assignment (PEP 526 — `exec("x: T")` leaves an empty namespace), so it must not
    #      resolve. BOTH halves are needed, and they pin different edits: deleting the
    #      `AnnAssign` arm turns the WITH-value row RED, and dropping `and stmt.value is not
    #      None` turns the annotation-only row RED. Before this row no fixture in the file
    #      contained an annotated statement at all — which is how the annotation-only half
    #      stayed green.
    annotated_assignment = _tree([
        "_stamp_chain: object = _build_chain()",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(annotated_assignment, {"_stamp_chain"}) == {}

    annotation_only = _tree([
        "_stamp_chain: object",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(
        annotation_only, {"_stamp_chain"}) == {4: "_stamp_chain"}

    # (20) …AND SO IS A MODULE-LEVEL `class` (round-10 P3-1's stated reason was that no row
    #      could red the `ClassDef` arm; it is expressible — the submission lives in a
    #      function, which is where every submission actually lives). The arm's contract is
    #      "is this name BOUND at module level", and a `class` is a binding; dropping the
    #      `ClassDef` half of the `module_level.add(stmt.name)` arm turns this row RED. The
    #      class is given `__call__` so the shape is the
    #      one the leg claims (a callable name bound at module level), not nonsense code.
    module_class_bound = _tree([
        "class _stamp_chain:",
        "    def __call__(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert _unresolved_submissions(module_class_bound, {"_stamp_chain"}) == {}

    # (23) …AND WITH NO ENCLOSING CLASS THE `self`/`cls` LEG REFUSES RATHER THAN CONSULTING A
    #      SIBLING CLASS (round-18 finding, P1, measured GREEN before this row). `self` IS
    #      module-bound here, and `Other` — a DIFFERENT class — defines the method name, so
    #      the removed fallback (`receiver.id in module_level` AND the name in the
    #      module-wide `class_attrs`) resolved it; `Holder()` has no `_stamp_chain`, so the
    #      submission raised `AttributeError` at the caller's argument evaluation and the
    #      chain ran nowhere while the pin reported PASS. ⛔ ROW (13) IS NOT ITS DISTINGUISHING
    #      FEATURE (round-19, measured): after the fallback was removed both rows are decided by
    #      "no enclosing class ⇒ refuse", so the SECOND class is not what makes this RED — it is
    #      kept because it is the shape the round-18 finding was measured on, and because it
    #      would go GREEN again the moment the fallback (or any module-wide `class_attrs` read on
    #      this leg) came back. ⛔ THIS IS THE ROW THAT PINS THE REMOVED TWO-CLAUSE FALLBACK
    #      (round-20, measured): restoring `receiver.id in module_level and name in
    #      class_attrs` leaves row (13) RED and turns THIS row `{}`; row (13) pins the earlier
    #      single-clause version. The reddening mutant is restoring the fallback (this row goes
    #      `{}` and the raise stops firing).
    module_self_sibling_decoy = _tree([
        "class Holder:",
        "    pass",
        "",
        "class Other:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "self = Holder()",
        "",
        "async def handler(point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        module_self_sibling_decoy, {"_stamp_chain"}) == {11: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            module_self_sibling_decoy,
            ast.unparse(module_self_sibling_decoy),
            "module-self-sibling-decoy")

    # (24) A METHOD DEFINED UNDER A CONDITIONAL IN A CLASS BODY REDs — DECLARED, NOT WIDENED
    #      (round-18 finding 2, P3, measured). `methods_of_class` reads the class body's
    #      DIRECT statements only, so `if flag: def _stamp_chain…` is not a method this walk
    #      can see, even though it resolves when the branch runs. Widening it needs the
    #      same branch dataflow the module-level conditional `def` is declared out of scope
    #      for — and guessing the branch taken is the false-GREEN direction. Pinned as RED so
    #      that widening it later is a deliberate act (this row reds) and the over-block lives
    #      where the walk does, not only in a docstring.
    conditional_method = _tree([
        "class Impl:",
        "    if flag:",
        "        def _stamp_chain(self, point):",
        f"            {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        conditional_method, {"_stamp_chain"}) == {7: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            conditional_method, ast.unparse(conditional_method),
            "conditional-method")

    # (25) A CLASS ATTRIBUTE HOLDING THE CALLABLE IS ITS OWN SHAPE, AND ITS OWN PIN (review
    #      finding, P2, measured). The resolver's round-18 paragraph originally bundled it with
    #      row (24)'s conditional `def` and called both "pinned as RED by row (24)"; it was not.
    #      Measured: widening `methods_of_class` to also collect class-body `Assign` targets —
    #      the plausible incremental fix for this half — left the whole file GREEN (128/128)
    #      with row (24) still red, i.e. that widening was SILENT, which is the one property a
    #      pin exists to refuse. This row is the only one that reds on it. ⛔ AND IT IS AN
    #      OVER-BLOCK, NOT A CORRECT RED: `_stamp_chain = _build()` is UNCONDITIONAL (no branch
    #      to guess) and `Impl()._stamp_chain` resolves at run time, so this is the same family
    #      as bases and `__init__`-assigned attributes — the walk sees class-body METHODS, not
    #      arbitrary class-body bindings. Asserted on the RESOLVER alone, like rows (14)/(21):
    #      the module has no `def _stamp_chain`, so the full checker would trip the earlier
    #      "the stamp chain moved" arm and grade THAT arm's message instead of this one.
    class_attribute_callable = _tree([
        "class Impl:",
        "    _stamp_chain = _build()",
        "",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        class_attribute_callable, {"_stamp_chain"}) == {5: "self._stamp_chain"}

    # (26) THE CLASS-SCOPED `self`/`cls` LEG NEEDS A GREEN PIN OF ITS OWN (round-18 finding,
    #      P2, measured). Every other fixture that spells `self._stamp_chain` asserts RED, and
    #      row (2) — the control the leg's comment leans on — spells a `holder` receiver,
    #      which never enters this branch at all. Measured: replacing the branch with
    #      `resolves = False` ("refuse every literal `self`/`cls` attribute submission", the
    #      over-block that cannot pass as the fix) left the whole suite at 128 passed. Both
    #      legal spellings are asserted here — the instance method, and the
    #      `classmethod`/`cls` one — so a future NARROWING on this leg cannot land silently.
    #      ⛔ THIS ROW DOES NOT CATCH A WIDENING (round-19, measured): mutating the leg to
    #      `resolves = True` leaves both asserts here GREEN, because a GREEN pin can only see a
    #      refusal. The widening IS caught — by row (1), whose attribute fixture asserts RED, and
    #      by the arm-3b mutant `submission-spells-an-attribute-no-class-defines` (measured: both
    #      fail under `resolves = True`). Do not read this row as the widening pin.
    legal_self_submission = _tree([
        "class Impl:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(legal_self_submission, {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(
        legal_self_submission, ast.unparse(legal_self_submission), "legal-self")

    legal_cls_submission = _tree([
        "class Impl:",
        "    @classmethod",
        "    def _stamp_chain(cls, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    @classmethod",
        "    async def handler(cls, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, cls._stamp_chain)",
    ])
    assert _unresolved_submissions(legal_cls_submission, {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(
        legal_cls_submission, ast.unparse(legal_cls_submission), "legal-cls")

    # (27) …AND THE RECEIVER MUST BE BOUND, NOT MERELY SPELLED (round-20 finding, P2, measured
    #      GREEN before this row). A `@staticmethod` handler has no `self`, so spelling it is a
    #      `NameError` at the submission's argument evaluation however many classes define the
    #      method name — and the class-scoped leg, which decides on "the enclosing class
    #      defines this method", had no way to see that. ⛔ THE HANDLER DECLARES `self` ON
    #      PURPOSE (round-21 finding, P2): the first cut took `handler(point)`, where the
    #      PARAMETER clause already fires, so the `is_static` clause was pinned by nothing —
    #      deleting it left the file at 128 passed while this shape measured `{}`. With
    #      `handler(self, point)` the parameter is the receiver and only `@staticmethod` can
    #      refuse, so deleting the `is_static` disjunct now reds this row (measured).
    static_handler_spells_self = _tree([
        "class Impl:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    @staticmethod",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        static_handler_spells_self, {"_stamp_chain"}) == {7: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            static_handler_spells_self,
            ast.unparse(static_handler_spells_self),
            "static-handler-spells-self")

    # (28) …AND IT IS NOT RE-BOUND IN A NESTED SCOPE EITHER (round-20 finding, P2, measured
    #      GREEN before this row). A nested function whose own parameter is called `self`
    #      shadows the method's receiver, so the submission reads THAT object — and no class
    #      has to define the method for the sibling leg to accept it. Both shapes above ran
    #      nowhere while the pin reported PASS.
    nested_rebinds_self = _tree([
        "class Impl:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self):",
        "        async def helper(self):",
        f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        "        await helper(object())",
    ])
    assert _unresolved_submissions(
        nested_rebinds_self, {"_stamp_chain"}) == {7: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            nested_rebinds_self, ast.unparse(nested_rebinds_self),
            "nested-rebinds-self")

    # (29) …AND A RECEIVER REBOUND IN THE METHOD'S OWN BODY IS NOT THE CLASS'S INSTANCE
    #      EITHER (round-20, P2, measured GREEN before `_receiver_is_bound` looked at the
    #      body — and GREEN again on the first cut of this fix, which subtracted the
    #      parameter set from the body bindings and thereby erased the very store it was
    #      looking for). `self = point` and `for self in …` both make the submission read
    #      THAT object, so no class needs to define anything for the run to raise; the
    #      `for` row's LEGAL twin (`for point in points`) stays GREEN below, so the check is
    #      about the receiver's name and not about loops.
    rebound_in_the_method = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        "        self = point",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        rebound_in_the_method, {"_stamp_chain"}) == {7: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            rebound_in_the_method, ast.unparse(rebound_in_the_method),
            "rebound-in-the-method")

    rebound_for_target = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, points):",
        "        for self in points:",
        f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        rebound_for_target, {"_stamp_chain"}) == {7: "self._stamp_chain"}

    # (35) THE "FIRST PARAMETER IS NOT THE RECEIVER" CLAUSE HAS ITS OWN ROW (review finding, P2,
    #      measured). `async def handler(me)` with `self._stamp_chain` submitted is a measured
    #      `NameError` at run time (`self` is not defined). Before this row the
    #      `params[0] != receiver` disjunct had no reddening mutant of its own: every other
    #      fixture spells `self` first, so reducing the guard to `if is_static:` left the suite
    #      at 128 passed while this shape ran nowhere. The mutant here is that disjunct; this
    #      row is what reds it (`assert {} == {6: 'self._stamp_chain'}`). ⛔ NUMBERED 35, NOT
    #      30-34: those labels are already taken by other arms (that is why the first cut of
    #      this row collided with two existing (30)/(31) rows and had to be renumbered) — the
    #      placement here is by subject, not by number, exactly as (21)/(22) sit before (20).
    method_first_param_is_not_the_receiver = _tree([
        "class Impl:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(me):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        method_first_param_is_not_the_receiver, {"_stamp_chain"}) == {
            6: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            method_first_param_is_not_the_receiver,
            ast.unparse(method_first_param_is_not_the_receiver),
            "method-first-param-is-not-the-receiver")

    legal_loop_over_points = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, points):",
        "        for point in points:",
        f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        legal_loop_over_points, {"_stamp_chain"}) == {}

    # (42) A DECORATED METHOD IS NOT A KNOWN CALLABLE (round-20 finding, P2, fail-open —
    #      measured GREEN at this head before the decorator check existed). The sets carry
    #      NAMES and a decorator replaces the name's VALUE: `@property` makes
    #      `self._stamp_chain` the property's RESULT — not callable, and its body runs during
    #      argument evaluation ON THE CALLER'S THREAD, which is the #13722 wedge — and an
    #      arbitrary decorator may return a wrapper, a coroutine function or `None`. Both
    #      were GREEN while the run raised `TypeError` / never ran the chain. The decorator is
    #      STATICALLY VISIBLE, so this is refused rather than declared: only `classmethod` and
    #      `staticmethod` keep the bound name a plain callable, and row (26) still pins the
    #      `classmethod` spelling GREEN. ⛔ THE GATE FEEDS TWO SETS AND EACH HAS ITS OWN
    #      MUTANT: dropping it from `methods_of_class` greens the two `self` fixtures just
    #      below (row 42); dropping it from `class_methods` — which `class_attrs`, the
    #      MODULE-WIDE attribute leg, is derived from — greens only the `holder` fixture, so
    #      that one is asserted here too or the wider leg would re-open silently. Its two
    #      FREE-FUNCTION call sites (`module_level`, `def_scopes`) are row (44)'s.
    for decorated, label in (
        ("@property", "property"),
        ("@make_sync", "custom-decorator"),
    ):
        decorated_method = _tree([
            "class Holder:",
            f"    {decorated}",
            "    def _stamp_chain(self, point):",
            f"        {_STAMP_DOOR}(point)",
            "",
            "    async def handler(self, point):",
            f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        ])
        assert _unresolved_submissions(
            decorated_method, {"_stamp_chain"}) == {7: "self._stamp_chain"}, label
        with pytest.raises(AssertionError, match="resolves to NO definition"):
            _check_stamp_chain_off_loop(
                decorated_method, ast.unparse(decorated_method), label)

    # …and the two decorators whose effect the walk DOES know stay GREEN, so the rule is
    # about the VALUE the decorator leaves behind and not about decorators as a class.
    for preserving in ("@classmethod", "@staticmethod"):
        preserved_method = _tree([
            "class Holder:",
            f"    {preserving}",
            "    def _stamp_chain(self, point):",
            f"        {_STAMP_DOOR}(point)",
            "",
            "    async def handler(self, point):",
            f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        ])
        assert _unresolved_submissions(
            preserved_method, {"_stamp_chain"}) == {}, preserving

    # …and the MODULE-WIDE attribute leg reads the same gate through `class_attrs` (derived
    # from `class_methods`), so a decorated method behind a NON-`self` receiver is refused
    # there as well. Measured: deleting the gate from `class_methods` alone leaves every
    # other decorator row GREEN, so without this fixture that arm is unpinned.
    decorated_module_wide = _tree([
        "class Holder:",
        "    @make_sync",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "async def handler(holder, point):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, holder._stamp_chain)",
    ])
    assert _unresolved_submissions(
        decorated_module_wide, {"_stamp_chain"}) == {7: "holder._stamp_chain"}

    # (30) …INCLUDING A `match` CAPTURE, WHICH IS NOT A `Store` NAME (round-21 finding, P2,
    #      measured GREEN before this row). `case _ as self:` re-binds the receiver in the
    #      enclosing FUNCTION scope, so the submission reads that object while the pin said
    #      the definition resolved. `ast.MatchAs.name` is a STRING — like
    #      `ExceptHandler.name`, which the collector already special-cased — so an
    #      `ast.Name(Store)` walk misses it. Deleting the `MatchAs`/`MatchStar`/`MatchMapping`
    #      arm reds this row.
    match_capture_rebinds_self = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, kind):",
        "        match kind:",
        "            case _ as self:",
        f"                await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(
        match_capture_rebinds_self, {"_stamp_chain"}) == {8: "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            match_capture_rebinds_self, ast.unparse(match_capture_rebinds_self),
            "match-capture-rebinds-self")

    # (31) …AND A `global self` MOVES THE NAME OFF THE INSTANCE WITHOUT BINDING IT (round-21
    #      finding, P3, measured GREEN). Nothing is `Store`d, so the collector missed it;
    #      the submission then reads the MODULE binding at run time. ⛔ ONLY THE `Global`
    #      ARM IS NAMED: there is no `ast.Nonlocal` in the collector, deliberately —
    #      `nonlocal self` re-binds to the ENCLOSING function's `self`, which IS the
    #      instance, so collecting it refused legal code (row (37) pins that GREEN).
    #      Deleting the `Global` arm reds this row, and re-adding a `Nonlocal` arm reds
    #      (37) — the two directions have a row each, and this sentence named only one of
    #      them before (round-12 finding 4, P2).
    global_rebinds_self = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self):",
        "        async def helper():",
        "            global self",
        f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        "        await helper()",
    ])
    assert _unresolved_submissions(
        global_rebinds_self, {"_stamp_chain"}) == {8: "self._stamp_chain"}

    # (32) …BUT A COMPREHENSION TARGET IS ITS OWN SCOPE AND MUST STAY GREEN (round-21
    #      finding, P3, measured RED before this row): `[self for self in points]` leaves the
    #      METHOD's `self` untouched, so collecting that target as a binding was a false RED
    #      on ordinary legal code — the direction this file treats as a bug, not as caution.
    comprehension_target = _tree([
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, points):",
        "        names = [self for self in points]",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(comprehension_target, {"_stamp_chain"}) == {}

    # (33) …AND THE METHOD IS THE FUNCTION AFTER THE CLASS, NOT THE OUTERMOST ON THE PATH
    #      (round-21 finding, P2, measured as a FALSE RED before this row): a class nested in
    #      a factory function carries the factory first, and reading `fns[0]` graded the
    #      FACTORY's first parameter — so ordinary legal trees were refused with "resolves to
    #      NO definition". Both nestings are legal code and both must stay GREEN; changing
    #      the attribution back to `fns[0]` reds this row.
    class_in_a_factory = _tree([
        "def make_impl():",
        "    class Impl:",
        "        def _stamp_chain(self, point):",
        f"            {_STAMP_DOOR}(point)",
        "",
        "        async def handler(self, point):",
        f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        "    return Impl",
    ])
    assert _unresolved_submissions(class_in_a_factory, {"_stamp_chain"}) == {}

    class_in_a_method = _tree([
        "class Outer:",
        "    async def h(self):",
        "        class Impl:",
        "            def _stamp_chain(self, point):",
        f"                {_STAMP_DOOR}(point)",
        "",
        "            async def go(self, point):",
        f"                await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ])
    assert _unresolved_submissions(class_in_a_method, {"_stamp_chain"}) == {}

    # (34) AN ANNOTATION WITH NO VALUE BINDS NOTHING HERE EITHER (round-22 finding, P2,
    #      measured RED before this row): `self: object` performs no assignment (PEP 526), so
    #      collecting its `Store`-shaped target refused an idiomatic legal method. The rule is
    #      the same one row (22) applies at module level; removing the `AnnAssign`-without-
    #      value guard from `_own_bindings` reds this row.
    def _sub_line(lines: list[str]) -> int:
        return next(i for i, line in enumerate(lines, 1) if _OFF_LOOP in line)

    annotated_only_receiver = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        "        self: object",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ]
    assert _unresolved_submissions(
        _tree(annotated_only_receiver), {"_stamp_chain"}) == {}

    # (43) THE RECEIVER MUST BE A POSITIONAL PARAMETER (round-22 finding, P2, measured GREEN
    #      before this row): `*, self` and `**self` make `self` a keyword/`dict`, not the
    #      instance, so the submission fails at run time while a full parameter list read the
    #      name as "first". Narrowing the test to the POSITIONAL parameters reds both rows;
    #      widening it back to every parameter greens them.
    kwonly_receiver = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(*, self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ]
    assert _unresolved_submissions(_tree(kwonly_receiver), {"_stamp_chain"}) == {
        _sub_line(kwonly_receiver): "self._stamp_chain"}

    kwargs_receiver = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(**self):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ]
    assert _unresolved_submissions(_tree(kwargs_receiver), {"_stamp_chain"}) == {
        _sub_line(kwargs_receiver): "self._stamp_chain"}

    # (36) …AND THE "FIRST PARAMETER IS NOT THE RECEIVER" CLAUSE NEEDS ITS OWN ROW (round-22
    #      finding, P2, measured: deleting that clause left the suite at 128 passed, because
    #      row (27) had been re-pointed at the `@staticmethod` clause). A method whose first
    #      parameter is something else cannot have the receiver bound by it.
    first_param_is_not_the_receiver = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(holder, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ]
    assert _unresolved_submissions(
        _tree(first_param_is_not_the_receiver), {"_stamp_chain"}) == {
            _sub_line(first_param_is_not_the_receiver): "self._stamp_chain"}

    # (37) …WHILE `nonlocal self` RE-BINDS TO THE ENCLOSING FUNCTION'S `self`, WHICH IS THE
    #      INSTANCE (round-22 finding, P3, measured RED before this row): treating `nonlocal`
    #      like `global` refused a legal shape. Collecting `Global` only reds nothing else —
    #      row (31) still pins the `global` arm, which is the ONLY arm the collector carries
    #      (`grep -c 'ast\.Nonlocal'` on this file is 0, deliberately: see `_own_bindings`).
    nonlocal_receiver = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        "        async def helper():",
        "            nonlocal self",
        f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        "        await helper()",
    ]
    assert _unresolved_submissions(_tree(nonlocal_receiver), {"_stamp_chain"}) == {}

    # (38) EVERY COLLECTOR FORM THE DOCSTRING NAMES IS PINNED (round-22 finding, P3, then
    #      round-23, P3, which measured FOUR of them still unpinned: `MatchStar`, a nested
    #      `ClassDef` named `self`, a comprehension-scoped walrus, and the annotation walk —
    #      deleting any of those clauses left the suite at 128 passed). Each fixture binds the
    #      receiver, so each must RED on the resolver alone; the four round-23 forms are in
    #      the list below.
    collector_forms: list[list[str]] = [
        [  # `import … as`
            "        import os as self",
        ],
        [  # `except … as`
            "        try:",
            "            pass",
            "        except Exception as self:",
            f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        ],
        [  # `del`
            "        del self",
        ],
        [  # walrus
            "        (self := point)",
        ],
        [  # `match` mapping rest
            "        match point:",
            "            case {**self}:",
            f"                await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        ],
        [  # a nested def NAMED `self`
            "        def self():",
            "            pass",
        ],
        [  # a nested CLASS named `self`
            "        class self:",
            "            pass",
        ],
        [  # `match` sequence star capture
            "        match point:",
            "            case [*self]:",
            "                pass",
        ],
        [  # a WALRUS inside a comprehension binds outward, so it counts
            "        xs = [(self := p) for p in point]",
        ],
        [  # a WALRUS inside an ANNOTATION — the annotation walk is a collector too
            "        self: Annotated[int, (self := point)]",
        ],
    ]
    for body in collector_forms:
        lines = [
            "class Holder:",
            "    def _stamp_chain(self, point):",
            f"        {_STAMP_DOOR}(point)",
            "",
            "    async def handler(self, point):",
            *body,
        ]
        if not any(_OFF_LOOP in line for line in lines):
            lines.append(
                f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)")
        assert _unresolved_submissions(_tree(lines), {"_stamp_chain"}) == {
            _sub_line(lines): "self._stamp_chain"}, body

    # (39) …AND A REBINDING ANYWHERE IN THE METHOD REFUSES, ORDER-INSENSITIVELY — DECLARED
    #      FRICTION (round-23 finding, P2, measured GREEN in a LOOP before this row).
    #      Straight-line order made `await …; self = point` legal, and that was WRONG inside
    #      a `for`/`while` body: the second iteration submits the rebound object (measured:
    #      full checker silent, `exec` raising `AttributeError` at the submission's own
    #      argument evaluation). The conservative rule costs the later-rebinding shape — the
    #      author renames or hoists — and buys the repeated-block case; reintroducing a line
    #      comparison reds this row.
    rebind_after_the_submission = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        "        self = point",
    ]
    assert _unresolved_submissions(
        _tree(rebind_after_the_submission), {"_stamp_chain"}) == {
            _sub_line(rebind_after_the_submission): "self._stamp_chain"}

    # (40) …INCLUDING THE LOOP CASE THE ORDER RULE MISSED (round-23 finding, P2, measured
    #      GREEN end-to-end before this row): the submission sits in a `for` body and the
    #      rebinding follows it, so iteration 2 hands the pool a non-instance.
    rebind_inside_a_loop = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        "        for _ in range(2):",
        f"            await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
        "            self = point",
    ]
    assert _unresolved_submissions(
        _tree(rebind_inside_a_loop), {"_stamp_chain"}) == {
            _sub_line(rebind_inside_a_loop): "self._stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            _tree(rebind_inside_a_loop), ast.unparse(_tree(rebind_inside_a_loop)),
            "rebind-inside-a-loop")

    # (41) …AND A WALRUS INSIDE A LAMBDA BINDS THE LAMBDA, NOT THE METHOD (round-23 finding,
    #      P3, measured RED before this row): a lambda is its own scope, so attributing its
    #      walrus to the method refused a legal submission.
    lambda_scope_walrus = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, point):",
        "        f = lambda: (self := point)",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ]
    assert _unresolved_submissions(_tree(lambda_scope_walrus), {"_stamp_chain"}) == {}

    # (44) A DECORATED FREE FUNCTION IS NOT A KNOWN CALLABLE EITHER (round-12 finding 1,
    #      P2, FAIL-OPEN — measured GREEN at this head before the gate was widened).
    #      `_is_plain_callable` was consulted only in the TWO CLASS SETS, so a
    #      decorated MODULE-LEVEL `def` (the `module_level.add(stmt.name)` arm) and a
    #      decorated `def` NESTED in the submitting function (`def_scopes`) both kept
    #      resolving — the decorator replaces the name's VALUE, so `@_kill` returning
    #      `None` (or `@contextlib.contextmanager`) left the pool a non-chain callable
    #      while the pin stayed GREEN. Same harm as row (42), one binding form over.
    #      Deleting the gate from `module_level` reds the module-level fixtures below;
    #      deleting it from `def_scopes` reds the nested one.
    for decorator in ("@_kill", "@contextlib.contextmanager"):
        decorated_free_def = [
            "def _kill(fn):",
            "    return None",
            decorator,
            "def _stamp_chain(point):",
            f"    {_STAMP_DOOR}(point)",
            "",
            "async def handler(point):",
            f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        ]
        assert _unresolved_submissions(
            _tree(decorated_free_def), {"_stamp_chain"}) == {
                _sub_line(decorated_free_def): "_stamp_chain"}, decorator
        with pytest.raises(AssertionError, match="resolves to NO definition"):
            _check_stamp_chain_off_loop(
                _tree(decorated_free_def), ast.unparse(_tree(decorated_free_def)),
                f"decorated-free-def-{decorator.lstrip('@')}")

    decorated_nested_def = [
        "def _kill(fn):",
        "    return None",
        "async def handler(point):",
        "    @_kill",
        "    def _stamp_chain(p):",
        f"        {_STAMP_DOOR}(p)",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ]
    assert _unresolved_submissions(
        _tree(decorated_nested_def), {"_stamp_chain"}) == {
            _sub_line(decorated_nested_def): "_stamp_chain"}
    with pytest.raises(AssertionError, match="resolves to NO definition"):
        _check_stamp_chain_off_loop(
            _tree(decorated_nested_def), ast.unparse(_tree(decorated_nested_def)),
            "decorated-nested-def")

    # …and the SAME fixtures WITHOUT the decorator stay GREEN, so the row is about the
    # decorator and not about the shape (row (19) already pins the module-level `def`;
    # this is the nested half, so a widened gate cannot pass itself by refusing all defs).
    undecorated_nested_def = [
        "async def handler(point):",
        "    def _stamp_chain(p):",
        f"        {_STAMP_DOOR}(p)",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ]
    assert _unresolved_submissions(
        _tree(undecorated_nested_def), {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(
        _tree(undecorated_nested_def), ast.unparse(_tree(undecorated_nested_def)),
        "undecorated-nested-def")

    # (45) …AND THE RECEIVER MAY BE POSITIONAL-ONLY (round-12 finding 2, P2, measured: the
    #      `posonlyargs` half of `_positional_names` had NO row that reds its deletion —
    #      replacing the return with `[p.arg for p in a.args]` left the suite at 128
    #      passed). `async def handler(self, /, point)` is ordinary legal code, and on the
    #      mutant `positional[0]` becomes `point`, so the receiver clause refuses it — a
    #      false RED, the direction this file treats as a bug. Both fixtures below red on
    #      that mutation; neither depends on any other arm.
    positional_only_receiver = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, /, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ]
    assert _unresolved_submissions(
        _tree(positional_only_receiver), {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(
        _tree(positional_only_receiver), ast.unparse(_tree(positional_only_receiver)),
        "positional-only-receiver")

    positional_only_receiver_among_posonly = [
        "class Holder:",
        "    def _stamp_chain(self, point):",
        f"        {_STAMP_DOOR}(point)",
        "",
        "    async def handler(self, extra, /, point):",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, self._stamp_chain)",
    ]
    assert _unresolved_submissions(
        _tree(positional_only_receiver_among_posonly), {"_stamp_chain"}) == {}
    _check_stamp_chain_off_loop(
        _tree(positional_only_receiver_among_posonly),
        ast.unparse(_tree(positional_only_receiver_among_posonly)),
        "positional-only-receiver-among-posonly")


def test_the_submission_callee_spelling_is_declared_not_silently_widened() -> None:
    """The submission CALLEE is a bare name — declared, and pinned in BOTH directions.

    ⛔ THE DECLARATION `_off_loop_submissions`' docstring now states, measured
    rather than asserted in prose. The arm's own words say the owner "must be
    handed to `_run_off_loop(_CAPTURE_EXECUTOR, …)`" without naming a spelling, so
    a reader infers the attribute form counts; it does not, and it is NOT widened
    here because a same-named attribute would then satisfy "submitted" for a
    local `def` never handed to the pool — the fail-open #14535 owned for the `fn`
    argument, which `_unresolved_submissions` now closes by requiring a spelling to
    resolve to a definition. Widening the callee would spread that exposure to a
    second site; it is refused here and `fn` is graded instead.

    ⛔ AND THE RESIDUAL IS THE SAFE DIRECTION (measured): the attribute-spelled
    callee is invisible to `_submitted_names` too, so arm 1 REDs — a false RED on
    a legal refactor, which is friction, not silent loss. This row exists so that
    widening the callee later is a deliberate act (it reds here) instead of a
    silent one, and so the residual lives where the walk does rather than only in
    an issue.
    """
    attribute_callee = _tree([
        "def _stamp_chain(point):",
        f"    {_STAMP_DOOR}(point)",
        "",
        "async def handler():",
        f"    await hosted_api.{_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    # The declaration: the attribute-spelled CALLEE is outside the population…
    assert _off_loop_submissions(attribute_callee) == []
    assert _submitted_names(attribute_callee) == []
    # …so arm 1 fires — a false RED, never a silent pass.
    with pytest.raises(AssertionError, match="ever submits to"):
        _check_stamp_chain_off_loop(
            attribute_callee, ast.unparse(attribute_callee), "attr-callee")

    # …while the BARE spelling of the same source IS the legal submission, so the
    # declaration above is about the spelling and not about the fixture.
    bare_callee = _tree([
        "def _stamp_chain(point):",
        f"    {_STAMP_DOOR}(point)",
        "",
        "async def handler():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
    ])
    assert len(_off_loop_submissions(bare_callee)) == 1
    _check_stamp_chain_off_loop(bare_callee, ast.unparse(bare_callee), "bare-callee")


def test_the_door_arm_grades_every_spelling_the_call_resolver_accepts() -> None:
    """The door is graded in BOTH call spellings `_callable_name` resolves.

    ⛔ THE PIN `c3955990` LACKED (measured). That commit widened `_stamp_calls` from
    `isinstance(node.func, ast.Name)` to `_callable_name(node.func) == _STAMP_DOOR`,
    so `hosted_api._stamp_capture_provenance(…)` is graded instead of falling out of
    the population — a real fail-open, because `_off_loop_submissions` accepted that
    shape all along. But its only population was the real `hosted_api.py`, whose
    four door calls are ALL bare-name call positions, so the widening was
    observable nowhere: reverting it left `84 passed`, i.e. the fail-open could be
    re-opened with nothing red. These sources are the population the module cannot
    supply (same idiom as `test_the_arms_agree_on_what_a_reference_is`).
    """
    graded = _tree([
        "async def g(holder, hosted_api):",
        f"    {_STAMP_DOOR}()",
        f"    holder.{_STAMP_DOOR}()",
        f"    hosted_api.{_STAMP_DOOR}()",
    ])
    # ONE resolver, THREE graded spellings — two are attributes, which the
    # pre-`c3955990` walk dropped from the population entirely.
    assert len(_stamp_calls(graded)) == 3
    assert _door_references_outside_call_position(graded) == {}

    # …and a door the resolver does NOT grade reds: bound to a variable, and read
    # as `.__call__`. These are the shapes this arm exists for.
    rebound = _tree([
        "async def g():",
        f"    _prov = {_STAMP_DOOR}",
        "    _prov()",
    ])
    assert _door_references_outside_call_position(rebound) == {2: "Name"}
    # ⛔ AND THE SAME REBIND IN THE ATTRIBUTE SPELLING, which is a separate row on
    # purpose: this function's docstring says it is "LIFTED OUT OF THE TEST SO IT
    # CAN BE MEASURED", so a Name-only reader of it must be observably wrong here —
    # narrowing the call site above to `isinstance(node, ast.Name)` left every
    # other row green (`92 passed`), i.e. the attribute alias of the door could
    # have re-opened a measured fail-open with nothing red.
    rebound_attr = _tree([
        "async def g(holder):",
        f"    _prov = holder.{_STAMP_DOOR}",
        "    _prov()",
    ])
    assert _door_references_outside_call_position(rebound_attr) == {2: "Attribute"}
    as_call_dunder = _tree([
        "async def g():",
        f"    {_STAMP_DOOR}.__call__()",
    ])
    assert _door_references_outside_call_position(as_call_dunder) == {2: "Name"}

    # ⛔ THE NEGATIVE CONTROL, so the arm is not over-read: a callee built from a
    # STRING is no Name/Attribute node at all, so it stays outside this walk by
    # construction and is caught only by the mention count's fold (the run-time
    # compositions are #14528's). Widening the boundary past this would red the
    # plausible refactor, which is the defect class this PR removes.
    string_built = _tree([
        "async def g(mod):",
        f'    getattr(mod, "{_STAMP_DOOR}")()',
    ])
    assert _door_references_outside_call_position(string_built) == {}


def test_a_string_built_callable_is_the_string_arm_that_sees_it() -> None:
    """The reference walk is blind to a split literal BY DESIGN — the fold sees it.

    Encodes the DIVISION OF LABOUR between the two arms, which was previously only
    stated in comments: `getattr(holder, "_stamp_" + "chain")()` is invisible to
    `_off_loop_references` (it walks Name/Attribute nodes) and is caught only
    because the string arm folds the constant. Deleting the fold turns the second
    assertion into `[]` while the first still passes, so the blind spot cannot
    silently widen (review P3, closed at `1d59c806`; the residual run-time
    compositions remain declared and are #14528's to close).
    """
    tree = _tree([
        "async def g(holder):",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, _stamp_chain)",
        '    getattr(holder, "_stamp_" + "chain")()',
    ])
    # the walk sees only the legal submission…
    assert _off_loop_references(tree, "_stamp_chain") == [(2, True)]
    # …and the fold is what makes the assembled spelling visible at all.
    assert [
        node.lineno for node in ast.walk(tree) if _string_value(node) == "_stamp_chain"
    ] == [3]


@pytest.mark.parametrize(
    ("source", "folded"),
    [
        # ─── ALWAYS FALSE: the body can never run ───
        ("False", True),
        ("0", True),
        ('""', True),
        ("not True", True),
        ("True and False", True),
        ("_flag and False", True),
        ("False or False", True),
        # ⛔ `1 == 2` IS GRADED HERE, and that is the deliberate criterion change
        # this file's arm 5 states (merged from the `_literal_truth` work): the
        # property is "always false", not "CPython folds it away", because a fixer
        # disables a leg by making the guard false. `1 < 0` is likewise graded — see
        # `test_literal_truth_decides_the_shapes_the_dead_guard_arm_relies_on`.
        ("1 == 2", True),
        # ─── NOT statically false: the dead-guard arm must not claim them ───
        ("True", False),
        ("not _flag", False),
        ("_flag", False),
        ("True and _flag", False),
        ("True or _flag", False),
    ],
)
def test_statically_false_answers_always_false_not_whether_cpython_folds(
    source: str, folded: bool
) -> None:
    """`_statically_false` answers "always false" — not "the interpreter folds it".

    ⛔ THE NAME USED TO SAY "folds exactly what the interpreter folds", which this
    docstring and the code both reject (`_flag and False` is graded dead and CPython
    does not fold it): a lane "aligning" the code to the old name would drop the
    collection-literal grading (`[]`/`{}`/`{*()}`), the fail-open the module header
    forbids. Renamed rather than left as a trap (review P2, landing round).

    ⛔ THE THIRD PIN ON THE P2 AXIS (measured). The `dead_guards` arm reads this
    predicate, and on the shipped module it passes VACUOUSLY — there is no
    statically-false guard around the submission, so `_dead_guards` returns `[]`
    and the arm never decides anything. Measured at `74e6a0f0`: with this predicate
    neutered to `return False` the WHOLE SUITE still passed (`16 passed`), i.e. the
    arm that exists to reject a "disabled" offload could itself be disabled and no
    assertion noticed. Both directions are pinned above — a fold the interpreter
    performs, and a run-time-constant guard it must NOT claim (claiming it would be
    an over-block: a fixer told to delete a guard that is already correct).
    """
    assert _statically_false(_expr(source)) == folded


def test_dead_guards_reports_only_the_guards_that_are_always_false() -> None:
    """`_dead_guards` returns the enclosing always-false guards — and not live ones.

    The negative controls are the half that matters. A live guard (`if _flag:`) and
    the `else` branch of a false one both RUN, so reporting either would be an
    over-block. The `orelse` rule is the invariant `_dead_guards`' own docstring
    states; it is encoded here rather than only described there.
    """
    dead = _tree([
        "def f():",
        "    if True and False:",
        "        g()",
    ])
    assert _dead_guards(dead, _call(dead, "g")) == [(2, "True and False")]

    live = _tree([
        "def f():",
        "    if _flag:",
        "        g()",
    ])
    assert _dead_guards(live, _call(live, "g")) == []

    # ⛔ the ELSE branch of a statically-false `if` is the branch that RUNS.
    else_branch = _tree([
        "def f():",
        "    if False:",
        "        pass",
        "    else:",
        "        g()",
    ])
    assert _dead_guards(else_branch, _call(else_branch, "g")) == []


def test_the_dead_guard_arm_fires_only_when_every_submission_is_dead() -> None:
    """`all`, not `any`: a dead duplicate beside a live submission is INERT.

    ⛔ THE PIN THE REVIEW ASKED FOR (P1 at `343e7ce1`, measured), and it needs a
    fixture because the shipped module cannot supply the population: `hosted_api`
    has ONE submission and no enclosing guard, so `per == [[]]` and `any` and `all`
    agree there. That is why the decision lives in `_every_submission_dead_guarded`
    and is measured HERE, on two submissions of one owner.

    ⛔ NON-VACUOUS BOTH WAYS. Mutating the helper's `all(per)` to `any(per)`
    reds the first assertion with `{'chain': [(3, 'False')]}` — i.e. it restores
    exactly the false RED this PR's §1 removes: a correct tree reported as "EVERY
    submission … sits under a STATICALLY-FALSE guard … the chain silently does NOT
    run". Mutating it to `if per and False` reds the second, i.e. the silent-loss
    state the arm exists for goes unreported.
    """
    live_plus_dead_duplicate = _tree([
        "async def f():",
        f"    await {_OFF_LOOP}({_OFF_LOOP_POOL}, chain)",
        "    if False:",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, chain)",
    ])
    # Two submissions, one live: nothing is reported (the duplicate runs nothing).
    assert len(_submitted_names(live_plus_dead_duplicate)) == 2
    assert _every_submission_dead_guarded(live_plus_dead_duplicate, {"chain"}) == {}

    # The only submission dead-guarded: the silent-loss state, REPORTED.
    every_dead = _tree([
        "async def f():",
        "    if False:",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, chain)",
    ])
    assert _every_submission_dead_guarded(every_dead, {"chain"}) == {
        "chain": [(2, "False")]}

    # Every submission dead — the guards of ALL of them are named, not just the
    # first, so the message points at each place that must be un-disabled.
    both_dead = _tree([
        "async def f():",
        "    if False:",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, chain)",
        "    if 0:",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, chain)",
    ])
    assert _every_submission_dead_guarded(both_dead, {"chain"}) == {
        "chain": [(2, "False"), (4, "0")]}

    # ⛔ AND THE ATTRIBUTE SPELLING OF A SUBMISSION, which `_callable_name` resolves
    # and a Name-only reader of this helper would drop — measured: narrowing the
    # call site to `isinstance(node, ast.Name)` kept every other row green
    # (`92 passed`), so the attribute-spelled silent-loss state could have gone
    # unreported with nothing red.
    attribute_dead = _tree([
        "async def f(holder):",
        "    if False:",
        f"        await {_OFF_LOOP}({_OFF_LOOP_POOL}, holder.chain)",
    ])
    assert _every_submission_dead_guarded(attribute_dead, {"chain"}) == {
        "chain": [(2, "False")]}


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        # ─── a `for` header: an always-empty iterable never enters the body ───
        (["def f():", "    for _ in ():", "        g()"], ["()"]),
        (["def f():", "    for _ in []:", "        g()"], ["[]"]),
        (["async def f():", "    async for _ in set():", "        g()"], ["set()"]),
        (["def f():", "    for _ in _xs:", "        g()"], []),
        # ⛔ the `else` of a `for` whose iterable is empty STILL RUNS, so that
        # branch is live and must not be reported (the `orelse` rule, for loops).
        (["def f():", "    for _ in ():", "        pass", "    else:", "        g()"], []),
        # ─── a comprehension: its iterables and `if` clauses filter the element ───
        (["def f():", "    [g() for _ in ()]"], ["()"]),
        (["def f():", "    [g() for _ in _xs if False]"], ["False"]),
        (["def f():", "    [g() for _x in _xs for _y in ()]"], ["()"]),
        (["def f():", "    [g() for _ in () for _y in _ys]"], ["()"]),
        (["def f():", "    {k: g() for k in _xs if 1 == 2}"], ["1 == 2"]),
        (["def f():", "    [g() for _ in _xs]"], []),
        (["def f():", "    [g() for _ in _xs if _flag]"], []),
        # ⛔ A CALL INSIDE A CLAUSE IS GRADED TOO, under the guards already in force
        # (review P2 at `f229af1`, measured). The nested-`iter` row is the fail-open
        # direction: with a later clause walked under the ENCLOSING guards only, the
        # inner `g()` runs only if the outer `()` yielded, i.e. never — and that
        # mutant reported nothing. The bare `if g()` row is the other direction: a
        # clause call that DOES run must not be reported.
        (["def f():", "    [x for _ in () for _y in (g(),)]"], ["()"]),
        (["def f():", "    [g() for _ in () if _flag]"], ["()"]),
        (["def f():", "    [x for _ in _xs if g()]"], []),
        # ⛔ CLAUSE CALLS ARE GRADED AT ALL — the row above cannot pin that on its
        # own, because it expects `[]` either way (review P2, measured: making the
        # `ifs` walk a no-op left the whole suite GREEN). Here the element is
        # unreachable (empty iterable) AND the call sits in the clause, so dropping
        # the clause walk stops the target being visited at all and this row reds.
        (["def f():", "    [x for _ in () if (g(),)]"], ["()"]),
        # ⛔ AND A CALL IN AN `if` TEST, A `while` TEST OR A `match` CASE GUARD, not
        # in the guarded body (review P2 at `b6d7bc716` for `while`/`match`; the
        # `if` row is the same finding found again at `b16dd8e9` — the `not True`
        # else rows do NOT pin this walk, they pin the `orelse` negation). Each of
        # those node types walks its own test/guard, and deleting any of the three
        # walks left the whole suite green until these rows existed. The `()` outer
        # guard is what makes the inner call dead — under a live outer guard there
        # is nothing to report either way.
        (["def f():", "    if ():", "        if g():", "            pass"], ["()"]),
        (["def f():", "    if ():", "        while g():", "            pass"], ["()"]),
        (["def f():", "    if ():", "        match _x:",
          "            case _ if g():", "                pass"], ["()"]),
        # …and the same for a comprehension's own `iter`: pushing its guard before
        # walking it reports `g()` inside `(0 if g() else 0)`, which RUNS.
        (["def f():", "    [x for _ in (0 if g() else 0)]"], []),
        # ⛔ AND A CALL IN A `for` HEADER RUNS — the iterable is evaluated to DECIDE
        # the loop, so an always-false iterable does not make its own calls dead
        # (review P2 at `f229af1`, measured: pushing the header guard before walking
        # the iterable reported `g()` here, which runs).
        (["def f():", "    for _ in (0 if g() else 0):", "        pass"], []),
        # ⛔ THE `else` OF AN ALWAYS-TRUE `if` IS THE DEAD BRANCH (same finding,
        # measured): walking `orelse` unguarded reported nothing for it.
        (["def f():", "    if True:", "        pass", "    else:", "        g()"],
         ["not True"]),
        (["def f():", "    if False:", "        pass", "    else:", "        g()"], []),
        # ⛔ AND A `while`'s `else` RUNS WHEN THE TEST IS FALSE — it is NOT graded in
        # either polarity (its `else` needs break analysis), so this row pins the
        # DECLARED gap: pushing the test there reported `['False']` for a body that
        # runs (review P2, measured).
        (["def f():", "    while False:", "        pass", "    else:", "        g()"], []),
        # ⛔ THE `while` BODY ITSELF, which the row above could not measure: it
        # expects `[]` whether or not the `while` branch exists, so deleting that
        # branch from `_dead_guards` stayed GREEN (`99 passed`) while a submission
        # under `while False:` went unreported — the silent-loss state arm 5 exists
        # for. Measured: this row reds the deletion (`1 failed`).
        (["def f():", "    while False:", "        g()"], ["False"]),
        # ⛔ A `match` CASE'S GUARD APPLIES TO THAT CASE'S BODY ONLY, and the
        # one-case fixtures cannot measure the scoping (review P2, measured: leaking
        # the guard onto a later case stayed GREEN).
        (["def f(x):",
          "    match x:",
          "        case _ if False:",
          "            pass",
          "        case _:",
          "            g()"], []),
        # ⛔ A NAME IS NOT A BUILTIN: `list` bound as a parameter decides `list()`,
        # so the guard is undecidable rather than always-false (review P2,
        # measured: `[(3, 'list()')]` before `_bound_names`).
        (["def f(list):", "    if list():", "        g()"], []),
        # ⛔ A STATEMENT-LEVEL BINDING TOO (`Name(Store)`), which had no fixture: the
        # rows here bound `set` through a parameter or a match capture, so deleting
        # the store arm stayed GREEN (`99 passed`) — and a module-constant alias
        # (`set = frozenset(...)`) then redds a guard whose body RUNS, the
        # false-diagnosis class `_bound_names` exists to remove. Measured: RED on the
        # deletion, GREEN shipped.
        (["def f():", "    set = _factory", "    if set():", "        g()"], []),
        # ⛔ AND TWO MORE BINDING FORMS the store row cannot reach — a nested `def`
        # and an import alias. Each was unpinned: deleting its arm in `_bound_names`
        # left the suite GREEN (`117 passed`) and made `if set():` inside it read
        # always-false on a body the binding decides.
        (["def f():", "    def set():", "        return True", "    if set():",
          "        g()"], []),
        (["def f():", "    import os.path as set", "    if set():", "        g()"], []),
        (["def f():", "    if list():", "        g()"], ["list()"]),
        # ⛔ AND A `match` CAPTURE BINDS WITH NO `ast.Name(Store)` NODE (review P2,
        # measured): `case _ as set:` left `set` unbound, so `if set():` inside that
        # case reported the body dead although the matched value decides it. The
        # `case _:` control keeps the genuine builtin graded.
        (["def f(x):", "    match x:", "        case _ as set:", "            if set():",
          "                g()"], []),
        # ⛔ A CALL IN THE GUARD EXPRESSION ITSELF, which none of the rows above
        # could measure: they all put the call in a BODY, so deleting `walk(test,
        # guards)` from the `If`/`IfExp` arm, `walk(subject, guards)` from `Match`,
        # or `walk(iter, guards)` from `For` left the suite GREEN (`117 passed`
        # each) — and a submission whose ONLY occurrence sits in a dead-guarded
        # header was then reported reachable, the #13722 silent-loss state.
        (["def f():", "    if ():", "        if g():", "            pass"], ["()"]),
        (["def f():", "    if ():", "        for _ in (g(),):", "            pass"],
         ["()"]),
        (["def f():", "    if ():", "        match g():", "            case _:",
          "                pass"], ["()"]),
        # ⛔ AND A KEYWORD ARGUMENT IS AN ARGUMENT: `dict(k=1)` is truthy, so its
        # body RUNS. The Call arm tested `args` only; ignoring `keywords` graded it
        # always-false and redded a live body (over-block).
        (["def f():", "    if dict(k=1):", "        g()"], []),
    ],
)
def test_a_loop_header_or_comprehension_clause_is_graded_as_a_guard(
    lines: list[str], expected: list[str],
) -> None:
    """`for _ in ():` and `[… for _ in ()]` are dead bodies, not blind spots.

    ⛔ THE PIN THE REVIEW ASKED FOR (P2 at `343e7ce1`, measured): before this arm,
    `_dead_guards` walked `iter_child_nodes` past every `for`/comprehension, so a
    submission moved into `for _ in ():` — the same silent-loss state as
    `while False:`, in the loop form a fixer writes when disabling a leg — stayed
    GREEN while the docstring claimed "every shape a submission can hide under".
    Deleting the `For`/`AsyncFor` branch or the comprehension branch reds the rows
    above that expect a guard; the `_xs`/`_flag` rows are the negative controls
    that keep an undecidable clause from being read as a polarity.
    """
    tree = _tree(lines)
    assert [
        source for _line, source in _dead_guards(tree, _call(tree, "g"))
    ] == expected


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
