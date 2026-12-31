"""#10893 — a breached wait budget must NAME the stage it died in.

The defect was never only the latency. A breached request came back with one
sentence — *"The server's wait budget for this request was exceeded before a
response was ready. The work may still complete on the server."* — and that
sentence cannot distinguish:

* this request's own read path being slow (the encode? the graph round trip?),
* this request's read path being FINE and the event loop blocked by some other
  request's work while this one waited for its first instruction,
* the answer being already assembled and merely late.

Every re-measurement recorded on the issue picked a different one of those from
the same text, from outside the process. ``tortoise/read_stages.py`` makes the
server say which one it is, on the refusal, on the breach telemetry and on the
log line.

What this file pins, in order of what would break silently:

1. the SHARED-MUTABLE-OBJECT property — the stages are marked on a read-lane
   worker reached through a context COPY, and the timeline the transport seam
   reads is the one the worker mutated. If the ContextVar ever carried a VALUE
   instead of a reference, every breach would report ``pre_handler`` and the
   instrument would be a confident lie;
2. the CLOSED VOCABULARY — an unknown stage name never publishes;
3. the ADDITIVE-ONLY wiring — a request with no timeline bound is
   byte-identical to the pre-#10893 refusal, and the refusal's IDENTITY
   (``code`` + the exact neutral ``message``) never moves on any arm, because
   ``tests/_verdict.py`` classifies a wait-bound refusal by exactly that pair;
4. the ALLOWLIST registration — an unregistered analytics prop is stripped in
   silence (#3821), which here would rebuild the blindness the change removes.
"""
from __future__ import annotations

import ast
import asyncio
import contextvars
import json
import os
import re
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tortoise import embed_seam as es
from tortoise import hosted_api as ha
from tortoise import monitoring
from tortoise import read_stages as rs
from tortoise.mcp_auth import _TRANSPORT_WAIT_BOUND_MESSAGE
from tortoise.read_stages import (
    STAGE_EMBED_ENCODE,
    STAGE_EMBED_GET,
    STAGE_EP_ANNOTATION,
    STAGE_ORDERING,
    STAGE_PRE_HANDLER,
    STAGE_RESPONSE,
    STAGE_RETRIEVAL,
    STAGE_SET,
    STAGE_UNMARKED,
    STAGES,
    begin,
    mark,
    request_stages,
    stage_view,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SDK = _REPO_ROOT / "tortoise" / "sdk.py"


# ── helpers ─────────────────────────────────────────────────────────────────

def _collect_send(messages: list):
    async def send(message):
        messages.append(message)
    return send


def _decode(messages: list) -> dict:
    return json.loads(messages[-1]["body"].decode())


def _fts_query_fn():
    """``ast.FunctionDef`` for ``_tortoise_fts_query`` in ``tortoise/sdk.py``.

    Both store-window pins parse the same function; parsing it in one place keeps
    them from drifting into different notions of what the read path IS.
    """
    tree = ast.parse(_SDK.read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "_tortoise_fts_query")


def _mentions_store(node) -> bool:
    """Does ``node`` contain a reference that can reach FalkorDB?

    Two shapes, both live in ``tortoise_fts_query`` today::

        _decorate_fallback_hits(snap_hits, graph)   # the `graph` handle
        points = self.query(kind=kind, ...)         # a handle-based call

    The first cut of the terminal pin matched only the ``graph`` handle, which
    left the second shape a silent blind spot (round-9 review P3: a mutant that
    inserted ``self.query(kind="Point")`` between a terminal mark and its return
    left every pin GREEN). Matching the ATTRIBUTE name ``query`` — on ANY base,
    so ``self.query(...)`` and ``graph.query(...)`` are both caught — closes it.

    ⛔ THIS IS SHARED BY BOTH store-window pins (round-10 review P3, #13174).
    The fusion pin below was written with a literal ``"graph.query(" in window``
    test, so the same defect re-introduced through ``self.query(...)`` inside the
    fusion window was invisible to it while its sibling pin caught that spelling.
    One detector for both pins, or the next hand-based spelling gets a pass in
    exactly one of them.

    NOT covered, and stated so a green run is not read as complete: an alias
    binding (``g = graph``) and a store call made inside a callee the span merely
    hands a handle to — a name-based walk can resolve neither.
    """
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id == "graph":
            return True
        if isinstance(child, ast.Attribute):
            if isinstance(child.value, ast.Name) and child.value.id == "graph":
                return True
            # `self.query(...)` / `graph.query(...)` — a store round trip however
            # the handle was obtained.
            if child.attr == "query":
                return True
    return False


def _calls_name(node, name: str) -> bool:
    """Does ``node`` call the bare function ``name`` (``name(...)``)?"""
    return any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name) and n.func.id == name
        for n in ast.walk(node)
    )


def _mark_args_name(stmt) -> str | None:
    """The stage NAME of a ``_mark_read_stage(STAGE_X)`` statement, else None."""
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
        and stmt.value.func.id == "_mark_read_stage"
        and stmt.value.args
        and isinstance(stmt.value.args[0], ast.Name)
    ):
        return stmt.value.args[0].id
    return None


def _enclosing_path(root, target):
    """``[(block, index, container)]`` from OUTERMOST down to ``target``.

    ``container`` is the statement holding the block (``None`` for the outermost
    entry), which is what lets a caller walk back OUT through the blocks a
    statement is nested in.
    """
    path: list = []

    def walk(node, prefix):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for i, stmt in enumerate(block):
                if stmt is target:
                    path.extend([*prefix, (block, i, None)])
                    return True
                if walk(stmt, [*prefix, (block, i, stmt)]):
                    return True
        return False

    walk(root, [])
    return path


def _window_and_closer(fn, start):
    """``(span, closer)`` — the statements that run after a mark, and the mark
    that closes the window (``None`` when no later mark runs).

    ``start`` is either the stage NAME of the mark to open the window at (exactly
    one such mark must exist) or a mark statement already inside ``fn``. The
    statement form exists for #13294: ``ep_annotation``'s CLOSER is the evidence
    for which stage the content fetch is charged to, and asking a second,
    hand-rolled walk what runs after it would let the two disagree about program
    order — the same defect class the shared ``_mentions_store`` detector closed
    (#13174), one level up.
    """
    if isinstance(start, str):
        sites = [n for n in ast.walk(fn) if _mark_args_name(n) == start]
        assert len(sites) == 1, (
            f"expected exactly one `_mark_read_stage({start})` in "
            f"tortoise_fts_query, found {len(sites)} — this pin cannot say which "
            "window is the stage"
        )
        mark = sites[0]
    else:
        mark = start
    path = _enclosing_path(fn, mark)
    assert path, "the mark site must be reachable from the function node"

    after: list = list(path[-1][0][path[-1][1] + 1:])
    for depth in range(len(path) - 2, -1, -1):
        block, index, _container = path[depth]
        after.extend(block[index + 1:])

    span: list = []
    for stmt in after:
        if _mark_args_name(stmt) is not None:
            return span, stmt
        span.append(stmt)
    return span, None


def _span_until_next_mark(fn, mark_name: str) -> list:
    """Statements that run AFTER ``_mark_read_stage(<mark_name>)``, up to but not
    including the next ``_mark_read_stage(...)`` in PROGRAM ORDER.

    Program order crosses block boundaries: the fusion mark sits inside an
    ``if`` arm whose block ENDS while ``fusion`` is still open, and the mark that
    closes it is a sibling of that ``if``. A same-block scan would therefore see
    a whitespace-only window and read as green — the round-4 blindness, one layer
    down. So the walk continues in each ENCLOSING block after the statement that
    contains the mark.

    Deliberately NOT a full control-flow model, and stated so a green run is not
    read as more than it is: a ``_mark_read_stage`` nested inside a deeper block
    does not terminate the span (the span keeps going, so the failure mode is
    MORE store calls in the window, never fewer), and statements reachable only
    through a branch are not descended into.

    The walk itself lives in :func:`_window_and_closer`; this is the named form.
    """
    return _window_and_closer(fn, mark_name)[0]


# ── 1. the shared-mutable-object property (the load-bearing one) ────────────

def test_a_mark_inside_a_copied_context_reaches_the_transport_seam():
    """The read path runs on a worker through a context COPY.

    ``hosted_api._read_offload`` submits ``tortoise_fts_query`` to the read lane
    under ``monitoring.confine_context``, i.e. a FRESH ``Context``. A stage
    written into the ContextVar from that copy would never be visible to the
    seam that reads it at the deadline. It is visible because the ContextVar
    carries a REFERENCE to one ``ReadStages`` and the worker mutates the object.

    This is the test that would red if someone "simplified" the module to store
    the current stage in the ContextVar itself.
    """
    timeline = begin()

    # Bound on the "request" thread; the worker runs a COPY of that context —
    # exactly what ``_read_offload``'s ``monitoring.confine_context`` does. ⛔ The
    # copy is taken INSIDE the binding and on the REQUEST thread, for two
    # separate reasons: taken outside it, the copy carries no timeline; taken
    # inside a ``threading.Thread``, it would copy the thread's OWN empty
    # context (a new thread does not inherit its parent's), and the assertion
    # below would fail for a reason that has nothing to do with the property
    # under test.
    def _worker():
        ctx.run(mark, STAGE_EMBED_GET)
        ctx.run(mark, STAGE_EMBED_ENCODE)

    with request_stages(timeline):
        ctx = contextvars.copy_context()
        t = threading.Thread(target=_worker)
        t.start()
        t.join()

    # Read from the ORIGINAL context, exactly as the middleware does.
    assert timeline.current() == STAGE_EMBED_ENCODE
    assert STAGE_EMBED_GET in timeline.spent_ms()


def test_the_open_stage_is_distinct_from_the_spent_stages():
    """``spent_ms`` reports FINISHED stages; ``current`` reports the incident."""
    timeline = begin()
    with request_stages(timeline):
        mark(STAGE_EMBED_GET)
        mark(STAGE_RETRIEVAL)
        snapshot = stage_view()

    assert snapshot["stage"] == STAGE_RETRIEVAL
    # The open stage's elapsed time is NOT an observation — it is the incident.
    assert STAGE_RETRIEVAL not in snapshot["stages_ms"]
    assert STAGE_EMBED_GET in snapshot["stages_ms"]



def test_remecking_the_same_stage_folds_rather_than_duplicating():
    """A dense EXPANSION pass re-enters retrieval; the total must not double-count.

    ⛔ THIS CASE IS NOT THE FOLD GUARD'S FALSIFIER, and it does not claim to be.
    Round 1 added an assertion here for the guard (finding F3) and round 2 showed
    it cannot fail for that claim: the guard's only write is to the RE-MARKED
    bucket, so nothing it does can move ``embed_get``, and the key set is
    identical with and without the guard. The case that does redden under
    ``delete `if stage == self._stage: return` `` is the sibling below,
    ``test_the_fold_guard_is_observable_while_the_restage_is_still_open``
    (observed: WITH ``(True, 'retrieval')`` / MUTANT ``(False, 'retrieval')``).

    What THIS case pins is the outcome that made the guard necessary in the
    first place: a re-mark must not manufacture a stage that no wall clock
    supports. ``response`` is marked last, so it is the open stage and must be
    absent from ``spent_ms()`` — a stage that is still running is never reported
    as finished.
    """
    timeline = begin()
    with request_stages(timeline):
        mark(STAGE_EMBED_GET)
        mark(STAGE_RETRIEVAL)
        mark(STAGE_RETRIEVAL)  # the #2518 expansion pass — a no-op re-mark
        mark(STAGE_RESPONSE)
        spent = timeline.spent_ms()

    # `pre_handler` legitimately appears: a few µs elapse between `begin()` and
    # the first mark, and on a real request that interval is the auth/middleware
    # cost — the very thing "the bound expired before any stage ran" reports.
    assert set(spent) == {STAGE_PRE_HANDLER, STAGE_EMBED_GET, STAGE_RETRIEVAL}
    # The terminal stage is still OPEN at the snapshot, so it is not spent.
    assert STAGE_RESPONSE not in spent


def test_the_graph_ordering_branch_still_reaches_the_terminal_stage():
    """#10893 review F1: ``order_by="graph"`` returns from its own branch.

    Round 1 marked ``response`` only on the fall-through path, so the graph
    branch returned before the terminal mark and a breach during response
    assembly published ``ep_annotation``/``ordering`` — a stage that had already
    finished. That is the misattribution class this module exists to remove, so
    the fix is pinned by control flow, not by the presence-only AST scan below:
    the mark must precede the branch's own ``return``.
    """
    source = (_REPO_ROOT / "tortoise" / "sdk.py").read_text(encoding="utf-8")
    branch = source.index('if order_by == "graph":')
    terminal = source.index("return _with_read_status(_belief_label(", branch)
    window = source[branch:terminal]
    assert "_mark_read_stage(STAGE_RESPONSE)" in window, (
        "the order_by='graph' branch returns without marking the terminal "
        "stage — a breach after it finished would be blamed on the rerank"
    )
    # And the ordering pass itself is a named stage, not charged to the EP read.
    assert source.index("_mark_read_stage(STAGE_ORDERING)") < branch


def _post_retrieval_returns():
    """``(returns, fn)`` — every ``return`` in ``_tortoise_fts_query``, paired with
    the nearest ``_mark_read_stage`` in **its own block**, plus the function node.

    The CALLER filters to the post-retrieval ones (a line comparison against the
    ``retrieval`` mark): the pre-retrieval returns are the argument guards and
    carry no retrieval work.

    The block matters (round-3 review F3 discipline): a global "nearest preceding
    mark" scan passes when a *different arm's* terminal mark sits earlier in the
    function, so deleting one arm's mark still read as green. A return's own
    enclosing block is what actually decides which stage is open when it runs.

    Nested functions are excluded: a ``return`` inside a closure is not a return
    of the read path.
    """
    tree = ast.parse(_SDK.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_tortoise_fts_query")

    def mark_name(stmt):
        if isinstance(stmt, ast.Expr):
            call = stmt.value
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "_mark_read_stage" and call.args
                    and isinstance(call.args[0], ast.Name)):
                return call.args[0].id
        return None

    def enclosing_block(stmt, parent):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(parent, field, None)
            if isinstance(block, list) and any(s is stmt for s in block):
                return block
        return None

    found: list[tuple[int, str | None]] = []

    def visit(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Return):
                block = enclosing_block(child, node)
                before = [mark_name(s) for s in (block or [])[: (block.index(child) if block else 0)]]
                before = [name for name in before if name]
                found.append((child.lineno, before[-1] if before else None))
            visit(child)

    visit(fn)
    return found, fn


def test_the_post_retrieval_ordering_pass_has_its_own_stage():
    """The ordering pass is bracketed BETWEEN ``ep_annotation`` and the graph
    branch, not merely somewhere in the function (round-3 review F3).

    Round 2 pinned only ``index(ORDERING) < index('if order_by == "graph":')``,
    which holds equally if ``ordering`` is marked where ``ep_annotation`` is —
    i.e. the ordering RELATIONSHIP between them, the entire content of finding
    F1, was unpinned. Swapping the two marks (reintroducing the defect) left
    every row green; this pin reddens.
    """
    source = _SDK.read_text(encoding="utf-8")
    annotation = source.index("_mark_read_stage(STAGE_EP_ANNOTATION)")
    ordering = source.index("_mark_read_stage(STAGE_ORDERING)")
    branch = source.index('if order_by == "graph":')
    assert annotation < ordering < branch, (
        "ep_annotation must close before the ordering pass opens, and the "
        "ordering pass must be open before the graph branch returns"
    )


def test_fusion_brackets_only_the_rrf_call_and_no_graph_round_trip():
    """#10893 review F1: ``fusion`` is documented as PURE CPU.

    At round 2 it was opened and left open across ~10 graph round trips (recency
    weights, kind/status/claim filters, the echo fold, the rerank pool fetch), so
    a breach inside the ``exclude_status`` query published ``stage=fusion`` with
    ``retrieval`` already closed and healthy — the operator rules out the graph
    and blames the CPU. The window is pinned structurally: between the fusion
    mark and the next mark it must contain ``rrf_fusion(`` and NO store round
    trip.

    ⛔ THE WINDOW IS AST-SHAPED AND USES THE SHARED DETECTOR (round-10 review P3,
    #13174). It was a string window with a literal ``"graph.query(" in window``
    test, so the same defect re-introduced through ``self.query(...)`` — a live
    spelling in this very function, ``sdk.py:43880`` — stayed GREEN. The sibling
    terminal pin was hardened against exactly that spelling in round 9; this one
    was not. Both now go through ``_mentions_store``, so a hand-based call cannot
    be invisible to one pin and caught by the other.
    """
    fn = _fts_query_fn()
    span = _span_until_next_mark(fn, "STAGE_FUSION")
    assert span, (
        "nothing runs between the fusion mark and the next mark — the RRF call "
        "itself is not bracketed by `fusion` any more"
    )
    assert any(
        isinstance(n, ast.Name) and n.id == "rrf_fusion"
        for stmt in span for n in ast.walk(stmt)
    ), "fusion must bracket the RRF call itself"
    offenders = [stmt.lineno for stmt in span if _mentions_store(stmt)]
    assert not offenders, (
        f"a store round trip runs with `fusion` already open at line(s) {offenders} "
        "— a breach there would be published as 'the CPU fusion is stuck' while "
        "`retrieval` reads closed and healthy"
    )


def test_ep_annotation_closes_when_its_own_read_returns():
    """#13294: ``ep_annotation`` is the ANNOTATION READ, not the annotation plus
    the content assembly that follows it.

    ``STAGE_EP_ANNOTATION`` is documented as "``annotate_ep_batch`` — the EP
    breakdown decoration read", and ``STAGE_ORDERING``'s own docstring states the
    rule both stages must obey, verbatim: graph work that runs after a stage's
    read returned is "retrieval work that happened to run late, never 'the
    annotation took ¬'". The mark used to stay open from ``annotate_ep_batch``
    all the way to the ordering pass, so the LARGEST graph read of a search —
    step 7's batch content fetch plus ``fetch_point_epistemic_state`` — was
    published as ``stage=ep_annotation`` with ``retrieval`` closed and healthy.

    The window is the SAME AST shape the fusion sibling uses (``_window_and_closer``
    + the shared ``_mentions_store`` detector), and the annotation read itself is
    the one store reference it is ALLOWED to contain — the stage is named for
    that read. Reddens on both mutations, measured rather than asserted (see the
    PR body): deleting the mark that closes the window (the span then grows over
    the step-7 ``graph.query`` sites) and inserting any store round trip between
    the annotation read and that mark.
    """
    fn = _fts_query_fn()
    span, closer = _window_and_closer(fn, "STAGE_EP_ANNOTATION")

    own = [stmt for stmt in span if _calls_name(stmt, "annotate_ep_batch")]
    assert own, (
        "the ``ep_annotation`` window does not contain ``annotate_ep_batch`` — "
        "the stage is named for that read, so the mark that opens it must "
        "precede the call and the mark that closes it must follow"
    )
    assert _mark_args_name(closer) == "STAGE_RETRIEVAL", (
        "the mark that closes ``ep_annotation`` is "
        f"{_mark_args_name(closer)!r}, not 'STAGE_RETRIEVAL' — every graph round "
        "trip after the annotation read (step 7's content fetch, the "
        "epistemic-state read) belongs to ``retrieval``"
    )
    offenders = [stmt.lineno for stmt in span if _mentions_store(stmt)]
    assert offenders == [own[0].lineno], (
        "the ``ep_annotation`` window reaches the store at line(s) "
        f"{offenders}, and only the annotation read itself ({own[0].lineno}) "
        "may — a breach inside any other graph round trip there would be "
        "published as 'the annotation took ¬' while ``retrieval`` reads "
        "closed and healthy"
    )


def test_the_content_fetch_and_epistemic_read_are_charged_to_retrieval():
    """#13294's positive half: what OPENS where ``ep_annotation`` closes.

    The pin above says ``ep_annotation`` closes at its own read; it does not say
    which stage takes over, and a mark of the wrong stage would satisfy it while
    the dominant graph read of a search is still attributed to something that had
    returned. So the window is walked from the closing mark and BOTH of step 7's
    graph round trips must be inside it — the batch content fetch (any store
    reference OTHER than the epistemic read) and ``fetch_point_epistemic_state``
    — with ``ordering``, the next stage's mark, as its closer.

    ⛔ THE STORE SCAN EXCLUDES THE EPISTEMIC READ, and that exclusion is the whole
    difference between a pin and a tautology (#13297 review IS-1).
    ``fetch_point_epistemic_state(graph, ...)`` PASSES ``graph``, so it satisfies
    ``_mentions_store`` on its own — a bare ``any(_mentions_store(...))`` is
    therefore ENTAILED by the assertion above it and can never be the row that
    reddens. Measured at the fixed head: blanking step 7's content fetch, the 7.5
    relationships read and the subject probe (every store statement in the window
    but the epistemic read) left the unexcluded form GREEN. Excluding the read the
    sibling assertion already pins is what makes THIS one observe the content
    fetch it names.

    Read together with the sibling above, this is the whole claim: the content
    fetch and the epistemic-state read are attributed to ``retrieval``, never to
    ``ep_annotation``, and ``retrieval`` stays open until the ordering pass
    begins.
    """
    fn = _fts_query_fn()
    _ep_span, closer = _window_and_closer(fn, "STAGE_EP_ANNOTATION")
    assert _mark_args_name(closer) == "STAGE_RETRIEVAL", (
        "``ep_annotation`` is not closed by a ``retrieval`` mark, so there is no "
        "window to charge the content fetch to"
    )
    span, after = _window_and_closer(fn, closer)
    assert _mark_args_name(after) == "STAGE_ORDERING", (
        "the window opened after ``ep_annotation`` is closed by "
        f"{_mark_args_name(after)!r}, not 'STAGE_ORDERING' — ``retrieval`` must "
        "stay open across the whole post-annotation assembly, and the ordering "
        "pass is what ends it"
    )
    assert any(
        _calls_name(stmt, "fetch_point_epistemic_state") for stmt in span
    ), (
        "``fetch_point_epistemic_state`` is no longer inside the ``retrieval`` "
        "window — a breach blocked in that read would be blamed on a stage that "
        "had already returned"
    )
    assert any(
        _mentions_store(stmt) for stmt in span
        if not _calls_name(stmt, "fetch_point_epistemic_state")
    ), (
        "no store round trip sits inside the ``retrieval`` window after "
        "``ep_annotation`` — step 7's batch content fetch is the dominant graph "
        "read of a search, and this pin is only meaningful while it exists here"
    )


def test_every_return_after_the_retrieval_mark_reaches_the_terminal_stage():
    """#10893 review F2: ``response``'s contract says EVERY return path reaches it.

    Round 2 marked only the graph branch, so four degraded/failure returns
    (relevance floor, TF-IDF snapshot tier, legacy fallback, no_fallback) left
    ``retrieval`` open — a stage that had already returned (``degradation_chain``
    is above them). Those arms are reachable in the incident class this PR is
    about: they are entered when every leg failed, which is what a store stall
    or a per-leg deadline produces.

    The pin is block-scoped: each post-retrieval return must carry a
    ``STAGE_RESPONSE`` mark in its OWN enclosing block. A global nearest-mark
    scan would pass on a mutant that deletes one arm's mark, because another
    arm's mark sits earlier in the function — verified: that weaker version
    stayed green, this one reddens.
    """
    found, fn = _post_retrieval_returns()
    retrieval_mark = min(
        n.lineno for n in ast.walk(fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "_mark_read_stage" and n.args
        and isinstance(n.args[0], ast.Name) and n.args[0].id == "STAGE_RETRIEVAL"
    )
    post = [(line, name) for line, name in found if line > retrieval_mark]
    assert len(post) >= 4, (
        "expected the degraded/failure returns behind the retrieval mark; found "
        f"only {post} — this pin is only meaningful while they exist"
    )
    for line, name in post:
        assert name == "STAGE_RESPONSE", (
            f"tortoise_fts_query returns at line {line} with {name!r} in its own "
            "block — a breach there would be blamed on a stage that had already "
            "returned"
        )


def test_the_terminal_mark_never_covers_a_graph_round_trip():
    """#10893 review F4: ``response`` claims "every marked stage finished … the
    work is done, the answer is late" — so it must not cover a graph fetch, or
    the instrument reports the work as DONE exactly when the store is the
    blocking call.

    ⛔ THE PIN IS AST-SHAPED, AND THAT IS THE POINT. Round 4 shipped a STRING
    window here (``source[start:source.find("return ", start)]``) and round 5
    showed it was VACUOUS on the very defect it names: a ``return``'s expression
    is evaluated AFTER the preceding statement, so in

        _mark_read_stage(STAGE_RESPONSE)
        return _with_read_status(_decorate_fallback_hits(snap_hits, graph))

    the window stops at the ``return`` token and is whitespace only — the graph
    call it is supposed to exclude sits *inside* the expression, past where the
    scan ends. Measured: that string pin reported 0 failures on the surgically
    reverted source. A pin that cannot fail on its own defect is worse than none.

    So: for every ``STAGE_RESPONSE`` mark, take everything from the NEXT statement
    in its own enclosing block up to and including the statement that LEAVES that
    block (a ``return``/``raise``). Nothing in that span may mention ``graph`` —
    no ``Attribute``/``Name`` reference anywhere in its expression tree. That is
    exactly the "decorate first, then mark" rule.

    ⛔ THE SPAN, NOT THE RETURN'S VALUE. Checking only a ``return`` that
    *immediately* follows the mark leaves a second blind spot of the same family:

        _mark_read_stage(STAGE_RESPONSE)
        graph.query("RETURN 1")
        return _with_read_status(hits)

    is GREEN under a value-only check (the next statement is not a ``Return``, so
    the site is skipped), while it publishes ``response`` over a store round trip
    just as surely as the round-3 shape did. Round 4's string window happened to
    catch it; the AST rewrite must not trade one blind spot for another, so the
    whole mark-to-exit span is walked.

    ⛔ A MARK THAT CLOSES ITS BLOCK IS NOT A COVERED SITE, AND IS NOT SILENTLY
    SKIPPED. When a ``STAGE_RESPONSE`` mark is the LAST statement of a block,
    execution continues in the ENCLOSING block with ``response`` still open, so
    the time it covers is real — this pin just does not model that shape (the
    span it walks has no next statement to start from). A bare ``continue``
    would make that a blind spot of exactly the family the rounds above closed:
    a shape the pin cannot see, reading as ``green``. So the sites are counted
    and asserted empty, naming their lines — no site has that shape today (all
    six mark-then-leave), and if one appears this reddens for a human to extend
    the walk instead of under-covering it.

    ⛔ WHAT THE ROUND-TRIP TEST RECOGNISES, AND WHAT IT DOES NOT (round-9 review
    P3, measured). It matched only a ``Name``/``Attribute`` rooted at the local
    ``graph`` parameter, but the method also reaches the store through
    ``self.query(...)`` — so the SAME defect re-introduced through a handle-based
    call would have stayed green. Both shapes are now recognised: a mutant that
    inserts ``self.query(kind="Point")`` between a terminal mark and its return
    is GREEN under the graph-only test and RED under this one. The detector is
    now ``_mentions_store`` at module scope — the SIBLING fusion pin uses the
    same one (round-10 review P3, #13174), so the two cannot disagree about what
    a store round trip is — and the shapes it still cannot resolve are stated
    there, once.
    """
    found, fn = _post_retrieval_returns()  # reuse the parse, ignore the returns
    assert found, "tortoise_fts_query must parse for this pin to mean anything"

    def is_terminal_mark(stmt):
        return _mark_args_name(stmt) == "STAGE_RESPONSE"

    checked = 0
    block_closing = []
    offenders = []
    for node in ast.walk(fn):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for i, stmt in enumerate(block):
                if not is_terminal_mark(stmt):
                    continue
                nxt = block[i + 1] if i + 1 < len(block) else None
                if nxt is None:
                    # Last statement of its block: the mark DOES cover time (the
                    # enclosing block keeps running with `response` open), but
                    # this pin has no span to walk from here. Record the site and
                    # redden below rather than skipping it silently.
                    block_closing.append(stmt.lineno)
                    continue
                # Every statement between the mark and the block's EXIT runs with
                # `response` open — the exit's argument list included, because a
                # `return`'s expression is evaluated after the mark. `exit_at`
                # bounds the span; without an exit the tail of the block is the
                # span (the time is still charged to `response`).
                exit_at = next(
                    (j for j in range(i + 1, len(block))
                     if isinstance(block[j], (ast.Return, ast.Raise))),
                    None,
                )
                span = block[i + 1: (exit_at + 1 if exit_at is not None else len(block))]
                if isinstance(nxt, ast.Return):
                    checked += 1  # the population guard counts the export arms
                if any(_mentions_store(s) for s in span):
                    offenders.append(nxt.lineno)
    assert checked >= 4, (
        f"only {checked} terminal-mark-then-return sites found — this pin is only "
        "meaningful while the degraded arms exist"
    )
    assert not block_closing, (
        f"the STAGE_RESPONSE mark at line(s) {block_closing} is the LAST statement "
        "of its block — `response` stays open in the enclosing block, so this pin "
        "cannot see the span that follows. Extend the walk to the enclosing "
        "block's exit instead of letting the site be skipped"
    )
    assert not offenders, (
        f"the block exiting at line(s) {offenders} runs a graph round trip with "
        "`response` already open — a breach blocked in the store would be "
        "published as 'the work is done, the answer is late'"
    )




def test_the_fold_guard_is_observable_while_the_restage_is_still_open():
    """The guard's ONE observable effect: a breach arriving mid-re-mark.

    With the guard, the re-mark is a no-op, so the re-marked stage is still the
    OPEN one and appears in NEITHER ``spent_ms()`` nor ``current()``'s second
    bucket. Without it the stage would have been closed and reopened, so a
    snapshot taken between the two marks would report it as SPENT — claiming a
    stage that had not finished, which is the confusion the module's "only
    FINISHED stages appear" contract exists to prevent.
    """
    timeline = begin()
    with request_stages(timeline):
        mark(STAGE_EMBED_GET)
        mark(STAGE_RETRIEVAL)
        mark(STAGE_RETRIEVAL)
        mid = timeline.spent_ms()
    assert STAGE_RETRIEVAL not in mid
    assert timeline.current() == STAGE_RETRIEVAL


# ── 2. the closed vocabulary ────────────────────────────────────────────────

def test_an_unknown_stage_is_refused_rather_than_published():
    """The vocabulary is CLOSED: a dashboard groups by stage, so a typo must not
    become a new one. ``mark`` is on the read path — it must refuse SILENTLY,
    never raise into a request."""
    timeline = begin()
    with request_stages(timeline):
        mark("embed_encode_typo")
        mark(STAGE_EMBED_ENCODE)
        snapshot = stage_view()

    assert snapshot["stage"] == STAGE_EMBED_ENCODE
    assert "embed_encode_typo" not in json.dumps(snapshot)


def test_the_vocabulary_is_a_closed_set_of_named_stages():
    assert tuple(dict.fromkeys(STAGES)) == STAGES, "duplicate stage name"
    assert frozenset(STAGES) == STAGE_SET
    # Every stage the read path marks is a member — a `mark` call naming a
    # non-member is a silent no-op, which is exactly how an instrument dies.
    assert {STAGE_PRE_HANDLER, STAGE_EMBED_GET, STAGE_EMBED_ENCODE,
            STAGE_RETRIEVAL, STAGE_RESPONSE} <= STAGE_SET
    # The two stages this PR's review rounds added, each for a defect the
    # original vocabulary could not express: `ordering` (the graph rerank is a
    # read, not annotation) and the correction that the EP decoration read is
    # not the last graph round trip. A stage that is not a member is a silent
    # no-op at its call site, so membership is asserted, not assumed.
    assert STAGE_ORDERING in STAGE_SET
    assert STAGE_EP_ANNOTATION in STAGE_SET
    assert STAGES.index(STAGE_EP_ANNOTATION) < STAGES.index(STAGE_ORDERING) \
        < STAGES.index(STAGE_RESPONSE), "the timeline order is the read order"


# ── 3. the boundary: nothing bound ⇒ nothing changes ───────────────────────

def test_unbound_marks_are_a_noop_and_publish_nothing():
    assert stage_view() is None
    assert mark(STAGE_RETRIEVAL) is None          # does not raise
    assert stage_view() is None


def test_the_wire_view_withholds_an_attribution_for_a_read_that_never_started():
    """``unmarked`` + no accrued time is the operator's answer, not the caller's:
    it says only that NO stage was recorded, and a caller has no lever in it.
    Publishing it would also put noise on a wire contract three shipped tests pin
    to exactly ``{"detail": …}``."""
    timeline = begin()
    with request_stages(timeline):
        # Nothing marked — either the bound expired before the read path started,
        # or this route records no stages at all. The vocabulary says exactly
        # that and no more (review finding F4).
        assert timeline.wire_snapshot() is None
        assert stage_view() == {"stage": STAGE_UNMARKED, "stages_ms": {}}


def test_pre_handler_is_only_claimed_once_the_read_actually_started():
    """The F4 distinction: ``unmarked`` is an ABSENCE of an observation.

    Once the read starts, the interval before it is a real measurement and is
    published as ``pre_handler`` — that is the "8.1 s went by before the read
    began" signal, and it is the only form in which the claim is supportable.
    """
    timeline = begin()
    with request_stages(timeline):
        mark(STAGE_EMBED_GET)
        spent = timeline.spent_ms()
        current = timeline.current()
    assert current == STAGE_EMBED_GET
    assert STAGE_PRE_HANDLER in spent
    assert STAGE_UNMARKED not in spent


def test_the_wire_view_publishes_once_a_stage_has_been_marked():
    timeline = begin()
    with request_stages(timeline):
        mark(STAGE_EMBED_ENCODE)
        wire = timeline.wire_snapshot()
    assert wire is not None
    assert wire["stage"] == STAGE_EMBED_ENCODE


def test_the_binding_does_not_leak_out_of_its_block():
    timeline = begin()
    with request_stages(timeline):
        assert stage_view() is not None
    assert stage_view() is None


# ── 4. the refusal is ADDITIVE on both surfaces ────────────────────────────

def test_the_rest_refusal_is_byte_identical_when_no_timeline_is_bound():
    """The unbound shape must not move at all: callers that know nothing about
    stages are the overwhelming majority and #3834's contract is theirs."""
    messages: list = []
    asyncio.run(ha._send_wait_bound_refusal(
        _collect_send(messages), {"type": "http", "headers": [], "method": "GET"},
        "/v1/search"))
    body = _decode(messages)
    assert set(body) == {"detail"}
    assert body["detail"] == _TRANSPORT_WAIT_BOUND_MESSAGE


def test_the_rest_refusal_names_the_stage_when_one_is_bound():
    messages: list = []
    asyncio.run(ha._send_wait_bound_refusal(
        _collect_send(messages), {"type": "http", "headers": [], "method": "GET"},
        "/v1/search",
        stages={"stage": STAGE_EMBED_ENCODE,
                "stages_ms": {STAGE_EMBED_GET: 12.0}}))
    body = _decode(messages)
    # The shipped `detail` is unchanged — the stage rides ADDITIVELY beside it.
    assert body["detail"] == _TRANSPORT_WAIT_BOUND_MESSAGE
    assert body["stage"] == STAGE_EMBED_ENCODE
    assert body["stages_ms"] == {STAGE_EMBED_GET: 12.0}


def test_the_rest_body_is_untouched_for_a_timeline_that_never_started():
    """The gate the shipped pinned-shape tests rely on: a timeline whose read
    never marked a stage must NOT reach the body."""
    timeline = begin()
    with request_stages(timeline):
        view = timeline.wire_snapshot()
    messages: list = []
    asyncio.run(ha._send_wait_bound_refusal(
        _collect_send(messages), {"type": "http", "headers": [], "method": "GET"},
        "/v1/search", stages=view))
    assert set(_decode(messages)) == {"detail"}


def test_a_marked_rest_refusal_is_still_recognised_by_the_verdict_contract():
    """Review finding F2 — the assertion this diff was missing.

    ``tests/_verdict.py::is_transport_wait_bound_refusal`` used EXACT body
    equality for the REST arm. A breached **/v1/search** that had already marked
    a stage is the one request class this instrument exists for, and it emitted
    two extra keys — so the detector stopped recognising it and handed the
    refusal to the caller's assertions as if it were an ANSWER: a false FAIL
    charged to the property under test, which is the failure class that module's
    rule-1 INCONCLUSIVE arm exists to prevent.

    Driven through the REAL builder and the REAL detector, not a hand-written
    body, because the defect was precisely that the two disagreed.
    """
    from tests import _verdict

    class _Resp:
        status_code = 504

        def __init__(self, body: bytes) -> None:
            self.content = body

    messages: list = []
    asyncio.run(ha._send_wait_bound_refusal(
        _collect_send(messages), {"type": "http", "headers": [], "method": "GET"},
        "/v1/search",
        stages={"stage": STAGE_RETRIEVAL,
                "stages_ms": {STAGE_EMBED_GET: 40.0}}))
    body = messages[-1]["body"]
    assert "stage" in body.decode(), "precondition: the body carries the attribution"
    assert _verdict.is_transport_wait_bound_refusal(_Resp(body)) is True


def test_an_unrelated_extra_key_is_still_not_the_refusal():
    """The widening is a documented ALLOWLIST, not a wildcard: the #8579 rule —
    "never the message text alone" — still holds."""
    from tests import _verdict

    class _Resp:
        status_code = 504
        content = json.dumps({"detail": _TRANSPORT_WAIT_BOUND_MESSAGE,
                              "something_else": 1}).encode()

    assert _verdict.is_transport_wait_bound_refusal(_Resp()) is False


def test_the_jsonrpc_refusal_keeps_its_envelope_and_gains_the_stage():
    """``code`` + the exact neutral ``message`` is the refusal's IDENTITY
    (``tests/_verdict.py::is_transport_wait_bound_refusal``). The stage goes in
    ``data``, beside ``retry_after``, and must not touch either half."""
    messages: list = []
    asyncio.run(ha._send_wait_bound_refusal(
        _collect_send(messages), {"type": "http", "headers": [], "method": "POST"},
        "/mcp", stages={"stage": STAGE_RETRIEVAL, "stages_ms": {}}))
    error = _decode(messages)["error"]
    assert error["code"] == -32009
    assert error["message"] == _TRANSPORT_WAIT_BOUND_MESSAGE
    assert error["data"]["stage"] == STAGE_RETRIEVAL
    assert "retry_after" in error["data"]


def test_the_mcp_tool_refusal_carries_the_stage_without_touching_its_envelope():
    from tortoise.mcp_server import _wait_bound_refusal_result

    plain = _wait_bound_refusal_result("tortoise_search")
    staged = _wait_bound_refusal_result(
        "tortoise_search",
        stages={"stage": STAGE_EMBED_ENCODE, "stages_ms": {STAGE_EMBED_GET: 4.0}})

    plain_err = plain.structured_content["error"]
    staged_err = staged.structured_content["error"]
    assert staged_err["code"] == plain_err["code"]
    assert staged_err["message"] == plain_err["message"] == _TRANSPORT_WAIT_BOUND_MESSAGE
    assert "stage" not in plain_err["data"]      # additive only
    assert staged_err["data"]["stage"] == STAGE_EMBED_ENCODE
    assert staged_err["data"]["stages_ms"] == {STAGE_EMBED_GET: 4.0}
    assert staged_err["data"]["retry_after"] == plain_err["data"]["retry_after"]


def test_a_write_refusal_carries_the_stage_beside_its_committed_verdict():
    """``stage`` is a fact about the WAIT; ``committed`` is a fact about the
    WRITE. They cannot contradict, so both ride — the write arm included."""
    from tortoise.mcp_server import _wait_bound_refusal_result

    staged = _wait_bound_refusal_result(
        "tortoise_write_tool", dispatched=False,
        stages={"stage": STAGE_PRE_HANDLER, "stages_ms": {}})
    data = staged.structured_content["error"]["data"]
    assert data["stage"] == STAGE_PRE_HANDLER
    assert data["committed"] == "none"


# ── 5. the analytics row ────────────────────────────────────────────────────

def test_the_breach_telemetry_carries_the_stage_attribution(monkeypatch):
    """The row that exists to explain ``latency_ms`` must also explain WHAT the
    latency was. Captured at the one emit site's own writer."""
    captured: dict = {}

    real = ha._track_analytics_event

    def _fake(org_id, event, props):
        captured["event"] = event
        captured["props"] = dict(props)
        return real(org_id, event, props)

    # The emit dispatches to the telemetry pool; drive it synchronously instead
    # of racing a daemon thread.
    monkeypatch.setattr(ha, "_track_analytics_event", _fake)
    monkeypatch.setattr(
        "tortoise.monitoring.control_plane_worker",
        lambda _name: type("W", (), {"submit": staticmethod(
            lambda fn: (fn(), _Done())[1])})())

    ha._emit_wait_bound_breach(
        "org", "/v1/search", "GET", 24000,
        stages={"stage": STAGE_EMBED_ENCODE,
                "stages_ms": {STAGE_EMBED_GET: 8123.0}})

    assert captured["props"]["latency_ms"] == 24000
    assert captured["props"]["read_stage"] == STAGE_EMBED_ENCODE
    assert captured["props"]["read_stages_ms"] == {STAGE_EMBED_GET: 8123.0}


def test_the_breach_telemetry_emits_no_stage_keys_when_none_is_bound(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: captured.update(props=dict(props)))
    monkeypatch.setattr(
        "tortoise.monitoring.control_plane_worker",
        lambda _name: type("W", (), {"submit": staticmethod(
            lambda fn: (fn(), _Done())[1])})())

    ha._emit_wait_bound_breach("org", "/v1/search", "GET", 24000)

    assert "read_stage" not in captured["props"]
    assert "read_stages_ms" not in captured["props"]


def test_the_stage_props_are_allowlisted():
    """An unregistered prop is stripped in silence (#3821) — the #3359 loss
    mode. These two carry the whole point of the change."""
    assert "read_stage" in ha._ALLOWED_ANALYTICS_PROPS
    assert "read_stages_ms" in ha._ALLOWED_ANALYTICS_PROPS
    assert STAGES, "the vocabulary must be non-empty for the claim above"


class _Done:
    """Stand-in for the future ``_emit_wait_bound_breach`` tracks."""

    def add_done_callback(self, _cb):
        return None

    def cancelled(self):
        return False

    def exception(self):
        return None


# ── 6. the read path actually marks ────────────────────────────────────────

def _marks_inside_fts_query() -> set[str]:
    """AST pass: the ``_mark_read_stage(...)`` call sites in ``_tortoise_fts_query``.

    Structural on purpose. The alternative is to drive a real hybrid read, which
    needs a live graph AND the embeddings extra — and would then pass on a tree
    where the encode mark had been dropped from the one path that matters, if the
    test's own fixture happened to take a different branch. What this pins is the
    shape a refactor silently loses.
    """
    tree = ast.parse(_SDK.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_tortoise_fts_query":
            marks: set[str] = set()
            for inner in ast.walk(node):
                if (isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Name)
                        and inner.func.id == "_mark_read_stage"
                        and inner.args
                        and isinstance(inner.args[0], ast.Name)):
                    marks.add(inner.args[0].id)
            return marks
    raise AssertionError("_tortoise_fts_query not found in tortoise/sdk.py")


def test_the_search_path_marks_every_stage_the_issue_asked_about():
    """The issue's own question — "which stage exceeds the budget: FTS, the
    embedding call, the vector query, or the RRF merge" — is answerable only if
    each of those is marked. A missing mark is a stage the breach can never name."""
    marked = _marks_inside_fts_query()
    for constant in ("STAGE_EMBED_GET", "STAGE_EMBED_ENCODE", "STAGE_RETRIEVAL",
                     "STAGE_FUSION", "STAGE_EP_ANNOTATION", "STAGE_ORDERING",
                     "STAGE_RESPONSE"):
        assert constant in marked, f"{constant} is never marked in tortoise_fts_query"


def test_the_middleware_binds_the_timeline_around_the_handler_task():
    """The binding must straddle ``ensure_future`` — a timeline bound AFTER the
    task is created is not in the task's context, and every breach would then
    publish ``pre_handler`` for a read that ran perfectly."""
    source = (_REPO_ROOT / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    bind = source.index("_bind_read_stages(request_stages)")
    spawn = source.index(
        "task = asyncio.ensure_future(self.app(scope, receive, _guarded_send))")
    assert bind < spawn, "the read-stage binding must precede the task creation"


# ── 7. #16154: distinguish waiting from executing inside embed_encode ──────

def _fake_clock(monkeypatch):
    clock = {"t": 100.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    return clock


def _timing(view):
    detail = view.get(rs.ENCODE_TIMING_KEY)
    assert isinstance(detail, dict), view
    assert set(detail) == {"total_ms", "queue_ms", "call_ms", "other_ms"}
    assert abs(detail["total_ms"] - (
        detail["queue_ms"] + detail["call_ms"] + detail["other_ms"])) < 0.11
    return detail


def test_encode_timing_reconciles_across_cut_and_repeated_visits(monkeypatch):
    """The private breakdown uses one monotonic cut, derives `other` from the
    same total, and sums repeated embed_encode visits without losing the
    previously returned view."""
    clock = _fake_clock(monkeypatch)
    timeline = begin(started_at=100.0)
    with request_stages(timeline):
        clock["t"] = 100.1
        mark(STAGE_EMBED_GET)
        clock["t"] = 100.2
        mark(STAGE_EMBED_ENCODE)
        op = rs.current_encode_operation()
        assert op is not None, "a bound embed_encode stage must expose its op"
        clock["t"] = 100.25
        op.on_submitted(100.25)
        clock["t"] = 100.55
        op.on_batch_fired(100.55)
        clock["t"] = 100.60
        op.on_call_started(100.60)
        clock["t"] = 100.80
        during = timeline.snapshot()
        detail = _timing(during)
        # 100.2 -> 100.8 total; 100.25 -> 100.55 queued; 100.60 -> 100.80
        # executing; setup + batch preparation are the 100.0 other.
        assert detail == {"total_ms": 600.0, "queue_ms": 300.0,
                          "call_ms": 200.0, "other_ms": 100.0}
        frozen = json.loads(json.dumps(during))

        clock["t"] = 101.00
        op.on_call_finished(101.00)
        clock["t"] = 101.05
        op.on_submission_finished(101.05)
        clock["t"] = 101.10
        mark(STAGE_RETRIEVAL)
        after_first = timeline.snapshot()
        first = _timing(after_first)
        assert first["total_ms"] == 900.0
        assert first["queue_ms"] == 300.0
        assert first["call_ms"] == 400.0
        assert first["other_ms"] == 200.0
        assert after_first["stages_ms"][STAGE_EMBED_ENCODE] == 900.0

        # A second visit on the same timeline adds to the totals; the view
        # returned earlier owns its numbers and cannot be rewritten by later
        # observations or a later clock read.
        clock["t"] = 102.0
        mark(STAGE_EMBED_ENCODE)
        op2 = rs.current_encode_operation()
        assert op2 is not None and op2 is not op
        clock["t"] = 102.10
        op2.on_submitted(102.10)
        clock["t"] = 102.30
        live = timeline.snapshot()
        combined = _timing(live)
        assert combined == {"total_ms": 1200.0, "queue_ms": 500.0,
                            "call_ms": 400.0, "other_ms": 300.0}
        assert json.loads(json.dumps(during)) == frozen

        clock["t"] = 102.35
        op2.on_batch_fired(102.35)
        clock["t"] = 102.40
        op2.on_call_started(102.40)
        clock["t"] = 102.50
        op2.on_call_finished(102.50)
        clock["t"] = 102.55
        op2.on_submission_finished(102.55)
        clock["t"] = 102.60
        mark(STAGE_RESPONSE)
        final = _timing(timeline.snapshot())
        assert final["total_ms"] == 1500.0
        assert final["queue_ms"] == 550.0
        assert final["call_ms"] == 500.0
        assert abs(final["other_ms"] - 450.0) < 0.11


def test_encode_timing_preexisting_stage_before_submission_is_other(monkeypatch):
    """An observed embed_encode stage before submission has no queue/call
    boundary yet: all elapsed time is `other`, never inferred as queueing."""
    clock = _fake_clock(monkeypatch)
    timeline = begin(started_at=100.0)
    with request_stages(timeline):
        clock["t"] = 100.1
        mark(STAGE_EMBED_GET)
        clock["t"] = 100.2
        mark(STAGE_EMBED_ENCODE)
        clock["t"] = 100.5
        detail = _timing(timeline.snapshot())
        assert detail == {"total_ms": 300.0, "queue_ms": 0.0,
                          "call_ms": 0.0, "other_ms": 300.0}


def test_encode_timing_rounding_preserves_valid_small_other(monkeypatch):
    """Rounding must not drop a valid breakdown when a tiny drift would make
    `other` negative (old independent rounding returns None for the 0.1 /
    0.05 / 0.05 ms case), and must keep every part within display precision."""
    def _observe(start, fired, call_end, visited_end):
        clock = _fake_clock(monkeypatch)
        timeline = begin(started_at=0.0)
        with request_stages(timeline):
            clock["t"] = 0.0
            mark(STAGE_EMBED_ENCODE)
            op = rs.current_encode_operation()
            op.on_submitted(start)
            clock["t"] = fired
            op.on_batch_fired(fired)
            op.on_call_started(fired)
            clock["t"] = call_end
            op.on_call_finished(call_end)
            op.on_submission_finished(call_end)
            clock["t"] = visited_end
            mark(STAGE_RETRIEVAL)
            return _timing(timeline.snapshot())

    # Old code: total_pub=0.1, queue_pub=0.1, call_pub=0.1, drift=-0.1 ->
    # other_pub=-0.1 -> omitted entirely. New code must return a valid detail.
    tight = _observe(0.0, 0.00005, 0.0001, 0.0001)
    assert abs(tight["total_ms"] - (
        tight["queue_ms"] + tight["call_ms"] + tight["other_ms"])) < 1e-9
    assert tight["other_ms"] >= 0.0
    assert tight["total_ms"] == 0.1, tight

    # The review's small-other example must also remain within display
    # precision after reconciliation.
    small_other = _observe(0.0, 0.01005, 0.03010, 0.03012)
    assert small_other["other_ms"] >= 0.0
    assert abs(small_other["total_ms"] - (
        small_other["queue_ms"] + small_other["call_ms"]
        + small_other["other_ms"])) < 1e-9
    raw = {"total_ms": 30.12, "queue_ms": 10.05, "call_ms": 20.05,
           "other_ms": 0.02}
    for key, expected in raw.items():
        assert abs(small_other[key] - expected) <= 0.1 + 1e-6, small_other


def test_encode_timing_omits_ambiguous_or_invalid_observations(monkeypatch):
    """Concurrent/submitted-twice, contradictory boundaries and clock
    regression withhold the whole detail rather than double counting."""
    # Concurrent submissions on one visit.
    clock = _fake_clock(monkeypatch)
    timeline = begin(started_at=100.0)
    with request_stages(timeline):
        clock["t"] = 100.1
        mark(STAGE_EMBED_ENCODE)
        op = rs.current_encode_operation()
        clock["t"] = 100.2
        op.on_submitted(100.2)
        clock["t"] = 100.3
        op.on_submitted(100.3)
        clock["t"] = 100.4
        assert rs.ENCODE_TIMING_KEY not in timeline.snapshot()
        assert rs.ENCODE_TIMING_KEY not in timeline.wire_snapshot()

    # A call boundary before the batch fired is contradictory.
    clock = _fake_clock(monkeypatch)
    timeline = begin(started_at=200.0)
    clock["t"] = 200.0
    with request_stages(timeline):
        clock["t"] = 200.1
        mark(STAGE_EMBED_ENCODE)
        op = rs.current_encode_operation()
        clock["t"] = 200.2
        op.on_submitted(200.2)
        clock["t"] = 200.3
        op.on_call_started(200.3)
        clock["t"] = 200.4
        assert rs.ENCODE_TIMING_KEY not in timeline.snapshot()

    # Clock regression between the visit start and the snapshot cut.
    clock = _fake_clock(monkeypatch)
    timeline = begin(started_at=300.0)
    with request_stages(timeline):
        clock["t"] = 300.1
        mark(STAGE_EMBED_ENCODE)
        clock["t"] = 299.0
        assert rs.ENCODE_TIMING_KEY not in timeline.snapshot()



def test_encode_timing_finish_reconciles_reordered_callbacks(monkeypatch):
    """Callback timestamps are read outside the timeline lock. Reordering a
    callback relative to finish must give the same result either way: events
    after finish are ignored/capped, and events before finish are applied."""
    methods = {
        "submitted": "on_submitted", "fired": "on_batch_fired",
        "call_started": "on_call_started",
        "call_finished": "on_call_finished",
        "finished": "on_submission_finished",
    }

    def _run(events, visit_end):
        clock = _fake_clock(monkeypatch)
        timeline = begin(started_at=0.0)
        with request_stages(timeline):
            clock["t"] = 0.0
            mark(STAGE_EMBED_ENCODE)
            op = rs.current_encode_operation()
            for kind, at in events:
                getattr(op, methods[kind])(at)
            clock["t"] = visit_end
            mark(STAGE_RETRIEVAL)
            return _timing(timeline.snapshot())

    scenarios = [
        # finish during factory; call starts after finish -> late call ignored.
        ({"total_ms": 2.5, "queue_ms": 1.0, "call_ms": 0.0,
          "other_ms": 1.5},
         0.0025,
         [("submitted", 0.0), ("fired", 0.001),
          ("call_started", 0.002), ("finished", 0.0015)],
         [("submitted", 0.0), ("fired", 0.001),
          ("finished", 0.0015), ("call_started", 0.002)]),
        # late call completion after finish must clamp to the finish instant.
        ({"total_ms": 5.0, "queue_ms": 1.0, "call_ms": 1.0,
          "other_ms": 3.0},
         0.005,
         [("submitted", 0.0), ("fired", 0.001), ("call_started", 0.002),
          ("call_finished", 0.004), ("finished", 0.003)],
         [("submitted", 0.0), ("fired", 0.001), ("call_started", 0.002),
          ("finished", 0.003), ("call_finished", 0.004)]),
        # a batch fire after finish closes the queue at finish, not at fire.
        ({"total_ms": 3.0, "queue_ms": 1.5, "call_ms": 0.0,
          "other_ms": 1.5},
         0.003,
         [("submitted", 0.0), ("fired", 0.002), ("finished", 0.0015)],
         [("submitted", 0.0), ("finished", 0.0015), ("fired", 0.002)]),
        # callbacks timestamped BEFORE finish still count when applied after it.
        ({"total_ms": 2.0, "queue_ms": 1.0, "call_ms": 0.2,
          "other_ms": 0.8},
         0.002,
         [("submitted", 0.0), ("fired", 0.001), ("call_started", 0.0012),
          ("call_finished", 0.0014), ("finished", 0.0015)],
         [("submitted", 0.0), ("fired", 0.001),
          ("finished", 0.0015), ("call_started", 0.0012),
          ("call_finished", 0.0014)]),
    ]
    for expected, visit_end, order_a, order_b in scenarios:
        assert _run(order_a, visit_end) == pytest.approx(expected)
        assert _run(order_b, visit_end) == pytest.approx(expected)


def test_encode_timing_stage_transition_detaches_old_operation(monkeypatch):
    """A late callback from a closed visit cannot attach to the next visit on
    the same timeline."""
    clock = _fake_clock(monkeypatch)
    timeline = begin(started_at=400.0)
    with request_stages(timeline):
        clock["t"] = 400.1
        mark(STAGE_EMBED_ENCODE)
        op_a = rs.current_encode_operation()
        clock["t"] = 400.2
        op_a.on_submitted(400.2)
        clock["t"] = 400.3
        op_a.on_batch_fired(400.3)
        clock["t"] = 400.4
        op_a.on_call_started(400.4)
        clock["t"] = 400.5
        mark(STAGE_RETRIEVAL)
        clock["t"] = 401.0
        mark(STAGE_EMBED_ENCODE)
        op_b = rs.current_encode_operation()
        assert op_b is not None and op_b is not op_a
        clock["t"] = 401.1
        op_b.on_submitted(401.1)
        clock["t"] = 401.4
        # Late callback from A while B is open/queued must be ignored.
        clock["t"] = 401.5
        op_a.on_call_finished(401.5)
        op_a.on_submission_finished(401.5)
        clock["t"] = 401.6
        detail = _timing(timeline.snapshot())
        # A: 400.1->400.5 = 400 total, queue 100, open call closed at 400.5
        # = 100, other 200. B: 401.0->401.6 = 600 total, queue 500, call 0,
        # other 100. A's late 401.5 finish did not move either total.
        assert detail == {"total_ms": 1000.0, "queue_ms": 600.0,
                          "call_ms": 100.0, "other_ms": 300.0}


def test_encode_timing_is_log_only_and_public_contracts_unchanged(monkeypatch):
    """The breakdown never enters the wire body or analytics selection; the
    unmarked/capture/outside-encoding paths publish nothing, and the warning
    formats only bounded numeric detail."""
    clock = _fake_clock(monkeypatch)
    timeline = begin(started_at=500.0)
    with request_stages(timeline):
        clock["t"] = 500.1
        mark(STAGE_EMBED_ENCODE)
        op = rs.current_encode_operation()
        clock["t"] = 500.2
        op.on_submitted(500.2)
        clock["t"] = 500.3
        op.on_batch_fired(500.3)
        clock["t"] = 500.4
        op.on_call_started(500.4)
        clock["t"] = 500.6
        snapshot = timeline.snapshot()
        wire = timeline.wire_snapshot()
    _timing(snapshot)
    assert wire == {"stage": STAGE_EMBED_ENCODE,
                    "stages_ms": snapshot["stages_ms"]}
    assert "encode_timing" not in json.dumps(wire)

    # Both refusal surfaces serialize the SAME body from a wire view; the
    # baseline (same stage/stages_ms, no timing key) is byte-identical. REST
    # and JSON-RPC envelopes/IDs are unchanged.
    baseline = {"stage": STAGE_EMBED_ENCODE,
                "stages_ms": snapshot["stages_ms"]}
    messages_a, messages_b = [], []
    for messages, stages in ((messages_a, wire), (messages_b, baseline)):
        asyncio.run(ha._send_wait_bound_refusal(
            _collect_send(messages),
            {"type": "http", "headers": [], "method": "GET"},
            "/v1/search", stages=stages))
    assert messages_a[-1]["body"] == messages_b[-1]["body"]
    assert "encode_timing" not in messages_a[-1]["body"].decode()

    jr_a, jr_b = [], []
    for messages, stages in ((jr_a, wire), (jr_b, baseline)):
        asyncio.run(ha._send_wait_bound_refusal(
            _collect_send(messages),
            {"type": "http", "headers": [], "method": "POST"},
            "/mcp", stages=stages))
    assert _decode(jr_a) == _decode(jr_b)
    assert "encode_timing" not in json.dumps(_decode(jr_a))

    # Selected analytics props are identical with and without the private key.
    real_emit = ha._emit_wait_bound_breach

    def _capture(stages):
        cap: dict = {}

        def _record_props(org, ev, props):
            cap["props"] = dict(props)

        monkeypatch.setattr(ha, "_track_analytics_event", _record_props)
        monkeypatch.setattr(
            "tortoise.monitoring.control_plane_worker",
            lambda _name: type("W", (), {"submit": staticmethod(
                lambda fn: (fn(), _Done())[1])})())
        real_emit("org", "/v1/search", "GET", 12000, stages=stages)
        return cap["props"]

    analytics_baseline = {
        k: v for k, v in snapshot.items() if k != rs.ENCODE_TIMING_KEY}
    props_with = _capture(snapshot)
    props_without = _capture(analytics_baseline)
    assert props_with == props_without
    assert "encode_timing" not in props_with
    assert set(props_with) <= ha._ALLOWED_ANALYTICS_PROPS

    # The warning carries the numeric breakdown; malformed/leaky detail is
    # never echoed.
    line = rs.log_suffix(snapshot)
    assert "encode_timing=" in line
    for value in (snapshot["encode_timing"][k]
                  for k in ("total_ms", "queue_ms", "call_ms", "other_ms")):
        assert str(value) in line
    leaky = {"stage": STAGE_EMBED_ENCODE, "stages_ms": {},
             "encode_timing": {"total_ms": "sentinel-leak"}}
    assert "sentinel-leak" not in rs.log_suffix(leaky)

    # Unmarked, capture and outside-encoding visits publish no encode timing.
    unmarked = begin(started_at=600.0)
    assert rs.ENCODE_TIMING_KEY not in unmarked.snapshot()
    capture = begin(started_at=600.0)
    with request_stages(capture):
        clock["t"] = 600.1
        mark(rs.STAGE_CAPTURE_GATES)
        clock["t"] = 600.2
        mark(rs.STAGE_CAPTURE_WRITE)
        assert rs.ENCODE_TIMING_KEY not in capture.snapshot()
        assert "encode_timing" not in json.dumps(capture.wire_snapshot())
    outside = begin(started_at=700.0)
    with request_stages(outside):
        clock["t"] = 700.1
        mark(STAGE_RETRIEVAL)
        assert rs.current_encode_operation() is None
        assert rs.ENCODE_TIMING_KEY not in outside.snapshot()


class _GateBacking:
    """A backing whose FIRST encode blocks until released (event-controlled)."""

    name = "gate"

    def __init__(self) -> None:
        self.first_entered = threading.Event()
        self.release_first = threading.Event()
        self.second_call = threading.Event()
        self._count = 0
        self._lock = threading.Lock()

    def encode(self, texts, *, timeout_s=None):
        with self._lock:
            n = self._count
            self._count += 1
        if n == 0:
            self.first_entered.set()
            if not self.release_first.wait(15.0):
                raise AssertionError("test never released the held encode")
        else:
            self.second_call.set()
        return [[0.25] for _ in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


@pytest.mark.asyncio
async def test_rest_refusal_distinguishes_queued_from_executing_encode(
        monkeypatch, caplog):
    """Real middleware + collector + backing: a held queue and a held backing
    call produce different numeric warning details, while the outer body,
    analytics props and counter stay unchanged."""
    from test_transport_wait_bound import _drive, _scope

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.25)
    seen: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org, ev, props: seen.append((ev, dict(props))))
    monkeypatch.setattr(
        "tortoise.monitoring.control_plane_worker",
        lambda _name: type("W", (), {"submit": staticmethod(
            lambda fn: (fn(), _Done())[1])})())

    observed = {}
    for hold in ("queued", "running"):
        backing = _GateBacking()
        es.install_backing(backing)
        blocking_thread = None
        try:
            if hold == "queued":
                blocking_thread = threading.Thread(
                    target=lambda: es.encode_query("blocker"), daemon=True)
                blocking_thread.start()
                assert backing.first_entered.wait(10.0), (
                    "the blocker never entered the backing")

            done = threading.Event()
            encode_started = threading.Event()

            def _encode(done=done, encode_started=encode_started) -> None:
                try:
                    encode_started.set()
                    es.encode_query("target-query-sentinel")
                finally:
                    done.set()

            async def app(scope, receive, send):
                mark(STAGE_EMBED_ENCODE)
                await asyncio.to_thread(_encode)

            baseline_counts = monitoring.wait_bound_breach_counts()["total"]
            seen.clear()
            caplog.clear()
            with caplog.at_level("WARNING"):
                scope = _scope("/v1/search", headers=(
                    ("x-identity-sentinel", "identity-sentinel-rest"),))
                scope["state"] = {"org_id": "org-sentinel-rest"}
                drive = asyncio.ensure_future(
                    _drive(ha.WaitBoundMiddleware(app), scope))
                await asyncio.to_thread(encode_started.wait, 10.0)
                if hold == "queued":
                    def _queued() -> bool:
                        deadline = time.monotonic() + 5.0
                        while time.monotonic() < deadline:
                            collector = es._collector
                            if collector is not None and len(collector._queue) >= 1:
                                return True
                            threading.Event().wait(0.005)
                        return False
                    assert await asyncio.to_thread(_queued), (
                        "the target never queued behind the held batch")
                    assert not backing.second_call.is_set()
                else:
                    assert await asyncio.to_thread(
                        backing.first_entered.wait, 10.0), (
                        "the target never entered the held backing call")
                rec = await drive
            logs = [r.getMessage() for r in caplog.records
                    if "transport wait bound" in r.getMessage()]
            assert len(logs) == 1, f"expected one breach warning, got {logs}"
            warning = logs[0]
            match = re.search(
                r"encode_timing=\{'total_ms': [0-9.]+, "
                r"'queue_ms': ([0-9.]+), 'call_ms': ([0-9.]+), "
                r"'other_ms': [0-9.]+\}", warning)
            assert match, f"warning lacks numeric encode timing: {warning}"
            queue_ms, call_ms = float(match.group(1)), float(match.group(2))
            assert f"stage={STAGE_EMBED_ENCODE}" in warning
            assert "target-query-sentinel" not in warning
            assert "identity-sentinel-rest" not in warning
            assert "org-sentinel-rest" not in warning
            body = rec.json
            assert set(body) <= {"detail", "stage", "stages_ms"}
            assert body["stage"] == STAGE_EMBED_ENCODE
            assert "encode_timing" not in rec.body.decode()
            assert "target-query-sentinel" not in rec.body.decode()
            assert "identity-sentinel-rest" not in rec.body.decode()
            assert "org-sentinel-rest" not in rec.body.decode()
            assert "pre_handler_parts" not in rec.body.decode()
            breach = [props for ev, props in seen
                      if ev == ha._TRANSPORT_WAIT_BOUND_EVENT]
            assert len(breach) == 1, breach
            assert "encode_timing" not in breach[0]
            assert set(breach[0]) <= ha._ALLOWED_ANALYTICS_PROPS
            assert "target-query-sentinel" not in json.dumps(breach[0])
            assert "identity-sentinel-rest" not in json.dumps(breach[0])
            assert "org-sentinel-rest" not in json.dumps(breach[0])
            after_counts = monitoring.wait_bound_breach_counts()["total"]
            assert after_counts - baseline_counts == 1

            observed[hold] = (queue_ms, call_ms)
            backing.release_first.set()
            if blocking_thread is not None:
                blocking_thread.join(timeout=10.0)
            assert await asyncio.to_thread(done.wait, 15.0), (
                "the abandoned handler encode never finished after release")
            await asyncio.sleep(0)
        finally:
            backing.release_first.set()
            if blocking_thread is not None:
                blocking_thread.join(timeout=10.0)
            es.install_backing(None)

    q_queue, q_call = observed["queued"]
    r_queue, r_call = observed["running"]
    assert q_queue > 100.0 and q_call < 50.0, observed
    assert r_call > 100.0 and r_queue < 50.0, observed


@pytest.mark.asyncio
async def test_reverse_order_breach_with_timing_detail_counts_once_and_logs_once(
        monkeypatch, caplog):
    """An MCP-first refusal followed by outer transport expiry keeps the
    documented #10602 two emissions / one counter behavior while carrying the
    private timing detail only on the warning, in one warning line."""
    from test_transport_wait_bound import _drive, _scope

    from tortoise import mcp_server as ms

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    shared_state: dict = {}
    monkeypatch.setattr(ms, "_wait_bound_state", lambda: shared_state)
    seen: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org, ev, props: seen.append((ev, dict(props))))
    monkeypatch.setattr(
        "tortoise.monitoring.control_plane_worker",
        lambda _name: type("W", (), {"submit": staticmethod(
            lambda fn: (fn(), _Done())[1])})())
    baseline = monitoring.wait_bound_breach_counts()

    async def seam_first_app(scope, receive, send):
        mark(STAGE_EMBED_ENCODE)
        timeline = rs.current_stages()
        assert timeline is not None
        op = rs.current_encode_operation()
        assert op is not None
        now = rs.time.monotonic()
        op.on_submitted(now)
        op.on_batch_fired(now)
        op.on_call_started(now)
        op.on_call_finished(now)
        op.on_submission_finished(now)
        snapshot = timeline.snapshot()
        assert rs.ENCODE_TIMING_KEY in snapshot
        ms._emit_mcp_wait_bound_breach_off_loop(
            "org-1", 1, "probe-tool", stages=snapshot)
        await asyncio.sleep(0.25)
        await send({"type": "http.response.start", "status": 200,
                    "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = ha.WaitBoundMiddleware(seam_first_app)
    scope = _scope("/mcp/", method="POST")
    scope["state"] = shared_state
    caplog.clear()
    with caplog.at_level("WARNING"):
        rec = await _drive(mw, scope)
    try:
        assert rec.status == 504
        body = rec.json
        if "error" in body:
            assert set(body) <= {"jsonrpc", "id", "error"}, body
            data = body["error"]["data"]
            assert set(data) <= {"retry_after", "stage", "stages_ms"}, data
            assert data.get("stage") == STAGE_EMBED_ENCODE, data
        else:
            assert set(body) <= {"detail", "stage", "stages_ms"}, body
        assert "encode_timing" not in rec.body.decode()
        assert "pre_handler_parts" not in rec.body.decode()
        warnings = [r.getMessage() for r in caplog.records
                    if "transport wait bound" in r.getMessage()]
        assert len(warnings) == 1, warnings
        assert "encode_timing=" in warnings[0]
        # #10602: the seam emission and the outer middleware's emission both
        # survive; analytics selection omits the private detail on both.
        assert len(seen) == 2, seen
        for ev, props in seen:
            assert ev == ha._TRANSPORT_WAIT_BOUND_EVENT
            assert "encode_timing" not in props
            assert set(props) <= ha._ALLOWED_ANALYTICS_PROPS
        now_counts = monitoring.wait_bound_breach_counts()
        assert now_counts["total"] - baseline["total"] == 1
        assert (now_counts["by_surface"].get("mcp", 0)
                - baseline["by_surface"].get("mcp", 0)) == 1
        assert (now_counts["by_surface"].get("rest", 0)
                - baseline["by_surface"].get("rest", 0)) == 0
    finally:
        ms._pending_mcp_wait_bound_telemetry.clear()


# ── #16154: real mounted REST/MCP final refusal omission controls ───────────

class _RestGateBacking:
    """First encode blocks (blocker); later calls record inputs and answer."""

    name = "rest-gate"

    def __init__(self) -> None:
        self.first_entered = threading.Event()
        self.release_first = threading.Event()
        self.later_call = threading.Event()
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()
        self._n = 0

    def encode(self, texts, *, timeout_s=None):
        with self._lock:
            n = self._n
            self._n += 1
            self.calls.append(list(texts))
        if n == 0:
            self.first_entered.set()
            if not self.release_first.wait(15.0):
                raise AssertionError("test never released the held encode")
        else:
            self.later_call.set()
        return [[0.5] * 384 for _ in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


@pytest.fixture
def hosted_rest_client(tmp_path, monkeypatch):
    """Real FastAPI hosted app over a disposable embedded DB, with auth
    overridden to the test team (same shape as tests/test_hosted_api.client)."""
    from fastapi.testclient import TestClient

    from tests.test_hosted_api import (
        TEST_TEAM,
        _patch_tortoise_sdk_init,
        _pin_db_path,
        _restore_db_path,
        _restore_tortoise_sdk_init,
    )

    db_path = str(tmp_path / "issue-16154-rest.db")
    orig_init = _patch_tortoise_sdk_init(db_path)
    prev_db = _pin_db_path(db_path)
    ha.app.dependency_overrides[ha.get_current_org] = lambda: dict(TEST_TEAM)
    try:
        with TestClient(ha.app, raise_server_exceptions=False) as tc:
            yield tc
    finally:
        ha.app.dependency_overrides.clear()
        _restore_db_path(prev_db)
        _restore_tortoise_sdk_init(orig_init)


@pytest.mark.parametrize("status_on", [False, True], ids=["status-off", "status-on"])
def test_rest_search_final_refusal_omits_queued_query_and_keeps_late_normal(
        hosted_rest_client, force_embedder_on, monkeypatch, status_on):
    """#16154 R1: a real outer HTTP 504 on GET /v1/search omits the queued
    query before the model, preserves the wire refusal, closes the SDK, lets
    the abandoned task complete normally, drains the tracker and recovers."""
    if status_on:
        monkeypatch.setenv("TORTOISE_READ_STATUS", "1")
    else:
        monkeypatch.delenv("TORTOISE_READ_STATUS", raising=False)
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 1.5)
    # #16684 bounds dense query embeds below the transport wait bound so a
    # saturated embed seam degrades cleanly to FTS; lift it here so the outer
    # 504 transport wait bound expires first (same seam as
    # tests/test_10893_pre_handler_parts.py).
    monkeypatch.setattr(es, "resolve_query_embed_budget_s", lambda **kw: 20.0)
    backing = _RestGateBacking()
    es.install_backing(backing)
    blocker = threading.Thread(
        target=lambda: es.encode_query("rest-blocker"), daemon=True)
    late: dict = {"tasks": [], "done": threading.Event()}
    real_track = ha._track_wait_bound_request
    close_count = {"n": 0}
    real_close = ha.TortoiseSDK.close
    offloads: list[tuple] = []
    real_record_offload = monitoring.record_control_plane_offload

    def _record_offload(op, duration_s, *, outcome, pool):
        offloads.append((op, outcome, pool))
        return real_record_offload(op, duration_s, outcome=outcome, pool=pool)

    monkeypatch.setattr(monitoring, "record_control_plane_offload",
                        _record_offload)

    def _track(task):
        late["tasks"].append(task)

        def _completed(t):
            late["cancelled"] = t.cancelled()
            try:
                late["error"] = t.exception()
            except BaseException as exc:  # pragma: no cover
                late["error"] = exc
            finally:
                late["done"].set()

        task.add_done_callback(_completed)
        real_track(task)

    def _close(self):
        close_count["n"] += 1
        return real_close(self)

    monkeypatch.setattr(ha, "_track_wait_bound_request", _track)
    monkeypatch.setattr(ha.TortoiseSDK, "close", _close)
    response: dict = {}
    try:
        blocker.start()
        assert backing.first_entered.wait(10.0)

        def _request():
            try:
                response["r"] = hosted_rest_client.get(
                    "/v1/search", params={
                        "q": "rest-search-sentinel-16154", "limit": 3})
            except BaseException as exc:
                response["error"] = exc

        request_thread = threading.Thread(target=_request, daemon=True)
        request_thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            collector = es._collector
            if collector is not None and len(collector._queue) >= 1:
                break
            threading.Event().wait(0.005)
        assert es._collector is not None and len(es._collector._queue) >= 1, (
            "the REST search query never queued behind the held batch")
        request_thread.join(timeout=15.0)
        assert not request_thread.is_alive()
        assert "error" not in response, response
        r = response["r"]
        assert r.status_code == 504, r.text
        assert "encode_timing" not in r.text
        assert "rest-search-sentinel-16154" not in r.text
        assert "rest-blocker" not in r.text
        assert len(late["tasks"]) == 1, late

        backing.release_first.set()
        blocker.join(timeout=10.0)
        assert late["done"].wait(15.0), (
            "the abandoned REST search task never completed")
        assert late.get("cancelled") is False, late
        assert late.get("error") is None, late
        assert not ha._pending_wait_bound_requests, (
            f"the wait-bound tracker did not drain: "
            f"{ha._pending_wait_bound_requests!r}")
        assert close_count["n"] >= 1, "the REST search did not close its SDK"
        assert not backing.later_call.is_set(), backing.calls
        assert all("rest-search-sentinel-16154" not in " ".join(batch)
                   for batch in backing.calls), backing.calls
        search_completed = [row for row in offloads
                            if row[0] == "search" and row[1] == "completed"]
        assert len(search_completed) == 1, (
            f"the omitted search should record one completed offload: "
            f"{offloads}")
        assert not [row for row in offloads
                    if row[0] == "search" and row[1] == "domain_error"], (
            f"an omitted search recorded a false domain_error offload: "
            f"{offloads}")
    finally:
        backing.release_first.set()
        if blocker.is_alive():
            blocker.join(timeout=10.0)
        es.install_backing(None)
        monkeypatch.setattr(ha, "_track_wait_bound_request", real_track)
        monkeypatch.setattr(ha.TortoiseSDK, "close", real_close)
        monkeypatch.setattr(monitoring, "record_control_plane_offload",
                            real_record_offload)

    # Subsequent healthy request still answers (and respects its flag shape).
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 10.0)
    r = hosted_rest_client.get(
        "/v1/search", params={"q": "healthy rest recovery", "limit": 3})
    assert r.status_code == 200, r.text
    assert "results" in r.json()


def test_rest_issue_insight_final_refusal_omits_queued_query(
        hosted_rest_client, force_embedder_on, monkeypatch):
    """#16154 R1: the outer HTTP 504 on GET /v1/issue-insight omits the queued
    semantic query, leaves the wire refusal clean and lets the late task end
    normally without a false 500."""
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 1.5)
    # #16684 bounds dense query embeds below the transport wait bound so a
    # saturated embed seam degrades cleanly to FTS; lift it here so the outer
    # 504 transport wait bound expires first (same seam as
    # tests/test_10893_pre_handler_parts.py).
    monkeypatch.setattr(es, "resolve_query_embed_budget_s", lambda **kw: 20.0)
    backing = _RestGateBacking()
    es.install_backing(backing)
    blocker = threading.Thread(
        target=lambda: es.encode_query("rest-blocker"), daemon=True)
    late: dict = {"tasks": [], "done": threading.Event()}
    lifecycle = {"created": 0, "closed": 0, "closed_early": False}
    real_data_sdk = ha._data_sdk_offloaded

    class _SdkProxy:
        def __init__(self, sdk):
            self._sdk = sdk

        def __getattr__(self, name):
            return getattr(self._sdk, name)

        def close(self):
            lifecycle["closed"] += 1
            return self._sdk.close()

    async def _data_sdk_spy(org, **kwargs):
        sdk = await real_data_sdk(org, **kwargs)
        lifecycle["created"] += 1
        return _SdkProxy(sdk)

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _data_sdk_spy)
    baseline_breaches = monitoring.wait_bound_breach_counts()["total"]
    real_track = ha._track_wait_bound_request

    def _track(task):
        late["tasks"].append(task)

        def _completed(t):
            late["cancelled"] = t.cancelled()
            try:
                late["error"] = t.exception()
            except BaseException as exc:  # pragma: no cover
                late["error"] = exc
            finally:
                late["done"].set()

        task.add_done_callback(_completed)
        real_track(task)

    monkeypatch.setattr(ha, "_track_wait_bound_request", _track)
    response: dict = {}

    def _request():
        try:
            response["r"] = hosted_rest_client.get(
                "/v1/issue-insight",
                params={"title": "rest-issue-sentinel-16154", "limit": 2})
        except BaseException as exc:
            response["error"] = exc

    try:
        blocker.start()
        assert backing.first_entered.wait(10.0)
        request_thread = threading.Thread(target=_request, daemon=True)
        request_thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            collector = es._collector
            if collector is not None and len(collector._queue) >= 1:
                break
            threading.Event().wait(0.005)
        assert es._collector is not None and len(es._collector._queue) >= 1, (
            "the issue-insight query never queued behind the held batch")
        request_thread.join(timeout=15.0)
        assert not request_thread.is_alive()
        assert "error" not in response, response
        r = response["r"]
        assert r.status_code == 504, r.text
        assert "rest-issue-sentinel-16154" not in r.text
        assert "encode_timing" not in r.text
        assert "pre_handler_parts" not in r.text
        assert len(late["tasks"]) == 1, late
        assert lifecycle["created"] == 1 and lifecycle["closed"] == 0, lifecycle
        assert monitoring.wait_bound_breach_counts()["total"] == (
            baseline_breaches + 1)

        backing.release_first.set()
        blocker.join(timeout=10.0)
        assert late["done"].wait(15.0), (
            "the abandoned REST issue-insight task never completed")
        assert late.get("cancelled") is False, late
        assert late.get("error") is None, late
        assert not ha._pending_wait_bound_requests
        assert not backing.later_call.is_set(), backing.calls
        assert all("rest-issue-sentinel-16154" not in " ".join(batch)
                   for batch in backing.calls), backing.calls
        assert lifecycle["closed"] == 0, (
            "the existing issue-insight SDK lifecycle changed")
    finally:
        backing.release_first.set()
        if blocker.is_alive():
            blocker.join(timeout=10.0)
        es.install_backing(None)
        monkeypatch.setattr(ha, "_data_sdk_offloaded", real_data_sdk)
        monkeypatch.setattr(ha, "_track_wait_bound_request", real_track)


def test_rest_read_pool_timeout_is_not_a_final_transport_refusal(
        hosted_rest_client, force_embedder_on, monkeypatch):
    """#16154 R1: the real 8 s read-pool bound wins with 503 while a query is
    pending; it does not publish transport refusal, so the query still encodes
    after release and transport breach accounting is unchanged."""
    assert monitoring.read_offload_timeout_s() == 8.0
    # #16684 bounds dense query embeds to 2.5 s; lift it here so the real 8 s
    # read-pool 503 expires while the query is still queued.
    monkeypatch.setattr(es, "resolve_query_embed_budget_s", lambda **kw: 20.0)
    backing = _RestGateBacking()
    es.install_backing(backing)
    blocker = threading.Thread(
        target=lambda: es.encode_query("rest-blocker"), daemon=True)
    done_read = threading.Event()
    finished = {"n": 0}
    real_fts = ha.TortoiseSDK._tortoise_fts_query

    def _fts_spy(self, *args, **kwargs):
        try:
            return real_fts(self, *args, **kwargs)
        finally:
            finished["n"] += 1
            done_read.set()

    monkeypatch.setattr(ha.TortoiseSDK, "_tortoise_fts_query", _fts_spy)
    close_count = {"n": 0}
    real_close = ha.TortoiseSDK.close

    def _close_spy(self):
        close_count["n"] += 1
        return real_close(self)

    monkeypatch.setattr(ha.TortoiseSDK, "close", _close_spy)
    response: dict = {}

    def _request():
        try:
            response["r"] = hosted_rest_client.get(
                "/v1/search",
                params={"q": "read-pool-sentinel-16154", "limit": 3})
        except BaseException as exc:
            response["error"] = exc

    baseline = monitoring.wait_bound_breach_counts()["total"]
    try:
        blocker.start()
        assert backing.first_entered.wait(10.0)
        request_thread = threading.Thread(target=_request, daemon=True)
        request_thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            collector = es._collector
            if collector is not None and len(collector._queue) >= 1:
                break
            threading.Event().wait(0.005)
        assert es._collector is not None and len(es._collector._queue) >= 1, (
            "the REST query never queued behind the held batch")
        request_thread.join(timeout=15.0)
        assert not request_thread.is_alive()
        assert "error" not in response, response
        r = response["r"]
        assert r.status_code == 503, r.text
        assert monitoring.wait_bound_breach_counts()["total"] == baseline, (
            "a read-pool 503 was counted as a transport wait-bound refusal")
        backing.release_first.set()
        blocker.join(timeout=10.0)
        assert backing.later_call.wait(10.0), (
            "the pending query was omitted by the read-pool 503 instead of "
            f"encoding after release: {backing.calls}")
        assert any("read-pool-sentinel-16154" in " ".join(batch)
                   for batch in backing.calls), backing.calls
        assert done_read.wait(10.0), (
            "the abandoned read worker did not finish after release")
        assert finished["n"] == 1, finished
        assert close_count["n"] >= 1, "the route did not close its SDK"
        assert not ha._pending_wait_bound_requests, (
            "the wait-bound tracker did not drain after the read-pool 503")
    finally:
        backing.release_first.set()
        if blocker.is_alive():
            blocker.join(timeout=10.0)
        es.install_backing(None)
        monkeypatch.setattr(ha.TortoiseSDK, "_tortoise_fts_query", real_fts)
        monkeypatch.setattr(ha.TortoiseSDK, "close", real_close)


@pytest.mark.asyncio
async def test_response_started_and_completed_paths_do_not_publish_refusal(
        monkeypatch):
    """#16154 R1: a started response (outer wait elapsed while answer still
    viable) and a completed task in the timeout race never publish a refusal;
    a live query in the started continuation still encodes."""
    from test_transport_wait_bound import _drive, _scope

    from tortoise import query_refusal as qr

    class _LiveBacking:
        name = "live"

        def __init__(self):
            self.calls = []

        def encode(self, texts, *, timeout_s=None):
            self.calls.append(list(texts))
            return [[1.0] for _ in texts]

        def close(self):
            return None

        def describe(self):
            return {"backing": self.name}

    backing = _LiveBacking()
    es.install_backing(backing)
    captured = {}
    started = threading.Event()
    release = threading.Event()

    async def _streaming_app(scope, receive, send):
        captured["signal"] = qr.current_read_signal()
        captured["timeline"] = rs.current_stages()
        if captured["timeline"] is not None:
            mark(STAGE_EMBED_ENCODE)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        started.set()
        await asyncio.to_thread(release.wait, 10.0)
        captured["value"] = es.encode_query("started-live-sentinel")
        await send({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.1)
    try:
        drive = asyncio.ensure_future(
            _drive(ha.WaitBoundMiddleware(_streaming_app),
                   _scope("/v1/search")))
        assert await asyncio.to_thread(started.wait, 10.0)
        await asyncio.sleep(0.25)
        assert not drive.done(), (
            "the middleware completed before the started response was released")
        release.set()
        rec = await asyncio.wait_for(drive, timeout=10.0)
        assert rec.starts, "the started response was never written"
        assert captured["signal"] is not None
        assert captured["signal"].refused() is False, (
            "response-start continuation published a final refusal")
        assert captured.get("value") == [1.0]
        assert backing.calls == [["started-live-sentinel"]]

        # Completed-before-timeout control: no publish either.
        captured.clear()

        async def _quick_app(scope, receive, send):
            captured["signal"] = qr.current_read_signal()
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"ok"})

        rec2 = await _drive(ha.WaitBoundMiddleware(_quick_app),
                            _scope("/v1/search"))
        assert rec2.status == 200
        assert captured["signal"] is not None
        assert captured["signal"].refused() is False
    finally:
        release.set()
        es.install_backing(None)


class _R4CountingModel:
    """A tiny deterministic chatty encoder that counts every direct model call."""

    def encode(self, texts, show_progress_bar=False, **kwargs):
        self.calls.append(list(texts))
        return [[1.0] + [0.0] * 383 for _ in texts]

    def __init__(self):
        self.calls: list[list[str]] = []


class _R4NullBacking:
    name = "r4-null"

    def __init__(self):
        self.calls: list[list[str]] = []

    def encode(self, texts, *, timeout_s=None):
        self.calls.append(list(texts))
        return None

    def close(self):
        return None

    def describe(self):
        return {"backing": self.name}


def _setup_r4_sdk(tmp_path, monkeypatch, *, remote):
    """A populated no-match SDK graph plus counting model/backing seams."""
    import tortoise.embeddings as emb
    import tortoise.fallback_snapshot as fs
    from tortoise import embed_seam as es
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setattr(emb, "compute_embedding",
                        staticmethod(lambda *a, **k: None))
    model = _R4CountingModel()
    monkeypatch.setattr(
        emb.EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: model))
    monkeypatch.setattr(
        es, "resolve_backing",
        lambda *a, **k: es.BACKING_WORKER if remote else es.BACKING_INPROCESS)
    backing = _R4NullBacking()
    es.install_backing(backing)
    sdk = TortoiseSDK(str(tmp_path / f"r4-{'remote' if remote else 'local'}.db"))
    sdk._create_point(
        "statement", "pricing memory tier one", id="r4pointone",
        status="draft")
    sdk._create_point(
        "statement", "pricing memory tier two", id="r4pointtwo",
        status="draft")
    proj = sdk._get_proj()
    return sdk, model, backing, fs, proj


@pytest.mark.parametrize("remote", [False, True], ids=["inprocess", "remote"])
def test_omission_never_enters_fallback_credits_or_faults(
        tmp_path, remote, monkeypatch):
    """#16154 R4: for both primary encode paths and cold/warm/unavailable
    fallback snapshot states, an omitted read reaches no model route, records
    no served/ledger credit or status/truncation marker and raises no error."""
    import importlib

    from tortoise import embed_seam as es
    from tortoise import query_refusal as qr

    monkeypatch.setenv("TORTOISE_EMBEDDING_MODEL_REQUIRED", "1")
    sdk, model, backing, fs, proj = _setup_r4_sdk(
        tmp_path, monkeypatch, remote=remote)
    sdk_mod = importlib.import_module("tortoise.sdk")
    import tortoise.read_ledger as rl
    monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
    ledger_calls: list = []
    monkeypatch.setattr(rl, "record_query",
                        lambda *a, **k: ledger_calls.append(("query", a, k)))
    monkeypatch.setattr(rl, "record_rows",
                        lambda *a, **k: ledger_calls.append(("rows", a, k)))
    error_calls: list = []
    monkeypatch.setattr(monitoring, "record_error",
                        lambda *a, **k: error_calls.append((a, k)))
    served: list = []
    real_served = sdk_mod._usage_record_served
    monkeypatch.setattr(
        sdk_mod, "_usage_record_served",
        lambda *a, **k: served.append((a, k)))
    key = fs.snapshot_key(proj, sdk._namespace)
    try:
        for mode in ("cold", "warm", "unavailable"):
            fs._store.clear()
            backing.calls.clear()
            model.calls.clear()
            served.clear()
            ledger_calls.clear()
            error_calls.clear()
            if mode == "warm":
                assert fs.get_or_build(proj, key) is not None
                model.calls.clear()
            real_get = fs.get_or_build
            if mode == "unavailable":
                monkeypatch.setattr(fs, "get_or_build",
                                    lambda *a, **k: None)
            signal = qr.new_refusal_signal()
            signal.publish()
            status_out: dict = {}
            trunc_out: dict = {}
            try:
                with (qr.bind_read_refusal(signal),
                      pytest.raises(qr.QueryOmitted)):
                    sdk._tortoise_fts_query(
                        "zzzzqx missing token", limit=10,
                        read_status_out=status_out,
                        _truncation_out=trunc_out)
                assert backing.calls == [], (remote, mode, backing.calls)
                assert model.calls == [], (remote, mode, model.calls)
                assert served == [], (remote, mode, served)
                assert ledger_calls == [], (remote, mode, ledger_calls)
                assert error_calls == [], (remote, mode, error_calls)
                assert status_out == {}, (remote, mode, status_out)
                assert trunc_out.get("truncated") is False, (
                    remote, mode, trunc_out)
                assert "total_available" not in trunc_out, trunc_out
                assert embed_seam_last_decline_unchanged() is True
            finally:
                monkeypatch.setattr(fs, "get_or_build", real_get)
    finally:
        monkeypatch.setattr(sdk_mod, "_usage_record_served", real_served)
        sdk.close()
        es.install_backing(None)
        es.reset_seam()


def embed_seam_last_decline_unchanged() -> bool:
    """#16154: omission never records a fake encoder decline."""
    from tortoise import embed_seam as es
    status = es.seam_status()
    return status.get("last_decline") is None and status["latency"]["declines"] == 0


@pytest.mark.parametrize("remote", [False, True], ids=["inprocess", "remote"])
def test_live_decline_fallback_and_required_backing_keep_old_behaviour(
        tmp_path, remote, monkeypatch):
    """#16154 R4: a normal live None decline still uses the cold/warm/
    unavailable fallback model routes and records served credit; a required-
    backing decline still raises on a live caller while omission does not."""
    import importlib

    from tortoise import embed_seam as es
    from tortoise import query_refusal as qr
    from tortoise.exceptions import EmbedderUnavailableError

    monkeypatch.delenv("TORTOISE_EMBEDDING_MODEL_REQUIRED", raising=False)
    sdk, model, backing, fs, proj = _setup_r4_sdk(
        tmp_path, monkeypatch, remote=remote)
    sdk_mod = importlib.import_module("tortoise.sdk")
    import tortoise.read_ledger as rl
    monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
    ledger_calls: list = []
    monkeypatch.setattr(rl, "record_query",
                        lambda *a, **k: ledger_calls.append(("query", a, k)))
    monkeypatch.setattr(rl, "record_rows",
                        lambda *a, **k: ledger_calls.append(("rows", a, k)))
    served: list = []
    real_served = sdk_mod._usage_record_served
    monkeypatch.setattr(
        sdk_mod, "_usage_record_served",
        lambda *a, **k: served.append((a, k)))
    key = fs.snapshot_key(proj, sdk._namespace)
    try:
        for mode in ("cold", "warm", "unavailable"):
            fs._store.clear()
            backing.calls.clear()
            model.calls.clear()
            served.clear()
            ledger_calls.clear()
            if mode == "warm":
                assert fs.get_or_build(proj, key) is not None
                model.calls.clear()
            real_get = fs.get_or_build
            if mode == "unavailable":
                monkeypatch.setattr(fs, "get_or_build",
                                    lambda *a, **k: None)
            status_out: dict = {}
            trunc_out: dict = {}
            try:
                rows = sdk._tortoise_fts_query(
                    "zzzzqx missing token", limit=10,
                    read_status_out=status_out,
                    _truncation_out=trunc_out)
                assert model.calls, (remote, mode, "fallback never called model")
                assert served, (remote, mode, "live fallback recorded no credit")
                assert ledger_calls, (
                    remote, mode, "live fallback recorded no ledger event")
                assert rows, (remote, mode, "live fallback lost its rows")
                assert "status" in status_out, (remote, mode, status_out)
                assert "truncated" in trunc_out, (remote, mode, trunc_out)
            finally:
                monkeypatch.setattr(fs, "get_or_build", real_get)

        # Required-backing refusal: the live decline raises, omission does not.
        monkeypatch.setenv("TORTOISE_EMBEDDING_MODEL_REQUIRED", "1")
        served.clear()
        model.calls.clear()
        if remote:
            with pytest.raises(EmbedderUnavailableError):
                sdk._tortoise_fts_query("zzzzqx missing token", limit=10)
            assert model.calls == []
            assert served == []
        signal = qr.new_refusal_signal()
        signal.publish()
        with (qr.bind_read_refusal(signal),
              pytest.raises(qr.QueryOmitted)):
            sdk._tortoise_fts_query("zzzzqx missing token", limit=10)
        assert model.calls == []
        assert served == []
    finally:
        monkeypatch.setattr(sdk_mod, "_usage_record_served", real_served)
        sdk.close()
        es.install_backing(None)
        es.reset_seam()


@pytest.mark.asyncio
async def test_extended_cold_setup_wait_that_answers_does_not_publish_refusal(
        monkeypatch):
    """#16154 R1: the transport helper's one cold-setup re-arm can extend a
    wait and still serve the answer; no final refusal is published."""
    from test_transport_wait_bound import _drive, _scope

    from tortoise import query_refusal as qr

    captured = {}

    async def _slow_app(scope, receive, send):
        captured["signal"] = qr.current_read_signal()
        await asyncio.sleep(0.15)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.1)
    monkeypatch.setattr(ha._mcp_auth, "_cold_setup_ran_during",
                        lambda *a, **k: True)

    async def _drain():
        return None

    monkeypatch.setattr(ha._mcp_auth, "_drain_cold_setup", _drain)
    rec = await _drive(ha.WaitBoundMiddleware(_slow_app),
                       _scope("/v1/search"))
    assert rec.status == 200, rec
    assert captured["signal"] is not None
    assert captured["signal"].refused() is False, (
        "an extended wait that answered published a final refusal")


@pytest.mark.asyncio
async def test_task_done_timeout_recovery_does_not_publish_refusal(monkeypatch):
    """#16154 R1: when the timeout race lands with task.done() true, the
    middleware returns the handler's own result and publishes no refusal."""
    from test_transport_wait_bound import _drive, _scope

    from tortoise import query_refusal as qr

    captured = {}

    async def _quick_app(scope, receive, send):
        captured["signal"] = qr.current_read_signal()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})
        return "done-before-timeout"

    async def _timeout_after_task_done(task, timeout, **kwargs):
        # Deterministically reach middleware's `except TimeoutError: if
        # task.done(): return task.result()` branch: the child task has
        # completed before the timeout is surfaced.
        await task
        raise TimeoutError()

    monkeypatch.setattr(ha._mcp_auth, "await_under_wait_bound",
                        _timeout_after_task_done)
    rec = await _drive(ha.WaitBoundMiddleware(_quick_app),
                       _scope("/v1/search"))
    assert rec.status == 200, rec
    assert captured["signal"] is not None
    assert captured["signal"].refused() is False, (
        "task-done timeout recovery published a final refusal")


def test_real_rest_extended_cold_setup_read_answers_without_refusal(
        hosted_rest_client, force_embedder_on, monkeypatch):
    """#16154 R1: a real GET /v1/search whose first wait expires during its
    own cold-setup exemption is re-armed once and answers normally, with no
    refusal published and no refusal count increment."""
    import tortoise.embed_seam as es

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 1.0)
    monkeypatch.setattr(ha._mcp_auth, "_cold_setup_ran_during",
                        lambda *a, **k: True)

    async def _drain():
        return None

    monkeypatch.setattr(ha._mcp_auth, "_drain_cold_setup", _drain)
    real_fts = ha.TortoiseSDK._tortoise_fts_query
    seen = {"n": 0}

    def _slow_first(self, *args, **kwargs):
        seen["n"] += 1
        if seen["n"] == 1:
            time.sleep(1.3)
        return real_fts(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "_tortoise_fts_query", _slow_first)
    encodes = {"n": 0}
    real_encode = es.encode_query

    def _encode_spy(text):
        encodes["n"] += 1
        return real_encode(text)

    monkeypatch.setattr(es, "encode_query", _encode_spy)
    baseline = monitoring.wait_bound_breach_counts()["total"]
    r = hosted_rest_client.get(
        "/v1/search", params={"q": "extended cold setup read", "limit": 3})
    assert r.status_code == 200, r.text
    assert "results" in r.json(), r.text
    assert "encode_timing" not in r.text
    assert "pre_handler_parts" not in r.text
    assert encodes["n"] >= 1, "the live query never reached the encoder"
    assert monitoring.wait_bound_breach_counts()["total"] == baseline, (
        "an extended read that answered was counted as a refusal")


@pytest.mark.asyncio
async def test_non_eligible_hosted_rest_route_stays_unmarked_and_encodes(
        monkeypatch):
    """#16154 R2/R4: a hosted REST route other than the two exact GET read
    routes has no refusal signal; its outer 504 does not omit a queued query,
    and the live query still encodes after release."""
    from test_transport_wait_bound import _drive, _scope

    from tortoise import query_refusal as qr

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.25)
    backing = _RestGateBacking()
    es.install_backing(backing)
    blocker = threading.Thread(
        target=lambda: es.encode_query("non-eligible-blocker"), daemon=True)
    captured: dict = {"signal": "unset"}
    target_out: dict = {}
    target_done = threading.Event()

    def _work():
        try:
            target_out["value"] = es.encode_query("non-eligible-rest-16154")
        except BaseException as exc:
            target_out["error"] = exc
        finally:
            target_done.set()

    async def _app(scope, receive, send):
        captured["signal"] = qr.current_read_signal()
        target = threading.Thread(target=_work, daemon=True)
        target.start()
        await asyncio.to_thread(target.join, 15.0)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})

    try:
        blocker.start()
        assert backing.first_entered.wait(10.0)
        drive = asyncio.ensure_future(
            _drive(ha.WaitBoundMiddleware(_app), _scope("/v1/points")))
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            collector = es._collector
            if collector is not None and len(collector._queue) >= 1:
                break
            await asyncio.sleep(0.005)
        rec = await asyncio.wait_for(drive, timeout=10.0)
        assert rec.status == 504, rec
        assert captured["signal"] is None, (
            "a non-eligible hosted REST route bound an eligible refusal signal")
        backing.release_first.set()
        blocker.join(timeout=10.0)
        assert await asyncio.to_thread(target_done.wait, 15.0), (
            "the non-eligible REST query never finished after release")
        assert "error" not in target_out, target_out
        assert target_out.get("value") == [0.5] * 384, target_out
        assert backing.later_call.is_set(), backing.calls
        assert any("non-eligible-rest-16154" in " ".join(batch)
                   for batch in backing.calls), backing.calls
    finally:
        backing.release_first.set()
        if blocker.is_alive():
            blocker.join(timeout=10.0)
        es.install_backing(None)
