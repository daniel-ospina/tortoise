"""#15429: a search result row is the WIRE shape, never `properties(n)`.

Every Point-row read on the search door shipped the node's STORED VECTOR: each row
carried its 384-float ``embedding`` array plus the vector's bookkeeping
(``embedding_verbatim``, ``embeddingText``, ``embedding_width``, …). Measured
2026-12-06 on the hosted graph — ~5 vectors in a page the caller never asked for.

Two costs, both paid on EVERY search: a large useless token bill, and a disclosure
of a derived representation of the stored text to a caller who asked for text. It
is also what made #15429's wrong-answer page unreadable rather than merely wrong.

Pinned here: the vector family does not reach a served row on ANY of the
boundaries the search door serves Point rows through —

  * ``list_knowledge(kind="claim")`` and ``search_knowledge(mode="full_text")`` —
    ONE seam, because `full_text` is a delegation, which is why the two approved
    names for that read cannot disagree;
  * ``search_knowledge(mode="tag")``;
  * the deprecated ``tortoise_query_points_by_tag`` alias, which is the other door
    those same accessor rows leave by.

⛔ A DOUBLE graph is enough here, and it is the honest grain: the defect is not
what Cypher returns, it is what LEAVES the door, and the served row is exactly what
these cases assert. The row the double returns DOES carry the vector, so a
projection that stopped being applied reds them — they cannot pass vacuously. That
the vector stays ON THE NODE is the write path's business: `_drop_vector_props` is
a wire projection, not a write change.

⛔ The expected property set is spelled HERE rather than imported from
`_ROW_VECTOR_PROPS`: importing the implementation's own list would grade only that
the projection was called, not what it removes — so shrinking the constant would
leave the suite green while the vectors came back.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


#: A 384-float vector — the width #15429 measured on the hosted graph.
VECTOR = [round(0.001 * i, 6) for i in range(384)]

#: One row in the shape `properties(n)` returns, vectors and all. Only real NODE
#: properties are here — `embedding_width` and friends are journal-only metadata
#: that `projection/entities.py` forbids on a node, so asserting them would grade a
#: shape the graph never produces.
ROW = {
    "id": "p-15429",
    "content": "Fenwicklow deploys staging to production every Tuesday.",
    "pointKind": "claim",
    "status": "live",
    "createdAt": "2026-12-06T09:00:00Z",
    "embedding": VECTOR,
    "embeddingText": "Fenwicklow deploys staging to production every Tuesday.",
    "embedding_verbatim": True,
}


def _vector_leaks(row: dict) -> list[str]:
    """Every property on `row` that is a stored vector or its bookkeeping."""
    return sorted(k for k in row if k.startswith("embedding"))


def _assert_wire_row(row: dict, door: str) -> None:
    leaks = _vector_leaks(row)
    assert not leaks, (
        f"{door} served the stored vector to the caller: {leaks} on {sorted(row)}. "
        "384 floats ride every search reply (#15429) — a token cost on every call "
        "and a disclosure of a derived representation of the stored text.")
    # The non-vacuous half: the row really is the point, not an empty stub.
    assert row.get("id") == "p-15429" and row.get("content"), (
        f"{door} served no usable row at all, so the assertion above graded "
        f"nothing: {row!r}")


class _Graph:
    """The three reads the door makes: the page's count, its rows, and the tag accessor."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def query(self, cypher: str, params: dict | None = None):
        class _Result:
            def __init__(self, result_set):
                self.result_set = result_set

        if "count(n)" in cypher:
            return _Result([[len(self._rows)]])
        return _Result([[dict(r)] for r in self._rows])


class _Proj:
    def __init__(self, rows: list[dict]) -> None:
        self.g = _Graph(rows)


@pytest.fixture(autouse=True)
def _stdio_transport():
    """`_safe` fails CLOSED when no transport mode is set (#236), which would make
    the alias case measure the gate instead of the door. `test_mcp_server.py` sets
    the same mode for the same reason."""
    from tortoise.mcp_auth import _transport_mode

    token = _transport_mode.set("stdio")
    try:
        yield
    finally:
        _transport_mode.reset(token)


@pytest.fixture
def door(monkeypatch):
    """The REAL shipped SDK/alias, over a graph that returns a vector-bearing row.

    The accessors are NOT doubled: `list_knowledge`, `search_knowledge` and the tag
    accessor all run their shipped code, so the binding under test is the code's —
    a double for the door would implement the arm and decide the answer itself.
    """
    from tortoise import mcp_server
    from tortoise import sdk as sdk_module

    sdk = object.__new__(sdk_module.TortoiseSDK)
    sdk._get_proj = lambda: _Proj([ROW])  # type: ignore[method-assign]
    monkeypatch.setattr(sdk_module, "_ledger_record", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(mcp_server, "_ledger_record_page", lambda *a, **kw: None)
    return sdk


def test_the_raw_row_this_fixture_serves_would_leak(door):
    """The premise, asserted rather than assumed: the row DOES carry the vector.

    Without this the two cases below pass on a fixture that never had a vector to
    leak — the vacuous shape that let this defect ship.
    """
    raw = door._query_points_by_tag("staging")
    assert raw and _vector_leaks(raw[0]), (
        f"the fixture no longer carries a stored vector, so the wire-shape cases "
        f"below grade nothing: {raw!r}")


def test_the_exact_read_serves_no_vector(door):
    """`list_knowledge(kind="claim")` and `search_knowledge(mode="full_text")` are
    the same read, so neither may serve a vector."""
    listed = door._list_knowledge(kind="claim", limit=5)
    assert listed["results"], "the claim read served nothing, so it grades nothing"
    _assert_wire_row(listed["results"][0], "list_knowledge(kind='claim')")

    exact = door.search_knowledge(mode="full_text", limit=5)
    assert exact["results"], "the exact read served nothing, so it grades nothing"
    _assert_wire_row(exact["results"][0], "search_knowledge(mode='full_text')")


def test_the_tag_reads_serve_no_vector(door, monkeypatch):
    """The tag PAGE and the deprecated tag alias read the same accessor, so a leak
    fixed on one of them is not fixed."""
    page = door.search_knowledge(mode="tag", tag="staging")
    assert page["results"], "the tag page served nothing, so it grades nothing"
    _assert_wire_row(page["results"][0], "search_knowledge(mode='tag')")

    from tortoise.mcp_server import tortoise_query_points_by_tag

    alias = tortoise_query_points_by_tag("staging")
    assert alias, "the tag alias served nothing, so it grades nothing"
    _assert_wire_row(alias[0], "tortoise_query_points_by_tag")


def test_the_diary_read_serves_no_vector(door, monkeypatch):
    """#15429 review F1: `list_knowledge(kind="diary")` is the SAME container and
    its rows are `:Point` rows, so it leaked the same family."""
    listed = door._list_knowledge(kind="diary", agent="pi")
    assert listed, "the diary read served nothing, so it grades nothing"
    _assert_wire_row(listed[0], "list_knowledge(kind='diary')")


#: Arguments an arm applies WITHOUT forwarding them to another call, so a
#: "did the value reach what the arm calls?" probe cannot see them. Kept to THREE,
#: justified one by one: the `tag` arm slices its page in-method (`offset`) and
#: filters tombstones in-method (`include_retracted`) over the accessor's whole
#: population; the `hybrid` arm TRANSLATES `scope` rather than forwarding it
#: (`history` becomes `ended_scope=True`, `all` becomes `include_terminal=True`,
#: #4282 owner decision). Both `tag` entries and `scope` are applied IN
#: `search_knowledge` itself, so they legitimately never reach the arm's own call.
#: ⛔ A translation is exactly the shape this carve-out must not turn into a hiding
#: place. That risk is specific to the `scope` entry: the two `tag` rows have other
#: readers (`test_11609_read_containers.py` measures `offset` applying to the served
#: page and `include_retracted` surfacing tombstones), but no other case reads the
#: KWARGS an omitted `scope` produces — `scope`'s translation is measured at the
#: arm by
#: `test_14033_state_cue_gap.py::test_the_omitted_scope_translates_to_the_live_population`
#: (the DEFAULT, which no other case reads at that grain — before it existed,
#: `ended_scope=(scope_word != SCOPE_ALL)` left 315 tests green: #15582), `::test_history_reaches_the_ended_population`
#: and `::test_all_includes_both` — all three drive the real method and read the
#: kwargs the arm receives. (`test_13036_capstone_v2.py::TestSearchReturnsSeededClaim`
#: grades the default's EFFECT indirectly and does red under that mutant; it cannot
#: see a fold spelling such as `"   "` or `" CURRENT "` at all, which is the grain
#: this file's exemption actually turns on.)
IN_METHOD_APPLICATION = {
    ("tag", "offset"), ("tag", "include_retracted"), ("hybrid", "scope"),
}


def test_every_table_entry_is_TRULY_applied_by_its_arm(monkeypatch):
    """The OTHER direction: each table entry must be CONSUMED, not just permitted.

    `test_no_declared_argument_is_silently_dropped_on_any_arm` reads the same table
    the guard reads, so on its own it cannot tell whether an entry is TRUE of the
    arm — a false entry there re-introduces exactly the #15429 drop with a green
    suite. This drives the real method with each entry and requires the VALUE to
    arrive at whatever the arm calls.

    ⛔ Measured by a fresh-context review: before this case existed, adding
    `agent` to the `hybrid` row (an argument that arm never forwards) left the
    suite green while `search_knowledge(mode="hybrid", agent="a")` silently
    dropped it. That is the defect this test closes.
    """
    from tortoise.sdk import TortoiseSDK

    table = TortoiseSDK.SEARCH_ARM_ARGUMENTS
    for mode, applied in table.items():
        for arg in sorted(applied):
            # `filters` is the `**filters` PSEUDO-argument, not a declared one; its
            # forwarding is graded by
            # `test_11609_p12_query_destination::test_filters_on_the_full_text_arm_are_forwarded`.
            if arg == "filters" or (mode, arg) in IN_METHOD_APPLICATION:
                continue
            value = PROBE_VALUES[arg]
            landed: list = []
            _recorder = _recorder_for(landed)

            sdk = object.__new__(TortoiseSDK)
            for arm in ("_tortoise_fts_query", "_search_sessions",
                        "_suggest_entry_points", "_query_points_by_tag"):
                setattr(sdk, arm, _recorder)  # type: ignore[method-assign]
            sdk._list_knowledge = _recorder  # type: ignore[method-assign]
            sdk._issue_insight = _recorder  # type: ignore[method-assign]
            monkeypatch.setattr("tortoise.sdk._ledger_record", lambda *a, **kw: None)

            needs = dict(ARM_NEEDS[mode])
            if mode == "issue_insight" and arg == "query":
                # `subject = title or query` is the arm's contract, so a filler
                # `title` would SHADOW the probed query and the assertion below
                # would grade the wrong value. Query alone satisfies the arm.
                needs.pop("title")
            kwargs = {"mode": mode, **needs, arg: value}
            try:
                sdk.search_knowledge(**kwargs)
            except ValueError as exc:
                raise AssertionError(
                    f"SEARCH_ARM_ARGUMENTS[{mode!r}] claims {arg!r}, but its own guard "
                    f"refused it — a false BLOCK: {exc}") from None
            assert value in landed, (
                f"SEARCH_ARM_ARGUMENTS[{mode!r}] claims {arg!r}, but {value!r} never "
                f"reached what the arm calls — the argument is accepted-and-dropped, "
                f"which is #15429 itself (got {landed!r})")


# ── the guard and the arm table must agree (the class, not one spelling) ──────

#: A NON-DEFAULT probe value for every argument the door declares (bar `limit`,
#: which every arm applies). These are the values #15429's probe found being
#: silently dropped; they are also what proves each table entry means something.
PROBE_VALUES = {
    "query": "Fenwicklow deploys staging production",
    "kind": "statement",
    "tag": "t",
    "entity_type": "operator",
    "offset": 40,
    "include_retracted": True,
    "min_confidence": 0.5,
    "order_by": "date",
    "threshold": 0.5,
    "relationship_filter": "IMPL",
    "traversal_path": "p",
    "agent": "a",
    "topics": ["t"],
    "after": "2026-01-01",
    "before": "2026-02-01",
    "title": "x",
    "body": "y",
    "repo": "o/r",
}

#: The discriminator each arm NEEDS to reach its body at all.
ARM_NEEDS = {
    "hybrid": {}, "full_text": {}, "tag": {"tag": "t"},
    "sessions": {"query": "q"}, "entry_points": {"query": "q"},
    "issue_insight": {"title": "x"},
}


def test_no_declared_argument_is_silently_dropped_on_any_arm(monkeypatch):
    """#15429's class, pinned for EVERY arm and EVERY declared argument.

    The defect was not "`query` is ignored on full_text" — it was "the door
    accepts arguments it does not apply". This walks the whole declared set across
    all six arms and requires, for each, one of exactly two outcomes: the arm
    applies it (`SEARCH_ARM_ARGUMENTS`), or the call REFUSES. A third outcome —
    accepted and dropped — is the defect, and it is what this reds on.

    ⚠️ It reads the table the guard reads, so it cannot tell whether a table entry
    is TRUE of the arm — that direction is graded by
    `test_every_table_entry_is_TRULY_applied_by_its_arm` (plus
    `test_hybrid_really_has_no_offset_to_offer`, which pins why the entry that
    matters most is ABSENT).
    """
    from tortoise.sdk import TortoiseSDK

    table = TortoiseSDK.SEARCH_ARM_ARGUMENTS
    assert set(table) == set(TortoiseSDK.SEARCH_KNOWLEDGE_MODES), (
        "every declared mode needs a row — a missing one would refuse EVERYTHING "
        f"on that arm: {sorted(table)} vs {sorted(TortoiseSDK.SEARCH_KNOWLEDGE_MODES)}")

    sdk = object.__new__(TortoiseSDK)
    # Every arm stubbed to a no-op READ: the guard must decide before any of them
    # runs, so an arm that is reached at all proves the argument was accepted, and
    # none of them needs a graph.
    sdk._query_points_by_tag = lambda *a, **kw: []  # type: ignore[method-assign]
    sdk._list_knowledge = lambda *a, **kw: {  # type: ignore[method-assign]
        "results": [], "total": 0, "hasMore": False}
    for _arm in ("_tortoise_fts_query", "_search_sessions",
                 "_suggest_entry_points"):
        setattr(sdk, _arm, lambda *a, **kw: [])  # type: ignore[method-assign]
    sdk._issue_insight = lambda *a, **kw: {}  # type: ignore[method-assign]
    monkeypatch.setattr("tortoise.sdk._ledger_record", lambda *a, **kw: None)

    silently_dropped = []
    for mode, applied in table.items():
        for arg, value in PROBE_VALUES.items():
            kwargs = {"mode": mode, **ARM_NEEDS[mode], arg: value}
            try:
                sdk.search_knowledge(**kwargs)
            except ValueError:
                if arg in applied:
                    silently_dropped.append(
                        f"mode={mode!r} REFUSES {arg}= although its table says it "
                        "applies it (an over-block)")
                continue
            if arg not in applied:
                silently_dropped.append(
                    f"mode={mode!r} ACCEPTS {arg}= and its table says it does not "
                    "apply it (the #15429 drop)")
    assert not silently_dropped, "\n".join(silently_dropped)


def _recorder_for(sink: list):
    """A call recorder writing into `sink` — a FACTORY, so no closure over a loop
    variable is created (ruff B023, which is in the CI select set)."""

    def _record(*a, **kw):
        sink.extend(a)
        sink.extend(kw.values())
        return []

    return _record


def test_a_filter_is_not_set_by_its_VALUE_but_by_its_KEY(monkeypatch):
    """⛔ "Not set" is a property of the KEY, not of the value (#15429 review).

    Cycle 3 narrowed the filter refusal to `any(filters.values())` so a caller
    passing `ended_scope=False` (the default read) would not be refused. That fixed
    one false block and RE-ADMITTED a silent drop: `isClosed=False` is a real
    CONSTRAINT on a property named `isClosed`, not a not-set spelling — and on an
    arm that does not forward filters it was then dropped again, which is the
    #15429 wrong-FULL class one boolean over. Measured at base: `mode="tag",
    isClosed=False` raised; with the naive narrowing it was silently dropped.

    This pins both directions, so neither fix can be reverted alone.
    """
    from tortoise.sdk import TortoiseSDK

    sdk = object.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda *a, **kw: []  # type: ignore[method-assign]
    sdk._search_sessions = lambda *a, **kw: []  # type: ignore[method-assign]
    sdk._query_points_by_tag = lambda *a, **kw: []  # type: ignore[method-assign]
    monkeypatch.setattr("tortoise.sdk._ledger_record", lambda *a, **kw: None)

    # The not-set spellings the STATE-BEHAVIOUR switches use: served. An EMPTY
    # `filters=` mapping is "asks nothing" too — and a NON-empty one is refused,
    # because `filters=` becomes a property NAMED `filters` and matches nothing.
    for mode, extra in (("hybrid", {"ended_scope": False}),
                        ("sessions", {"ended_scope": False}),
                        ("hybrid", {"filters": {}})):
        kwargs = {"mode": mode, "query": "q", **extra}
        sdk.search_knowledge(**kwargs)

    # ⛔ The PSEUDO-KEY `filters=` is never a property name: a truthy mapping is
    # refused on EVERY arm — `full_text` included, where property filters ARE
    # forwarded — because `n.`filters` = $filters` matches nothing and answers an
    # authoritative empty page (#6146).
    #
    # ⛔ NO `query=` on the `full_text` leg: that arm refuses `query` too, so the
    # call would raise for the OTHER reason and this case would stay green with the
    # pseudo-key guard deleted (measured by review cycle 7). And the assertion is
    # the HEAD clause, not a substring — the remedy sentence always contains
    # `filters=`, so `"filters" in str(exc)` is satisfied by every refusal.
    for mode, extra in (("full_text", {"filters": {"status": "live"}}),
                        ("hybrid", {"filters": {"status": "live"}, "query": "q"})):
        with pytest.raises(ValueError) as exc:
            sdk.search_knowledge(mode=mode, **extra)
        assert str(exc.value).startswith("search_knowledge: filters "), exc.value

    # ⛔ The STRIP half, on the one arm that actually forwards filters: `filters={}`
    # is served AND does not become a filter named `filters` (left in, it would be
    # built into `n.`filters` = $filters` by `_paginated_query` and answer an
    # authoritative empty page — the #6146 class this whole block exists for).
    forwarded: list = []
    sdk._list_knowledge = lambda *a, **kw: (  # type: ignore[method-assign]
        forwarded.append(kw), {"results": [], "total": 0, "hasMore": False})[1]
    sdk.search_knowledge(mode="full_text", filters={})
    assert forwarded and "filters" not in forwarded[0], (
        f"an empty `filters=` mapping reached the accessor as a property filter: "
        f"{forwarded!r}")

    # A falsy value on any OTHER key is a CONSTRAINT: refused, never dropped.
    for mode, extra in (("hybrid", {"isClosed": False}),
                        ("tag", {"isClosed": False}),
                        ("tag", {"status": ""}),
                        ("sessions", {"outdated": False}),
                        ("hybrid", {"filters": {"status": "live"}})):
        kwargs = {"mode": mode, "query": "q", "tag": "t", **extra}
        with pytest.raises(ValueError) as exc:
            sdk.search_knowledge(**kwargs)
        assert next(iter(extra)) in str(exc.value), (
            f"the refusal does not name the filter key the caller passed, so it is "
            f"not fixable in one step: {exc.value}")


#: Where each arm's arguments actually LAND, and under what name. An INDEPENDENT
#: oracle for the table: the target function's own signature, not the table itself.
ARM_TARGETS = {
    "hybrid": ("_tortoise_fts_query", {
        "query": "query", "kind": "kind", "entity_type": "entity_type",
        "min_confidence": "min_confidence", "order_by": "order_by",
        "threshold": "threshold", "relationship_filter": "relationship_filter",
        "traversal_path": "traversal_path",
        "include_retracted": "include_terminal"}),
    "full_text": ("_list_knowledge", {
        "kind": "point_kind", "offset": "offset",
        "include_retracted": "include_retracted"}),
    "sessions": ("_search_sessions", {
        "query": "query", "agent": "agent", "topics": "topics",
        "after": "after", "before": "before", "offset": "offset"}),
    "entry_points": ("_suggest_entry_points", {
        "query": "query", "kind": "kind_filter"}),
}


def test_no_table_entry_can_be_REMOVED_without_a_false_block():
    """The COMPLEMENT direction, which the table cannot judge about itself.

    `test_every_table_entry_is_TRULY_applied_by_its_arm` proves a listed entry is
    consumed; it says nothing about an entry someone DELETES. Removing one turns a
    read that works into a refusal — the false block — and a fresh-context review
    measured exactly that: dropping `traversal_path` from `hybrid`, `offset` from
    `full_text`, or `include_retracted` from `sessions` left the whole suite green.

    The oracle here is the FORWARDED FUNCTION's signature, which is independent of
    the table: an entry must name something the arm's target really takes, and an
    argument the target really takes must be IN the table. `tag` and
    `issue_insight` are absent on purpose — the first applies its three arguments
    in-method, the second is positionally constructed — so they are graded by
    `test_every_table_entry_is_TRULY_applied_by_its_arm` alone.
    """
    import inspect

    from tortoise.sdk import TortoiseSDK

    for mode, (target_name, mapping) in ARM_TARGETS.items():
        params = set(inspect.signature(getattr(TortoiseSDK, target_name)).parameters)
        applied = TortoiseSDK.SEARCH_ARM_ARGUMENTS[mode]
        for declared, forwarded_as in mapping.items():
            assert declared in applied, (
                f"`{target_name}` takes `{forwarded_as}`, so the `{mode}` arm forwards "
                f"`{declared}=` — but SEARCH_ARM_ARGUMENTS[{mode!r}] does not list it, "
                "so the guard would REFUSE a read that works (a false block). "
                "Add it back.")
            assert forwarded_as in params, (
                f"SEARCH_ARM_ARGUMENTS[{mode!r}] claims `{declared}=`, but "
                f"`{target_name}` has no `{forwarded_as}` parameter — either the table "
                "entry is stale or the arm stopped forwarding it, which re-opens the "
                "#15429 silent drop.")


def test_hybrid_really_has_no_offset_to_offer():
    """The TABLE ENTRY that matters most, pinned to the reason it exists.

    `hybrid` refuses `offset` because `_tortoise_fts_query` has no such parameter —
    so a paging caller was re-receiving page 1 forever. If offset is ever
    implemented on that arm, this reds and the table entry goes with it; the
    entry must never be "helpfully" added back without the parameter.
    """
    import inspect

    from tortoise.sdk import TortoiseSDK

    params = inspect.signature(TortoiseSDK._tortoise_fts_query).parameters
    assert "offset" not in params, (
        "`_tortoise_fts_query` now takes `offset` — either wire it through the "
        "`hybrid` arm and drop it from SEARCH_ARM_ARGUMENTS['hybrid']'s absent "
        "set, or the refusal above is now a false block")
    assert "offset" not in TortoiseSDK.SEARCH_ARM_ARGUMENTS["hybrid"]


#: An `:Event` row in the shape `properties(e)` returns. `session_indexer` writes
#: `set_embedding_clause("e")`, so sessions carry the same vector family Points do.
EVENT_ROW = {
    "eventId": "e-15429",
    "eventKind": "AgentSession",
    "name": "Fenwicklow deploys staging to production every Tuesday.",
    "startedAt": "2026-12-06T09:00:00Z",
    "embedding": VECTOR,
    "embeddingText": "Fenwicklow deploys staging to production every Tuesday.",
}


def _sessions_rows(monkeypatch, *, semantic: bool) -> list[dict]:
    """Drive the SHIPPED `mode="sessions"` arm over a graph of `:Event` rows.

    `semantic=False` -> the hybrid leg contributes nothing, so the LEGACY CONTAINS
    branch runs (`RETURN properties(e)` straight into `out`).
    `semantic=True` -> the hybrid leg contributes one scored id, so the SEMANTIC
    branch runs (the `props_by_id` map built from a second
    `RETURN properties(e)`), which is the production path whenever the graph
    carries embeddings.
    """
    from tortoise import sdk as sdk_module

    sdk = object.__new__(sdk_module.TortoiseSDK)
    sdk._get_proj = lambda: _Proj([EVENT_ROW])  # type: ignore[method-assign]
    hits = ([{"id": EVENT_ROW["eventId"],
             "scores": {"fts": 1.0, "vector": None, "rrf": 1.0}}]
            if semantic else [])
    monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda *a, **kw: hits, raising=False)
    monkeypatch.setattr(sdk_module, "_ledger_record", lambda *a, **kw: None)
    return sdk.search_knowledge(query="staging deploy", mode="sessions")


def test_the_sessions_read_serves_no_vector(monkeypatch):
    """#15429 review C2: `mode="sessions"` serves `:Event` rows, not `:Point` rows,
    and `session_indexer` writes `set_embedding_clause("e")` on them — so the arm
    leaked the SAME family the Point containers did.

    The docstring this PR wrote claims EVERY row its containers serve is the wire
    shape; this is the arm that made that absolute false. The arm has TWO
    `RETURN properties(e)` reads — the semantic one and the legacy CONTAINS
    fallback — and BOTH are graded here: a projection on only one of them leaves
    the production path (embeddings present) leaking, which is the arm a green
    suite would otherwise never touch.
    """
    for semantic in (False, True):
        rows = _sessions_rows(monkeypatch, semantic=semantic)
        branch = "semantic" if semantic else "legacy"
        assert rows, (
            f"the sessions read ({branch} branch) served nothing, so the assertion "
            f"below grades nothing")
        leaks = _vector_leaks(rows[0])
        assert not leaks, (
            f"search_knowledge(mode='sessions') served the stored vector to the "
            f"caller on its {branch} branch: {leaks} on {sorted(rows[0])}. An "
            f"`:Event` row is `properties(e)` too, so the 384 floats ride every "
            f"session search (#15429).")
        # The non-vacuous half: the row really is the session, not an empty stub.
        assert rows[0].get("eventId") == "e-15429", (
            f"the sessions read ({branch} branch) served no usable row at all: "
            f"{rows[0]!r}")
