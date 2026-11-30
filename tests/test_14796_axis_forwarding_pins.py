"""Issue #14796 — two halves of the position axis that could be reverted silently.

Both pins exist for the same reason: a recorded review finding's FIX had no
assertion behind it, so the finding's own remedy was one revert away from
returning with every suite green. Measured on this head before these pins:

  * deleting the two ``SearchResult`` kwargs in ``tortoise/sdk.py``
    (``is_closed=``/``pipeline_slot=``) left ``test_recall_state``,
    ``test_13034``, ``test_2294``, ``test_m3_fts_leg_recall`` and
    ``test_time_aware_2520`` at **288 passed / 120 skipped / 0 failed** —
    the whole gate inert, no test noticing;
  * reverting ``tortoise/audit.py``'s ``bool(carrier_closed)`` /
    ``bool(next_closed)`` back to ``is True`` left ``test_11826`` (123),
    ``test_5361``+``test_7927`` (76) and
    ``test_12047``+``test_id_predicate_barrier_6976`` (275) green.

``tests/test_13034_currency_rule_reads_position.py`` builds its own
``SearchResult``, so it pins the WIRE (``to_dict``) and the CONSUMERS, never the
producer that carries the state map onto the hit. And its keyword census asks
only whether a call hands ``is_terminal_status`` the axis — audit.py DOES, which
is why the ``is True`` regression passed it. These two tests close those holes
at their own seams: the first reads the producer's call site, the second
EXECUTES the shipped coercion with the row shape the props passthrough really
writes (``isClosed=1``, an INTEGER — ``SET n += $props`` stores it verbatim).

Hermetic: no DB, no graph, no network, no model.
"""
from __future__ import annotations

import ast
import pathlib
import types

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


# ── 1. the primary decoration actually forwards the pair ──────────────────────
def _fts_query_tree() -> ast.AST:
    """``_tortoise_fts_query``'s body, parsed from the shipped sdk.py."""
    source = (REPO_ROOT / "tortoise" / "sdk.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_tortoise_fts_query":
            return node
    raise AssertionError(
        "tortoise/sdk.py no longer defines _tortoise_fts_query — this pin's "
        "subject moved, and it must be re-pointed rather than deleted")


def _segment(source: str, node: ast.AST) -> str:
    return ast.get_source_segment(source, node) or ""


def test_the_primary_hit_carries_the_position_axis_from_the_state_map():
    """FAIL VALUE: both keys absent from every primary-path hit.

    The D8 gate in ``tortoise/ask_lane.py`` and ``time_aware.is_stale_entry``
    read ``isClosed``/``pipelineSlot`` off the hit dict. ``SearchResult.to_dict``
    emits them only when the producing query projected them, so this call site
    is the whole producer half of the chain: with the kwargs gone the axis is
    inert on EVERY production read while the suite stays green (measured above).
    """
    source = (REPO_ROOT / "tortoise" / "sdk.py").read_text(encoding="utf-8")
    body = _fts_query_tree()
    calls = [n for n in ast.walk(body)
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "SearchResult"]
    assert calls, ("no SearchResult(...) call inside _tortoise_fts_query — the "
                   "producer this pin guards has moved")

    found = {}
    for call in calls:
        for kw in call.keywords:
            if kw.arg in ("is_closed", "pipeline_slot"):
                found.setdefault(kw.arg, []).append(kw)

    for kwarg, key in (("is_closed", "isClosed"), ("pipeline_slot", "pipelineSlot")):
        assert kwarg in found, (
            f"`{kwarg}=` is gone from _tortoise_fts_query's SearchResult(...) — "
            f"the {key} marker then never reaches a hit and the position axis is "
            "inert on every primary-path read")
        for kw in found[kwarg]:
            segment = _segment(source, kw.value)
            assert "point_state" in segment, (
                f"`{kwarg}=` no longer reads the epistemic state map "
                f"(got {segment!r}) — the SAME map `status`/`outdated` come from "
                "is the contract the recorded surface rows describe")
            assert f'"{key}"' in segment, (
                f"`{kwarg}=` reads a key other than {key!r} (got {segment!r}) — a "
                "wrong STATE-MAP KEY leaves the gate inert with the suite green, "
                "the exact class this pin exists for")


# ── 2. audit's isClosed coercion, executed ───────────────────────────────────
def _audit_4b_state():
    """``audit_graph``'s nested ``_4b_state(row)``, as a callable.

    The function is nested (it is a closure over ``audit_graph``'s locals with
    no free variables), so it is rebuilt from its own code object instead of
    copied: the test then executes the SHIPPED coercion rather than a paraphrase
    of it. A refactor that lifts it out of ``audit_graph`` reds this lookup
    (fail-closed) and the pin is re-pointed, never deleted.
    """
    from tortoise import audit

    code = next((c for c in audit.audit_graph.__code__.co_consts
                 if isinstance(c, types.CodeType) and c.co_name == "_4b_state"),
                None)
    assert code is not None, (
        "audit._4b_state is no longer nested in audit_graph — re-point this pin")
    return types.FunctionType(code, audit.__dict__)


def _row(*, carrier_status="live", carrier_closed=1, carrier_slot=None,
         carrier_outdated=False, next_status="live", next_closed=None,
         next_slot=None, next_outdated=False):
    """One ``rows4b`` row, in the tuple order ``_4b_state`` unpacks.

    The row is a supersession with a claimed successor: an active IMPL edge from
    an operator Point onto a live successor. Only the position columns vary.
    """
    row = [None] * 30
    row[0], row[1], row[2] = "sup-id", "sup-name", "sup-sb"   # sup_id/name/sb
    row[3], row[4] = "IMPL", 0                                # edge_type, idx
    row[5], row[6] = True, "IMPL"                             # is_op_flag, op_type
    row[7], row[8] = "source", "source"                       # direction, edge_direction
    row[9], row[10], row[11] = ["Point"], "active-id", "active-nid"
    row[12], row[13] = True, None                             # sup_flag, sup_op_type
    row[14], row[15] = 1, "carrier-id"                        # carrier_count, _carrier_id
    row[16], row[17] = carrier_status, None                   # carrier_status, carrier_sb
    row[18], row[19], row[20] = True, "IMPL", carrier_outdated
    row[21], row[22], row[23] = 1, next_status, next_outdated
    row[24], row[25] = True, "IMPL"                           # next_is_operator, next_op_type
    row[26], row[27] = carrier_closed, carrier_slot           # carrier_closed, carrier_slot
    row[28], row[29] = next_closed, next_slot                 # next_closed, next_slot
    return row


def test_a_stored_integer_marker_is_an_ending_in_the_audit_row():
    """FAIL VALUE: ``carrier_terminal=False`` for a successor stored ``isClosed=1``.

    ``update_entity``/``create_point`` pass props through with ``SET n += $props``,
    so the property really holds the INTEGER ``1``. Every other reader normalises
    with ``bool()`` — ``live.is_position_ended``, and the Cypher twin
    ``coalesce(n.isClosed, false) <> false``, where ``1 <> false`` is TRUE — so
    an ``is True`` test here called a node ENDED-by-position a LIVE head and the
    emitted repair then targeted a node EP deliberately excludes.
    """
    state = _audit_4b_state()

    closed = state(_row(carrier_closed=1))
    assert closed["carrier_closed"] is True, closed["carrier_closed"]
    assert closed["carrier_terminal"] is True
    # The second hop is the same coercion, and it is a separate expression.
    successor_closed = state(_row(next_closed=1))
    assert successor_closed["next_closed"] is True
    assert successor_closed["next_terminal"] is True

    # Controls — the pin must not be satisfiable by always answering "ended".
    for falsy in (False, 0, None):
        live = state(_row(carrier_closed=falsy))
        assert live["carrier_closed"] is False, (falsy, live["carrier_closed"])
        assert live["carrier_terminal"] is False, falsy
    # ...and the OTHER two axes must still end a row on their own, so a fix that
    # neutralised the predicate instead of the coercion would also be caught.
    assert state(_row(carrier_closed=None, carrier_slot="terminal"))["carrier_terminal"] is True
    assert state(_row(carrier_closed=None, carrier_status="superseded"))["carrier_terminal"] is True


def test_the_coercion_is_the_published_one_not_a_paraphrase():
    """The row's own facts stay as measured: ``carrier_closed`` is a BOOL.

    ``is_terminal_status`` compares strictly on its second argument
    (``outdated``), and the row hands ``is_closed`` the coerced local; the
    published fact must be a real bool so a reader of the row cannot get the
    INTEGER's truthiness by accident.
    """
    state = _audit_4b_state()
    row = state(_row(carrier_closed=1, next_closed=0))
    assert isinstance(row["carrier_closed"], bool)
    assert isinstance(row["next_closed"], bool)
    # `outdated` keeps its STRICT test (a server-managed boolean, `live.py`): the
    # integer 1 must NOT read as outdated, which is what makes these two columns
    # different questions rather than one duplicated one. If this ever starts
    # answering True, the `bool()` above was replaced by a truthiness test and
    # the two axes have been conflated.
    assert state(_row(carrier_outdated=1))["carrier_outdated"] is False
    assert state(_row(next_outdated=1))["next_outdated"] is False
