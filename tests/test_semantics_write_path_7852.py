"""#7852 — the Layer-2 `semantics` write path, over the FOUR-VALUE direction storage.

The three-layer relation model (ONTOLOGY §8) records a direction DERIVED FROM
the relation's meaning. `create_operator` and `tortoise_create_operator` take a
`semantics` input and resolve the direction from it, recording the basis as
`direction_basis`.

#7852 W1 landed the chain while the runtime could only STORE the two legacy
tokens (`unidirectional` / `bidirectional`), so it mapped the model's `->` /
`<->` down and left `-` unresolved (falling through to the mutual default).
The four-value storage migration (this file's updated expectations) removes that
interim map: the meaning's MODEL direction is now recorded verbatim — `->`,
`<->`, and `-` for the neutral meanings — because `-` means the connection
exists and NO confidence transfers, and a fall-through to `bidirectional` would
propagate confidence along an edge the model declares belief-free.

What this pins:
  * a declared `semantics` resolves the direction and records the basis
    (`direction_basis == "semantics"`);
  * an EXPLICIT non-default `direction` outranks the semantics (`"explicit"`);
  * the historical default is UNCHANGED when no semantics is given
    (`"default"`, bidirectional for every op_type — the #7813 ruling);
  * an unknown semantics warns and never blocks; a retired one resolves to its
    canonical replacement; a neutral one (`related` / `transacts`) records the
    model's `-` (no transfer);
  * the MCP tool exposes the parameter; and the basis survives a journal
    rebuild (`derived = replay(journal)`).

Runnable embedded:
  TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_semantics_write_path_7852.py -q
"""
from __future__ import annotations

import os

import pytest

from tortoise.pack_registry import (
    SEMANTICS_DIRECTIONS,
    SEMANTICS_MECHANISMS,
    SEMANTICS_VALUES,
)
from tortoise.sdk import TortoiseSDK


def _mechanism_warnings(op: dict) -> list[dict]:
    """The #9963 mechanism-leg warnings on a write result.

    These tests exercise the DIRECTION chain, so the `op_type` they write is
    derived from the meaning's own mechanism (`SEMANTICS_MECHANISMS`, i.e.
    ONTOLOGY §8's mechanism column) instead of being fixed. A fixed `NAND`/`IMPL`
    over the whole vocabulary wrote mechanism-contradictory operators on every
    run, so the door emitted `mechanism_mismatch` violation events that nothing
    here asserted — permanent, unattributed noise. Deriving it also pins the
    silent half of #9963: a write whose op_type AGREES with its meaning warns
    nothing.
    """
    return [w for w in op.get("warnings") or [] if w.get("code") == "mechanism_mismatch"]


def _point(sdk, content: str) -> dict:
    """A FRESH claim point. ⛔ ``dedup=False`` is the HELPER's contract: several
    tests mint a SECOND "fresh pair" inside one test, because a pair carries at
    most one mechanism (#12067's closed set) and the second write must reach the
    direction/mechanism door rather than an already-wired pair. Since #15700
    ``create_point`` folds identical content by default, so `_point(sdk, "a")`
    twice returned ONE point and the pair collapsed onto itself. Every assertion
    is unchanged.
    """
    return sdk._create_point("statement", content, status="live", dedup=False)


def _stored(sdk, op_id: str) -> tuple[str, str]:
    row = sdk._get_proj().g.query(
        "MATCH (o:Point {id:$id}) RETURN o.direction, o.direction_basis",
        params={"id": op_id},
    ).result_set[0]
    return row[0], row[1]


@pytest.fixture()
def sdk(tmp_path):
    db = os.path.join(str(tmp_path), "semantics.db")
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(db, event_log_path=str(events / "events.jsonl"))
    yield s
    s.close()


# ── the chain fires: meaning → direction ─────────────────────────────────

@pytest.mark.parametrize("semantics,expected", [
    ("addresses", "->"),
    ("supports", "->"),
    ("refutes", "->"),
    ("hasPart", "<-"),
    ("mutuallyExclusive", "<->"),
    ("mutuallySupportive", "<->"),
])
def test_semantics_resolves_direction(sdk, semantics, expected):
    """A declared Layer-2 meaning records the direction it carries — the chain
    step that had no way to run before W1, now in the model's four-value
    vocabulary (not the interim legacy pair).

    `op_type` is the mechanism the meaning declares (#9963), so this write is
    mechanism-consistent: it still resolves the direction the semantics fixes,
    and it must stay SILENT on the mechanism leg."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op = sdk._create_operator(SEMANTICS_MECHANISMS.get(semantics, "NAND"),
                             a["id"], [b["id"]], semantics=semantics)
    direction, basis = _stored(sdk, op["id"])
    assert direction == expected, (semantics, direction)
    assert basis == "semantics", basis
    assert op.get("direction") == expected
    assert _mechanism_warnings(op) == [], op.get("warnings")


def test_explicit_direction_outranks_semantics(sdk):
    """An explicit NON-default direction wins: the caller actually declared it,
    so the meaning cannot silently reverse it (chain step 1)."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op = sdk._create_operator(
        "NAND", a["id"], [b["id"]],
        direction="unidirectional", semantics="mutuallyExclusive",
    )
    assert _stored(sdk, op["id"]) == ("unidirectional", "explicit")


def test_absent_direction_still_derives_from_semantics(sdk):
    """`direction=None` is the CYCLE-25 "absent" input — the value the ingest
    path passes when a connection omits `direction`. It is NOT a declaration:
    it must not be recorded as basis `explicit`, and it must NOT suppress the
    semantics step (the P1 both reviewers found)."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    # absent + meaning -> the meaning resolves the direction (model token)
    op = sdk._create_operator("IMPL", a["id"], [b["id"]], direction=None,
                             semantics="addresses")
    assert _stored(sdk, op["id"]) == ("->", "semantics")
    # absent + no meaning -> canonicalize per op_type, basis `default`
    # (fresh pair: one pair carries at most one mechanism, #12067)
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op2 = sdk._create_operator("NAND", a["id"], [b["id"]], direction=None)
    assert _stored(sdk, op2["id"]) == ("unidirectional", "default")
    # absent + PART/WHOLE op_type -> IMPL-class default (bidirectional)
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op3 = sdk._create_operator("composedOf", a["id"], [b["id"]], direction=None)
    assert _stored(sdk, op3["id"]) == ("bidirectional", "default")


def test_default_unchanged_without_semantics(sdk):
    """No semantics → the historical default, unchanged for every op_type
    (the #7813 ruling keeps the SDK default at bidirectional)."""
    a, b, c = _point(sdk, "a"), _point(sdk, "b"), _point(sdk, "c")
    impl = sdk._create_operator("IMPL", a["id"], [b["id"]])
    nand = sdk._create_operator("NAND", a["id"], [c["id"]])
    assert _stored(sdk, impl["id"]) == ("bidirectional", "default")
    assert _stored(sdk, nand["id"]) == ("bidirectional", "default")


# ── validation is warn-not-block (never refuses) ─────────────────────────

def test_unknown_semantics_warns_and_proceeds(sdk):
    """An out-of-vocabulary word names the valid alternatives and the write
    proceeds — the write path must never refuse on the common case."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op = sdk._create_operator("IMPL", a["id"], [b["id"]], semantics="sideways")
    assert _stored(sdk, op["id"]) == ("bidirectional", "default")
    warns = [w for w in op.get("warnings", []) if w.get("code") == "undeclared_relation"]
    assert warns, op.get("warnings")
    assert "sideways" in warns[0]["message"]
    assert "addresses" in warns[0]["message"]


def test_retired_semantics_resolves_to_canonical(sdk):
    """A word the shipped packs still declare (`opposes`) is recognised and
    resolved to its canonical replacement, then resolves the direction."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op = sdk._create_operator("NAND", a["id"], [b["id"]], semantics="opposes")
    assert _stored(sdk, op["id"]) == ("<->", "semantics")
    warns = [w for w in op.get("warnings", []) if w.get("code") == "undeclared_relation"]
    assert warns and "mutuallyExclusive" in warns[0]["message"]


def test_neutral_semantics_records_no_transfer(sdk):
    """`related` is `-`: the connection exists and no confidence transfers, so
    the meaning records the model's `-` — NOT the mutual default. Before the
    four-value storage migration the runtime could not store `-` and a
    fall-through to `bidirectional` would have propagated confidence along an
    edge the model declares belief-free (the owner ruling)."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op = sdk._create_operator("IMPL", a["id"], [b["id"]], semantics="related")
    assert _stored(sdk, op["id"]) == ("-", "semantics")
    assert not [w for w in op.get("warnings", [])
                if w.get("code") == "undeclared_relation"]


def test_neutral_semantics_is_op_type_independent(sdk):
    """A neutral meaning records `-` regardless of op_type — it must never be
    the op_type default (`unidirectional` for NAND) nor the signature default."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    op = sdk._create_operator("NAND", a["id"], [b["id"]], semantics="related")
    assert _stored(sdk, op["id"]) == ("-", "semantics")


def test_every_ruled_semantics_records_its_model_direction(sdk):
    """Exhaustive over the closed vocabulary: each ruled value records exactly
    the direction `SEMANTICS_DIRECTIONS` states, in the model's four-value
    form, with basis `semantics`. Derived FROM the registry, so a vocabulary
    addition that is not mapped — or is mapped wrongly — fails here rather than
    passing a two-valued smoke assertion."""
    a, b = _point(sdk, "a"), _point(sdk, "b")
    for semantics in sorted(SEMANTICS_VALUES):
        # The mechanism the meaning declares (#9963), so the write is
        # consistent on all three legs and the mechanism leg stays silent.
        # A FRESH pair per iteration: one pair carries at most one mechanism
        # (#12067's closed set), so a shared pair would be refused from the
        # second mechanism-bearing semantics onwards.
        a, b = _point(sdk, "a"), _point(sdk, "b")
        op = sdk._create_operator(SEMANTICS_MECHANISMS.get(semantics, "IMPL"),
                                 a["id"], [b["id"]], semantics=semantics)
        assert _stored(sdk, op["id"]) == (SEMANTICS_DIRECTIONS[semantics],
                                           "semantics"), semantics
        assert _mechanism_warnings(op) == [], (semantics, op.get("warnings"))


# ── the MCP surface exposes it ────────────────────────────────────────────

def test_mcp_tool_exposes_semantics(sdk, monkeypatch):
    """The surface agents actually call accepts `semantics` and resolves the
    direction through it."""
    import tortoise.mcp_server as mcp
    from tortoise.mcp_auth import _current_org_id, _transport_mode
    # The module-level `sdk` is `_get_sdk`'s documented test-swap override.
    monkeypatch.setattr(mcp, "sdk", sdk, raising=False)
    tok_mode = _transport_mode.set("stdio")
    tok_org = _current_org_id.set(None)
    try:
        a, b = _point(sdk, "a"), _point(sdk, "b")
        res = mcp.tortoise_create_operator(
            "NAND", a["id"], [b["id"]], semantics="refutes")
        assert "error" not in res, res
        assert _stored(sdk, res["id"]) == ("->", "semantics")
    finally:
        _transport_mode.reset(tok_mode)
        _current_org_id.reset(tok_org)


# ── rebuild parity: the basis is a journaled node property ───────────────

def test_direction_basis_survives_rebuild(tmp_path):
    """`derived = replay(journal)`: the basis written live must come back from
    the journal, not be silently dropped by the replay."""
    db = os.path.join(str(tmp_path), "rebuild.db")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db, event_log_path=str(events / "events.jsonl"))
    try:
        a, b = _point(sdk, "a"), _point(sdk, "b")
        op = sdk._create_operator("NAND", a["id"], [b["id"]], semantics="refutes")
        live = _stored(sdk, op["id"])
        assert live == ("->", "semantics")

        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        assert _stored(sdk, op["id"]) == live
    finally:
        sdk.close()


def test_declared_semantics_survives_rebuild(tmp_path):
    """#16665: the declared Layer-2 `semantics` persisted on an operator AND on
    a plain Point survives journal replay (not dropped by a replay clause that
    only runs for operators)."""
    db = os.path.join(str(tmp_path), "semantics_replay.db")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db, event_log_path=str(events / "events.jsonl"))
    try:
        a, b = _point(sdk, "a"), _point(sdk, "b")
        op = sdk._create_operator("NAND", a["id"], [b["id"]], semantics="refutes")
        pt = sdk._create_point(
            "statement", "semantics carrier", dedup=False, semantics="hasPart")

        def _sem(node_id: str) -> str | None:
            return sdk._get_proj().g.query(
                "MATCH (n {id:$id}) RETURN n.semantics", params={"id": node_id}
            ).result_set[0][0]

        assert _sem(op["id"]) == "refutes"
        assert _sem(pt["id"]) == "hasPart"
        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        assert _sem(op["id"]) == "refutes"
        assert _sem(pt["id"]) == "hasPart"
    finally:
        sdk.close()
