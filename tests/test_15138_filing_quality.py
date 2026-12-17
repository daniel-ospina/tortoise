#!/usr/bin/env python3
"""Filing quality — the signal that distinguishes "thin" from "points only" (#15138).

The acceptance this file proves:

* a synthetic **points-only** session is FLAGGED (the shape the owner named:
  *"data in previous graphs that was only points because the extractor was
  broken"*);
* the ``team_{org}`` shape — claims + entity nodes and **zero operators** — gets
  its OWN name (``no_operator_layer``), because folding it into ``points_only``
  would hide the half-structured case;
* a genuinely thin session is NOT flagged (a 2-claim capture is a small session,
  not a defect);
* an unmeasurable shape is reported as a COVERAGE GAP and never as a clean zero.

Runs against a live FalkorDB (the docker lane). Skips when unavailable, with
programming errors re-raised — the #14114/#14125 rule that a renamed seam must
never masquerade as "storage unavailable".
"""
from __future__ import annotations

import contextlib
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests import _live_utils
from tortoise import filing_quality as fq

# Probe the DOCKER lane explicitly (embedded lacks docker graph semantics).
_PROBE_URI = _live_utils.docker_uri("tortoise_test_filing_quality_probe")
_OLD_URI = os.environ.get("TORTOISE_DB_URI")
LIVE = False
try:
    os.environ["TORTOISE_DB_URI"] = _PROBE_URI
    from tortoise.sdk import TortoiseSDK as _ProbeSDK

    _p = _ProbeSDK()
    try:
        _p._get_proj().g._query("RETURN 1")
        LIVE = True
    finally:
        with contextlib.suppress(Exception):
            _p.close()
except (AttributeError, NameError, TypeError, ImportError):
    raise
except Exception:
    pass
finally:
    if _OLD_URI is not None:
        os.environ["TORTOISE_DB_URI"] = _OLD_URI
    else:
        os.environ.pop("TORTOISE_DB_URI", None)

pytestmark = pytest.mark.skipif(
    not LIVE, reason=_live_utils.LIVE_URI_SKIP_REASON)


@pytest.fixture()
def proj():
    """A per-test graph, dropped at teardown (#8746: never leave the object)."""
    from tortoise.sdk import TortoiseSDK

    graph = f"tortoise_test_filing_{uuid.uuid4().hex[:10]}"
    old = os.environ.get("TORTOISE_DB_URI")
    os.environ["TORTOISE_DB_URI"] = _live_utils.docker_uri(graph)
    sdk = TortoiseSDK()
    projection = sdk._get_proj()
    try:
        yield projection
    finally:
        _live_utils.drop_test_graph(projection, name=graph)
        with contextlib.suppress(Exception):
            sdk.close()
        if old is not None:
            os.environ["TORTOISE_DB_URI"] = old
        else:
            os.environ.pop("TORTOISE_DB_URI", None)


def _node(proj, label: str, node_id: str, **props) -> str:
    sets = ", ".join(f"n.{k}=${k}" for k in props)
    proj.g._query(
        f"MERGE (n:{label} {{id:$id}}) " + (f"SET {sets} " if sets else ""),
        params={"id": node_id, **props},
    )
    return node_id


def _edge(proj, src: str, rel: str, dst: str) -> None:
    proj.g._query(
        f"MATCH (a {{id:$s}}), (b {{id:$d}}) MERGE (a)-[:{rel}]->(b)",
        params={"s": src, "d": dst},
    )


def _claims(proj, n: int, *, session: str) -> list[str]:
    return [_node(proj, "Point", f"p-{session}-{i}", content="c",
                  source_session=session) for i in range(n)]


# ── the detection the owner asked for ──────────────────────────────────

def test_points_only_session_is_flagged(proj):
    """6 claims, nothing else — the broken-extractor shape, FLAGGED."""
    ids = _claims(proj, 6, session="s-points")
    shape = fq.measure(proj, ids, session_id="s-points")
    assert shape.points == 6
    assert (shape.operators, shape.objects, shape.subjects) == (0, 0, 0)
    verdict, reason = fq.classify(shape)
    assert verdict == "points_only", reason
    assert "ZERO operators" in reason


def test_thin_session_is_not_flagged(proj):
    """Two claims and no structure is a SMALL session, not a defect."""
    ids = _claims(proj, 2, session="s-thin")
    verdict, reason = fq.classify(fq.measure(proj, ids))
    assert verdict == "thin", reason


def test_no_operator_layer_gets_its_own_verdict(proj):
    """The ``team_{org}`` shape: 14k claims, entities, ZERO operators."""
    ids = _claims(proj, 8, session="s-noop")
    for i in range(3):
        oid = _node(proj, "Object", f"o-{i}", name=f"o{i}")
        _edge(proj, ids[i], "aboutObject", oid)
    shape = fq.measure(proj, ids)
    assert shape.points == 8 and shape.objects == 3 and shape.operators == 0
    verdict, reason = fq.classify(shape)
    assert verdict == "no_operator_layer", reason
    # ⛔ It must NOT be reported as points-only: entities ARE structure.
    assert verdict != "points_only"


def test_structured_session_is_clean(proj):
    ids = _claims(proj, 8, session="s-ok")
    op = _node(proj, "Point", "op-1", is_operator=True, source_session="s-ok")
    _edge(proj, op, "IMPL", ids[0])
    sid = _node(proj, "Subject", "subj-1", name="acme")
    _edge(proj, ids[0], "ownedBy", sid)
    shape = fq.measure(proj, [*ids, op])
    assert (shape.points, shape.operators, shape.subjects) == (8, 1, 1)
    assert fq.classify(shape)[0] == "structured"


def test_legacy_operator_predicate_counts(proj):
    """A legacy ``op_type``-only operator is an operator, not a claim (#943)."""
    claim = _node(proj, "Point", "p-legacy-1", source_session="s-legacy")
    op = _node(proj, "Point", "op-legacy", op_type="IMPL",
               source_session="s-legacy")
    _edge(proj, op, "IMPL", claim)
    shape = fq.measure(proj, [claim, op])
    assert shape.operators == 1
    assert shape.points == 1


# ── scoping: the counts belong to THIS ingest ──────────────────────────

def test_measure_scopes_to_the_ids_it_was_given(proj):
    a = _claims(proj, 4, session="s-a")
    b = _claims(proj, 9, session="s-b")
    assert fq.measure(proj, a).points == 4
    assert fq.measure(proj, b).points == 9
    assert fq.measure(proj, a + b).points == 13


def test_measure_for_session_finds_the_stamped_nodes(proj):
    ids = _claims(proj, 7, session="s-stamped")
    _claims(proj, 3, session="s-other")
    shape = fq.measure_for_session(proj, "s-stamped")
    assert shape.points == 7
    assert shape.session_id == "s-stamped"
    assert len(ids) == 7


def test_duplicate_ids_are_not_double_counted(proj):
    ids = _claims(proj, 3, session="s-dup")
    assert fq.measure(proj, ids + ids).points == 3


# ── unmeasurable is a coverage gap, never a clean zero ─────────────────

def test_no_ids_is_unmeasurable_not_empty(proj):
    shape = fq.measure(proj, [])
    assert shape.measured is False
    assert "none of the 0 reported id(s) are usable" in (shape.reason or "")
    assert fq.classify(shape)[0] == "unmeasurable"


def test_unusable_ids_say_so_rather_than_blaming_the_ingest(proj):
    """MEASURED P2 (cycle 5): a truthy non-string id passes the capture seam and
    is dropped here, and the old reason ("no produced ids were reported by the
    ingest") sent a triager to the EXTRACTOR for a type problem in this module —
    and it was a fifth `unmeasurable` cause the docstring's list omitted."""
    shape = fq.measure(proj, [123, None, ""])
    assert shape.measured is False
    assert "none of the 3 reported id(s) are usable" in (shape.reason or "")
    assert "the ingest" not in (shape.reason or "")


def test_unknown_ids_are_unmeasurable_not_zero(proj):
    shape = fq.measure(proj, ["does-not-exist-1", "does-not-exist-2"])
    assert shape.measured is False
    assert fq.classify(shape)[0] == "unmeasurable"


def test_unstamped_session_is_unmeasurable_not_clean(proj):
    _claims(proj, 3, session="s-present")
    shape = fq.measure_for_session(proj, "s-never-captured")
    assert shape.measured is False
    assert fq.classify(shape)[0] == "unmeasurable"


# ── the receipt block ──────────────────────────────────────────────────

def test_receipt_block_is_always_present_and_names_the_verdict(proj):
    ids = _claims(proj, 6, session="s-receipt")
    block = fq.receipt_block(fq.measure(proj, ids))
    for key in ("verdict", "points", "operators", "objects", "subjects",
                "sources", "edges", "reason"):
        assert key in block
    assert block["verdict"] == "points_only"
    assert block["points"] == 6
    # `measured` is ALWAYS present (review P2-5): the field a monitor branches
    # on must not be absent precisely on the good path.
    assert block["measured"] is True


def test_receipt_block_of_an_unmeasurable_shape_says_so():
    block = fq.receipt_block(fq.FilingShape(measured=False, reason="boom"))
    assert block["verdict"] == "unmeasurable"
    assert block["measured"] is False
    assert block["reason"] == "boom"


def test_every_verdict_is_in_the_closed_set():
    shapes = [
        fq.FilingShape(points=0),
        fq.FilingShape(points=2),
        fq.FilingShape(points=9),
        fq.FilingShape(points=9, objects=2),
        fq.FilingShape(points=9, operators=1),
        fq.FilingShape(measured=False, reason="x"),
    ]
    for shape in shapes:
        assert fq.classify(shape)[0] in fq.VERDICTS


def test_per_point_ratios_discriminate():
    """The ``team_{org}`` ratio (~0.12 structure/claim, 0 operators) is not the
    canonical one (~0.68, 0.15 operators) — that is why the ratios are reported."""
    team = fq.FilingShape(points=14_423, operators=0, objects=874, subjects=872)
    canon = fq.FilingShape(points=14_916, operators=2_241, objects=7_886,
                           subjects=1, sources=2_286, edges=68_541)
    assert team.per_point()["operators"] == 0
    assert canon.per_point()["operators"] > 0
    assert fq.classify(team)[0] == "no_operator_layer"
    assert fq.classify(canon)[0] == "structured"


# ── the report renders without lying ───────────────────────────────────

def test_report_states_the_unmeasurable_count_separately():
    rows = [
        fq.FilingShape(points=9),
        fq.FilingShape(measured=False, reason="no stamp", session_id="s-old"),
    ]
    out = fq.format_report(rows)
    assert "sessions measured: 1 of 2" in out
    assert "points_only=1" in out
    assert "UNMEASURABLE: 1" in out
    # The gap is never rendered as a clean zero.
    assert "coverage gap, not zero" in out


# ── `not_applicable`: the reader the new verdict was added for (P2-7) ──

def test_not_applicable_is_a_distinct_verdict():
    """A lane that ran no extraction is neither a finding nor a coverage gap —
    and `classify()` must honour the override ahead of the counts, because a
    dedup-folded capture legitimately carries zeroes."""
    shape = fq.FilingShape(measured=False, verdict_override="not_applicable",
                           reason="replayed — no extraction ran")
    assert fq.classify(shape)[0] == "not_applicable"
    assert "not_applicable" in fq.VERDICTS
    # ...and WITHOUT the override the same zeroed shape reads as `empty`, not
    # as `unmeasurable` and not as a finding.
    assert fq.classify(fq.FilingShape()) [0] == "empty"


def test_an_override_outside_the_closed_set_is_refused():
    """`VERDICTS` is the vocabulary; an override must not smuggle a new word."""
    with pytest.raises(ValueError):
        fq.classify(fq.FilingShape(verdict_override="probably_fine"))


def test_the_report_counts_not_applicable_once_and_separately():
    """The report must not count a not-applicable row as measured, as
    unmeasurable, or twice — that double count is what the verdict was for."""
    rows = [
        fq.FilingShape(session_id="a", points=6, operators=1, objects=2,
                       subjects=1, measured=True),
        fq.FilingShape(session_id="b", measured=False,
                       verdict_override="not_applicable",
                       reason="replayed — no extraction ran"),
        fq.FilingShape(session_id="c", measured=False,
                       reason="store unavailable"),
        # Mutation-verified gap (review P2-4): the override clause in the
        # `measured` filter was unreachable from the producer (which always
        # pairs the override with measured=False), so deleting it reddened
        # nothing. This row reaches it: a counted shape whose lane declared it
        # not-applicable must not enter the totals.
        fq.FilingShape(session_id="d", points=99, operators=99,
                       verdict_override="not_applicable", measured=True,
                       reason="declared not applicable after counting"),
    ]
    out = fq.format_report(rows)
    assert "sessions measured: 1 of 4" in out
    assert "points=6" in out   # row "d"'s 99 is NOT in the totals
    assert "NOT APPLICABLE: 2" in out
    assert "UNMEASURABLE: 1" in out
    # the not-applicable row is rendered in its own section, not the gap one
    na = out.split("NOT APPLICABLE:")[1].split("UNMEASURABLE:")[0]
    assert "no extraction ran" in na and "store unavailable" not in na


def test_the_usable_id_refusal_counts_the_ids_it_was_given(proj):
    """A generator is consumed once: reporting "none of the 0 reported id(s)"
    about three would send the reader looking for an empty ingest."""
    shape = fq.measure(proj, (i for i in [123, None, ""]))
    assert "none of the 3 reported id(s)" in (shape.reason or ""), shape.reason


def test_the_docstring_names_every_unmeasurable_cause():
    """The docstring is the only written list of when the receipt declines to
    measure. Cycle 5 added a cause and cycle 6 found the "those five are ALL of
    them" sentence accounted for four — so the list is now checked BOTH ways
    against the code, not restated from memory."""
    import inspect

    from tortoise import sdk as sdk_mod

    doc = sdk_mod._capture_filing_block.__doc__ or ""
    src = inspect.getsource(fq.measure) + inspect.getsource(
        sdk_mod._capture_filing_block)
    causes = {
        "no id": "carry no",                       # broken provenance stamp
        "usable": "are usable",                    # no usable ids
        "in the graph": "in the graph",            # ids not found
        "count failed": "count failed",            # a count raised
        "measurement failed": "measurement failed",  # the measure raised
    }
    for name, token in causes.items():
        assert token in src, f"{name!r} is not in the code any more"
        assert token in doc, f"{name!r} is not named in the docstring"
    # ...and `measure()` really has exactly three `measured=False` RETURNS (the
    # docstring mentions the phrase too, so count the returns, not the text)
    returns = [ln for ln in inspect.getsource(fq.measure).splitlines()
               if ln.strip().startswith(("return ", "session_id=session_id,"))
               and "measured=False" in ln]
    assert len(returns) == 3, returns
