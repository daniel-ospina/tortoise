"""Interface B — the cache projection's contract, made executable (#7971).

WHAT THIS PINS. `docs/architecture/STORAGE-ARCHITECTURE.md` §2.0 makes
**Postgres the record and FalkorDB a derived hot cache**. `tortoise/projection/`
already is a replay — **of the journal**. This module's subject is the *other*
direction: the record's **state**, materialised into the cache, one way.

Four claims, and each is a test here rather than a sentence in a design doc:

1. **ONE-WAY BY CONSTRUCTION.** Nothing on this path reads the cache to decide
   what to project. The only reads the materializer issues are the endpoint
   `MATCH`es, which resolve a **record** coordinate — never a cache fact.
2. **THE CACHE IS NEVER AUTHORITATIVE.** Every property the projection writes
   has a **PRIMARY claim in the record**, read from the schema and the placement
   table (`#7968`/`#7955`) — and no DERIVED/VOLATILE name is ever written, which
   is what makes the clause non-vacuous: the schema *refuses* those names, and a
   projection that dropped the distinction would carry them.
3. **REBUILDABLE FROM THE RECORD ALONE.** A rebuild's node key set and per-node
   field set are a function of the record — plus the fold's DECLARED `ON CREATE`
   constants, `cache_projection.FOLD_ON_CREATE_DEFAULTS` (#9634), which fill a
   field the record row is SILENT about — and of nothing else, and projecting
   the same view twice yields the same statement multiset (idempotent).
4. **A COLD REGION READS `not-hot`, NEVER `empty`.** The declaration is written
   **after** the writes and is a function of what was materialised, so a record
   key the projection did not write is not claimed hot — and an `empty` read
   over it becomes **`degraded`**, never `empty`.

WHY THE PLACEMENT TABLE IS IMPORTED, NOT RE-DECLARED. `#7968`'s
`tests/test_record_schema_placement.py` already parses §17.5 and resolves its
eight rows; `tortoise/cache_projection.py` reads the same table for the property
namespace. This suite asserts the two readings agree with the schema on disk, so
a third declaration cannot appear.

NO DATABASE IS NEEDED for everything above — the live half of S3/S9 (project →
destroy the cache → re-project from the record alone) is
`tests/test_cache_projection_live.py`, which skips visibly when no engine is
reachable rather than passing vacuously.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tests.test_record_schema_placement import (
    SECTION_TABLE,
    expand_edge_property,
    parse_placement,
)
from tortoise import cache_projection as cp
from tortoise import record_projection as rp
from tortoise.residency import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    RESIDENCY_HOT,
    RESIDENCY_NOT_HOT,
    ResidencyDeclaration,
    apply_residency,
    mark_residency,
)
from tortoise.status_vocabulary import STATUS_DEGRADED, STATUS_EMPTY

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = Path(REPO_ROOT / "supabase" / "migrations")

#: Every (section, property, class) the placement table declares, §2.7 applied.
PLACEMENT_ROWS = parse_placement()

#: `{table: {column}}` and `{table: {refused props name}}`, from the SQL.
TABLE_COLUMNS = rp.table_columns(MIGRATIONS)
REFUSED = rp.refused_props_names(MIGRATIONS)

#: section → table, plus the Edges section's home.
SECTION_TABLE_ALL = {**SECTION_TABLE, "Edges": "relation"}


def _fold_source() -> str:
    """`projection/entities.py` with whole-line `#` comments REMOVED.

    The fold's clauses are separated by long comment blocks that QUOTE the
    clause shapes (e.g. "this arm used to read ``s.subjectKind=$sk``"), so a
    source-parsed assertion that keeps comments matches PROSE as often as code —
    and a naive `ON MATCH` truncation lands inside such a comment. That is how
    the Subject pin went vacuous when #9572 put a comment between `s.name=$name`
    and the clause it explains: the slice ended 90 characters in, so the guard
    inspected a comment instead of a clause.

    Only whole-line comments are dropped (no pinned clause sits on a commented
    line); the file is still read from disk, so the pins remain source-parsed and
    need no engine.
    """
    path = REPO_ROOT / "tortoise" / "projection" / "entities.py"
    return "\n".join(
        line for line in path.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )


def _rows(cls: str):
    """Placement rows of one class, edge predicates EXPANDED to properties."""
    for section, prop, c in PLACEMENT_ROWS:
        if c != cls:
            continue
        for name in expand_edge_property(prop):
            yield SECTION_TABLE_ALL[section], name


def _view():
    nodes = [
        _node("Point", {"id": "p-1", "content": "c", "is_operator": False,
                        "point_kind": "claim", "props": {"openSetProp": 1}}),
        _node("Object", {"id": "acme", "name": "acme", "props": {}}),
    ]
    rels = [cp.RecordRelation(
        rel_type="aboutObject", src_label="Point", src_key="p-1",
        tgt_label="Object", tgt_key="acme", idx=0, props={})]
    return cp.RecordView(nodes=tuple(nodes), relations=tuple(rels))


def _node(label: str, row: dict):
    table = cp.NODE_TABLES[label]
    key_column = rp.snake(cp.KEY_PROPERTY[label])
    full = {c: None for c in TABLE_COLUMNS[table]}
    full[key_column] = f"k-{label}"
    full.update(row)
    full.setdefault("props", {})
    return cp.node_from_row(label, full)


# ── 1. the read shape is total and lossless ────────────────────────────────


def _declared_not_projectable() -> set[tuple[str, str]]:
    """`{(table, column)}` the projection DECLARES it must not materialise.

    Read from `cache_projection.CACHE_FORBIDDEN_COLUMNS`, never restated: the
    two tests below use it as the ONLY permitted reason for a PRIMARY row not
    to project, so a column that stops projecting for any other reason still
    reds them (#10394).
    """
    return {(table, column)
            for table, columns in cp.CACHE_FORBIDDEN_COLUMNS.items()
            for column in columns}


def test_every_primary_property_has_a_canonical_spelling_that_is_projected():
    """The record's PRIMARY field set survives, spelled the GRAPH's way.

    `pointKind` is the graph property; `point_kind` is the column. A projection
    that wrote the column name would rename the whole namespace, and the S1/S3
    field contract would be broken by a spelling.

    ⛔ ONE DECLARED EXCEPTION, and it is a THIRD category rather than a hole in
    the rule (`#10394`): a column can be PRIMARY in the record — authority that
    must be stored — and forbidden in the CACHE, because the target store is
    where §9.1/D1 says the value must not live at all (`source.story_arc`,
    `event.story_arc`: the S1 narrative, whose home is
    `public.session_narrative`). The exemption is not a wildcard: the set of
    exemptions ASSERTED below is derived from
    `CACHE_FORBIDDEN_COLUMNS` and must equal the set of PRIMARY rows that fail
    to project, so any OTHER column that stops projecting reds this test.
    """
    exempt: set[tuple[str, str]] = set()
    unresolved = []
    for table, prop in _rows("P"):
        if table not in cp.placement_columns():
            continue  # a predicate-only row (no property, e.g. `mitigated_by.*`)
        canonical = cp.canonical_property(table, rp.snake(prop))
        if canonical not in cp.projected_properties(table):
            if rp.snake(prop) in cp.cache_forbidden_columns(table):
                exempt.add((table, rp.snake(prop)))
                continue
            unresolved.append((table, prop, canonical))
    assert not unresolved, (
        "a PRIMARY property the placement table declares is NOT projected — "
        f"the cache would be poorer than the record: {unresolved}"
    )
    # ⛔ THE SET'S CONTENTS ARE PINNED SEPARATELY, because the equality above
    # cannot catch an OVER-BROAD entry (measured: adding a live PRIMARY column —
    # `source.title` — to the declaration reds NOTHING; the gate ratifies it,
    # since `exempt` is built from the same declaration). One explicit allowance
    # per table means a new entry forces a deliberate edit here, and a leaked
    # one is a red rather than a silently narrower projection.
    assert {
        "source": frozenset({"story_arc"}),
        "event": frozenset({"story_arc"}),
    } == cp.CACHE_FORBIDDEN_COLUMNS, (
        "the not-projectable declaration changed: "
        f"{ {t: sorted(c) for t, c in cp.CACHE_FORBIDDEN_COLUMNS.items()} }. "
        "Every entry is a PRIMARY column the cache will NEVER write — adding one "
        "silently narrows the restored field set, so it is a decision that "
        "belongs in this test and in §9.1's placement rows, not in a one-line "
        "dict edit (#10394)")
    assert exempt == _declared_not_projectable(), (
        "the set of PRIMARY rows that do not project is not the set the "
        f"projection DECLARES it must not materialise: {sorted(exempt)} vs "
        f"{sorted(_declared_not_projectable())}. Either a column silently "
        "stopped projecting, or `CACHE_FORBIDDEN_COLUMNS` names a column that "
        "is not a PRIMARY row (and the entry is then doing nothing)")


def test_a_primary_property_round_trips_through_a_record_row():
    """Arrange a real row shape and assert the value lands under its own name.

    The DECLARED not-projectable columns are asserted the other way round: a row
    that CARRIES one must not have it on the node, and must still carry its
    neighbours. Both directions are here so the exemption cannot become a place
    where a column's presence/absence is simply unobserved — the behaviour is
    the seam the RECORD → CACHE restore runs through (`#10394` door 2), and
    `tests/test_9555_narrative_cache_rebuild.py` measures it on a real restore.
    """
    forbidden = _declared_not_projectable()
    checked_forbidden: set[tuple[str, str]] = set()
    for table, prop in _rows("P"):
        if table == "relation":
            continue  # exercised by the relation test below
        if rp.snake(prop) not in TABLE_COLUMNS.get(table, ()):
            continue
        label = next(k for k, v in cp.NODE_TABLES.items() if v == table)
        canonical = cp.canonical_property(table, rp.snake(prop))
        # The NEIGHBOUR is a `props`-tail key: an ordinary open-set property
        # that reaches the node through the same function, and one that can
        # never collide with the placement row under test (`summary` is itself a
        # PRIMARY row on `source`/`event`).
        row = {rp.snake(prop): "v", "props": {"openSetProp": "kept"}}
        got = _node(label, row)
        if (table, rp.snake(prop)) in forbidden:
            checked_forbidden.add((table, rp.snake(prop)))
            assert canonical not in got.props, (
                f"{table}.{rp.snake(prop)} is DECLARED not-projectable "
                f"(`CACHE_FORBIDDEN_COLUMNS`) but a row carrying it projected "
                f"{canonical!r} anyway — the deny is not reaching the seam")
            assert got.props.get("openSetProp") == "kept", (
                f"{table}: the not-projectable deny dropped the whole row "
                "instead of the one column")
            continue
        assert got.props.get(canonical) == "v", (
            f"{table}.{rp.snake(prop)} did not project to {canonical!r} "
            f"(the placement table spells it {prop!r})"
        )
    assert checked_forbidden == forbidden, (
        f"a declared not-projectable column was never exercised: "
        f"{sorted(forbidden - checked_forbidden)} — a stale entry would keep "
        "guarding a name while the real column projected freely")


def test_the_props_tail_filters_a_not_projectable_column_in_PROPERTY_space(
        monkeypatch):
    """The tail is keyed by GRAPH PROPERTY names; the deny set is COLUMN names.

    ⛔ WHY THIS IS PINNED WITH A SYNTHETIC ENTRY. `_props_from_row`'s tail filter
    widens `forbidden` through `placement_spellings()`, because five columns are
    AMBIGUOUS (`ambiguities()`: `event.session_id` → `sessionId`/`session_id`, …)
    and filtering on the column name alone would let a forbidden AMBIGUOUS column
    walk through the open-set door while the column door stayed shut. But
    `story_arc` — the one column `CACHE_FORBIDDEN_COLUMNS` declares today — spells
    IDENTICALLY in both spaces, so `tail_denied == forbidden` on every declared
    entry and deleting the widening changes no test outcome: the same
    cannot-red shape the column door one screen up documents. Rather than assume
    the widening works, this arm makes a forbidden column AMBIGUOUS and asserts
    the GRAPH spelling is what the tail drops.

    Nothing here states a policy: the column is borrowed from the placement
    table's own ambiguity list and the declaration is monkeypatched, so the real
    `CACHE_FORBIDDEN_COLUMNS` is untouched.

    ⛔ THE CACHE MUST BE CLEARED IN BOTH `try` AND `finally`, and this is not
    housekeeping — it is the difference between a test and a landmine. The
    monkeypatched entry REPLACES `event`'s set, so during the patch `story_arc`
    is not forbidden and the `projected_columns("event")` call this test makes
    caches a projection that KEEPS it. `monkeypatch` restores the dict and not
    that cache, so the stale entry then outlives the test — and
    `test_9555_narrative_cache_rebuild.py::test_the_record_restore_writes_no_story_arc_on_any_node`
    reports this PR's own seam as re-opened (`projected_columns('event') still
    keeps 'story_arc' …`) on a CORRECT tree. Measured: running this test and
    that pin together in one selection failed 1 of 2 before this clear was
    added, and passes after. Clearing in `finally` too, so a failure inside the
    asserts cannot leak it either. The `props`-tail arm in
    `test_9555_narrative_cache_rebuild.py` (2c) already does exactly this.
    """
    column = "session_id"
    spellings = cp.placement_spellings()["event"][column]
    property_name = next(s for s in spellings if s != column)
    assert property_name != column, "the column no longer spells itself the graph's way"

    monkeypatch.setitem(cp.CACHE_FORBIDDEN_COLUMNS, "event",
                        frozenset({column}))
    cp.projected_columns.cache_clear()
    try:
        row = {"props": {property_name: "the S1 narrative",
                         "openSetProp": "kept"}}
        got = _node("Event", row)
        assert property_name not in got.props, (
            f"`event.{column}` is declared not-projectable but its GRAPH spelling "
            f"{property_name!r} reached the node through the `props` tail — the "
            "tail filter is keyed in COLUMN space and cannot deny an ambiguous "
            "column")
        assert got.props.get("openSetProp") == "kept", (
            "the tail deny dropped the whole tail instead of the one property")
    finally:
        cp.projected_columns.cache_clear()


def test_no_derived_property_has_a_record_column():
    """DERIVED/VOLATILE ⇒ no column — the schema is the first line, stated.

    This is WHY the behavioural refusal below is about the `props` tail and not
    a column: `#7968`'s pin already fails if a DERIVED name gets a column, so a
    record row cannot carry one. A future schema that adds one reds THIS test
    and `test_record_schema_placement.py` together, rather than silently
    promoting a recomputed value to authority.

    ⛔ ONE DECLARED EXCEPTION, AND IT IS DECLARED IN CODE RATHER THAN EXEMPTED
    HERE (#13220). `record_projection.DERIVED_COLUMNS` names the DERIVED values
    that DO have a column and still may not be carried by a payload —
    `object.embedding` / `subject.embedding`, which the owner's 2026-11-17 ruling
    requires INDEXED IN POSTGRES (impossible without storing them) and which
    only the record's own derivation may write. Subtracting that declaration —
    rather than relaxing the loop — keeps this test's property intact: a DERIVED
    property with a column that is NOT declared there still reds it, and the
    next `DERIVED_COLUMNS` entry has to be argued for in the module that owns the
    payload refusal.
    """
    declared = {(table, column)
                for table, columns in rp.DERIVED_COLUMNS.items()
                for column in columns}
    stray = []
    for table, prop in _rows("D"):
        column = rp.snake(prop)
        if column in TABLE_COLUMNS.get(table, ()) and (table, column) not in declared:
            stray.append((table, prop))
    assert not stray, f"a DERIVED property has a record column: {stray}"


def test_every_declared_derived_column_really_is_a_derived_property():
    """The exception list cannot rot into an exemption (#13220).

    Both directions, like the type-contract pin's named set: a `DERIVED_COLUMNS`
    entry for a property §17.5 calls PRIMARY is a lane claiming a refusal it does
    not need, and an entry for a column no migration declares is dead text.
    """
    derived = {(table, rp.snake(prop)) for table, prop in _rows("D")}
    for table, columns in rp.DERIVED_COLUMNS.items():
        for column in columns:
            assert (table, column) in derived, (
                f"record_projection.DERIVED_COLUMNS names {table}.{column}, "
                "which §17.5 does not classify DERIVED/VOLATILE")
            assert column in TABLE_COLUMNS.get(table, ()), (
                f"record_projection.DERIVED_COLUMNS names {table}.{column}, "
                "which no migration declares")


def test_a_derived_name_in_the_props_tail_is_refused():
    """S3's contract clause at its one reachable door.

    A column cannot carry a DERIVED name (the test above). The `props` tail
    CAN, and the tail is written verbatim — so the projection refuses a name
    the schema's own CHECK refuses, loudly. This is the mutation target: delete
    the guard in `_props_from_row` and the cache acquires `confidence`, an EP
    scalar recomputed from the structure, as stored authority.
    """
    with pytest.raises(cp.CacheProjectionError):
        _node("Point", {"id": "p-1", "props": {"confidence": 0.9}})
    with pytest.raises(cp.CacheProjectionError):
        _node("Object", {"id": "acme", "name": "acme",
                          "props": {"embedding": [0.1]}})


def test_a_derived_column_on_a_record_row_projects_nothing():
    """A DERIVED column must never be PROJECTED as a PRIMARY claim.

    ⛔ THIS GUARD IS LIVE SINCE #13220. It was written as a forward guard ("today
    no DERIVED row has a column, so it cannot fire") and that day arrived:
    `object.embedding`/`subject.embedding` are declared columns
    (`record_projection.DERIVED_COLUMNS`) because the owner's 2026-11-17 ruling
    requires them indexed in Postgres. What must stay true is the property this
    test owns — the CACHE projection still projects neither the column nor the
    graph spelling, i.e. a recomputed value does not become a node property with
    a PRIMARY claim because the record happens to store it.
    """
    with_column = [
        (table, prop) for table, prop in _rows("D")
        if rp.snake(prop) in TABLE_COLUMNS.get(table, ())
    ]
    declared = {(table, column)
                for table, columns in rp.DERIVED_COLUMNS.items()
                for column in columns}
    undeclared = [(table, prop) for table, prop in with_column
                  if (table, rp.snake(prop)) not in declared]
    assert not undeclared, (
        "a DERIVED property now HAS a record column that "
        "`record_projection.DERIVED_COLUMNS` does not declare — the column door "
        f"is live and this test's body must decide it: {undeclared}"
    )
    leaked = []
    for table, prop in _rows("D"):
        column = rp.snake(prop)
        if column not in TABLE_COLUMNS.get(table, ()):
            continue  # no column exists — covered by the test above
        if column in cp.RECORD_HELD_VECTOR_COLUMNS.get(table, frozenset()):
            # ⛔ THE ONE DECLARED EXCEPTION (#13447), and it is not a relaxation of
            # the rule above. #13220 gave these two labels a real COLUMN for a
            # DERIVED name because the owner requires the vector INDEXED in
            # Postgres; a value the record HOLDS must come BACK on the way out, or
            # `record-restore` lands `:Object`/`:Subject` silently vectorless. The
            # projection writes it in its OWN clause (`vecf32($embedding)`, via
            # `stored_form.STORED_VECTOR_PROPS`) — never as a `$props` claim — so
            # the property this test owns ("a recomputed value does not become a
            # node property with a PRIMARY claim from the props bag") is intact;
            # `test_13447_derived_embedding_seam.py` pins the clause AND pins that
            # the `props` tail still refuses the name.
            continue
        label = next((k for k, v in cp.NODE_TABLES.items() if v == table), None)
        if label is None:
            continue
        got = _node(label, {column: [0.1, 0.2]})
        if prop in got.props or column in got.props:
            leaked.append((table, prop))
    assert not leaked, (
        "a DERIVED/VOLATILE property is projected as if it had a PRIMARY claim: "
        f"{leaked}"
    )


def test_the_unclassified_column_set_is_exactly_the_declared_four():
    """A NEW record column reds this suite rather than being silently dropped.

    Four columns are neither in the placement table nor refused by the schema:
    §2.8's narrowed carve-out exception (`baseline_alpha`/`baseline_beta`) and
    the two Subject lifecycle fields. They are declared in
    `cache_projection.ADDITIONAL_PRIMARY_COLUMNS`. Anything else is a column
    nobody classified, which is a LOUD failure — never a silent drop.

    ⛔ #11642 ADDS A THIRD DECLARED CLASS, SUBTRACTED HERE RATHER THAN COUNTED:
    `record_projection.GENERATED_COLUMNS` (`embedding_vec` on `point`/`source`/
    `event`) — columns POSTGRES computes, which the projection must never bind
    and the cache must never hold. It is the SAME declaration `_props_from_row`
    skips them by (imported, not re-listed), so the reader that drops them and
    the pin that accounts for them cannot disagree. The property this test owns
    is unchanged: a column in NONE of the declared classes still reds it.
    """
    declared = {
        (table, column)
        for table, cols in cp.ADDITIONAL_PRIMARY_COLUMNS.items()
        for column in cols
    }
    unclassified = set()
    for table, columns in TABLE_COLUMNS.items():
        if table not in cp.placement_columns():
            continue
        mapped = set(cp.placement_columns()[table])
        refused = set(REFUSED.get(table, ()))
        rest = (set(columns) - mapped - refused
                - cp.bookkeeping_columns(table) - declared
                - set(cp.GENERATED_COLUMNS))
        unclassified |= {(table, c) for c in rest}
    assert unclassified == set(), (
        "the record gained a column the cache projection has not classified — "
        f"{sorted(unclassified)}"
    )
    assert declared, "the declaration itself vanished"


def test_type_upgrade_preserves_cached_properties_across_reader_versions():
    """A reader can receive expanded rows before its schema package changes."""
    for label in ("Point", "Subject", "Object", "Event", "Source"):
        base = {"props": {"openSetProp": "kept"}}
        before = _node(label, base)
        fields = {"kind_concept_id": "kind-1"}
        expected = {"kindConceptId": "kind-1"}
        if label == "Source":
            fields["genre_concept_id"] = "genre-1"
            expected["genreConceptId"] = "genre-1"
        for kind, genre in (({"_skos_old_kind": "core:other"}, {"_skos_old_genre": "news"}),
                            ({"_skos_kind_auto": True}, {"_skos_genre_auto": False})):
            provenance = kind | genre if label == "Source" else kind
            assert _node(label, base | dict.fromkeys(fields | provenance)) == before
            # Older writers can also leave the journal's inference hint in props.
            tail = {**base["props"], **kind, **genre, "_skos_inferred": ["kind"]}
            expanded = _node(label, {"props": tail, **fields, **provenance})
            assert expanded == replace(before, props=before.props | expected)

    for label, column in (("Point", "genre_concept_id"), ("Point", "_skos_old_genre"),
                          ("Session", "kind_concept_id"), ("Session", "_skos_old_kind"),
                          ("Point", "_skos_genre_auto"), ("Session", "_skos_kind_auto"),
                          ("Subject", "_skos_unknown")):
        with pytest.raises(cp.UnknownRecordColumn):
            _node(label, {"props": {}, column: "unexpected"})


def test_an_unclassified_column_fails_loudly():
    """The fail-closed direction of the test above."""
    row = {**{c: None for c in TABLE_COLUMNS["point"]},
           "id": "p-1", "invented_by_a_future_migration": 1, "props": {}}
    with pytest.raises(cp.UnknownRecordColumn):
        cp.node_from_row("Point", row)


def test_the_placement_tables_ambiguities_are_exactly_the_five_declared():
    """A column the table spells two ways cannot be named by the record alone.

    ⚠️ A FINDING, pinned so it cannot drift: the placement table enumerates
    FIVE columns in BOTH spellings — four on `public.source` (`session_id`,
    `event_id`, `source_path`, `document_kind`) and one on `public.event`
    (`session_id`) — because the graph's document writer emits the snake forms
    while the session-capture writer mints the camel forms
    (`projection/entities.py::_SOURCE_NODE_PROPS` says so itself). `snake()` is
    therefore **not injective** over the graph's namespace, so a record-sourced
    cache cannot be byte-identical to a journal-sourced one for these five
    fields until one spelling wins (#7955/#7968).
    """
    assert sorted(cp.ambiguities()) == [
        "event.session_id",
        "source.document_kind",
        "source.event_id",
        "source.session_id",
        "source.source_path",
    ]
    # ⛔ The CHOICE is pinned, not just the SET: `canonical_property` delegating
    # to `placement_columns` would otherwise make the obvious assertion
    # tautological, and flipping `_prefer` to snake-first would leave the suite
    # green while silently renaming five graph properties.
    expected_canonical = {
        "event.session_id": "sessionId",
        "source.document_kind": "documentKind",
        "source.event_id": "eventId",
        "source.session_id": "sessionId",
        "source.source_path": "sourcePath",
    }
    got = {
        column: cp.canonical_property(*column.split(".", 1))
        for column in cp.ambiguities()
    }
    assert got == expected_canonical, (
        "the canonical (chosen) spelling drifted from camelCase-first — a "
        f"record-sourced cache would rename the field: {got}"
    )


# ── 2. the keys are the contract's, read from the schema ────────────────────


def test_key_properties_are_the_interface_e_contract_read_from_the_ddl():
    """Read from `node_identity`'s generated CASE, never restated here.

    ⚠️ The CASE is declared TWICE on disk: the CREATE TABLE in
    `20261012000001` and the forward re-declaration in `20261027000001` (#9881
    moved `Object`/`Subject` from `name` to `id`). The reader walks every record
    migration and takes the LAST declaration, so the map below is the POST-move
    contract — the one the database enforces. A reader pinned to the original
    file reported `name` while the live schema required `id`.
    """
    expected = {
        "Point": "id",
        "Event": "id",
        "Subject": "id",
        "Object": "id",
        # #15702 slice 2 — `Source` keys on its immutable `id`; `url` is the
        # mutable lookup property (`20261212000001_record_source_id_key.sql`).
        "Source": "id",
        "Session": "id",
        # #15781 — SKOS Concept keys on its immutable `id` (`20261212000010_record_skos_concept_foundation.sql`).
        "Concept": "id",
    }
    assert expected == cp.KEY_PROPERTY
    for name in ("20261012000001_record_event_stream.sql",
                 "20261027000001_record_semantic_id_key.sql",
                 "20261210000005_record_event_id_key.sql",
                 "20261212000001_record_source_id_key.sql",
                 "20261212000010_record_skos_concept_foundation.sql"):
        sql = (MIGRATIONS / name).read_text()
        assert "key_property" in sql, "the DDL moved — re-read the parser"
    # The pre-move declaration is still ON DISK (append-only history) and the
    # reader must NOT be reading it: this is the half that would silently revert
    # the key if the parser went back to one file.
    original = (MIGRATIONS / "20261012000001_record_event_stream.sql").read_text()
    assert "WHEN 'Object'  THEN 'name'" in original


def test_a_node_key_is_the_labels_contract_key():
    # #9881: `Object`/`Subject` key on the stable `id`; the name is a mutable
    # natural key, so it can no longer BE the key.
    assert _node("Subject", {"id": "acme", "name": "acme"}).key == "acme"
    assert _node("Point", {"id": "1a-1"}).key == "1a-1"
    assert _node("Source", {"id": "src_1", "url": "https://x"}).key == "src_1"
    assert _node("Event", {"id": "ev-1", "event_id": "ev-1"}).key == "ev-1"
    with pytest.raises(cp.UnprojectableRecord):
        _node("Point", {"id": None})


def test_the_key_property_is_projected_as_a_property_too():
    """`id`/`name`/`url` are PRIMARY properties, not only MERGE coordinates."""
    assert _node("Subject", {"id": "acme", "name": "acme"}).props["name"] == "acme"
    assert _node("Source", {"id": "src_1", "url": "https://x"}).props["url"] == "https://x"


def test_the_props_tail_keeps_its_verbatim_property_names():
    """Open-set properties ride the tail unmapped — `SET n += $props`'s half."""
    got = _node("Point", {"id": "p-1",
                          "props": {"someOpenSetKey": 7, "another_one": "x"}})
    assert got.props["someOpenSetKey"] == 7
    assert got.props["another_one"] == "x"


# ── 2b. the fold's ON CREATE defaults (#9634) ──────────────────────────────
#
# `public.subject.subject_kind` and `public.object.object_kind`/`title` are
# NULLABLE, and a record row can be silent about the discriminator: #9572 (open
# branch `fix/9572-discriminator-clobber`, unmerged) removes the fabricated
# default from every write door — correctly, because the record must not state a
# kind nobody named. The FOLD supplies one under `ON CREATE` regardless, and
# `_props_from_row` drops a NULL column, so without the defaults below a
# record-sourced rebuild materialised a `:Subject` with no `subjectKind` — a
# property ONTOLOGY §4.2 (Subject) / §4.3 (Object) lists as REQUIRED — while
# `rebuild_all` (journal replay, which runs the fold) wrote `'other'`. Live ≠
# record, for that property. ⚠️ On this tree the discriminator is still
# FABRICATED at every write door, so the table is the record→cache half that
# must land WITH or before #9572, not a fix for a live-reachable defect.
#
# ⚠️ `Source.sourceKind` is the SAME construction and is deliberately NOT here:
# the fold has two defaults for it (`"document"` from `_upsert_source`,
# `"agentSession"` for a `session:` ref from `_mint_source_stub`), so a NULL
# row cannot be resolved without the prefix rule — defaulting to `"document"`
# would fabricate the wrong kind on every session Source. #9710.


def test_a_record_row_silent_about_the_kind_gets_the_folds_own_default():
    """A NULL discriminator materializes the constant the FOLD would write.

    This is the measured residual of #9572: the record is silent (NULL column,
    no tail key), so the cache must fall back to the fold's own `ON CREATE`
    constant rather than materializing the node with the property MISSING.
    """
    subject = _node("Subject", {"id": "Probe", "name": "Probe",
                                "subject_kind": None})
    assert subject.props["subjectKind"] == "other", (
        "a record-sourced :Subject lost the discriminator the live fold writes"
    )
    obj = _node("Object", {"id": "acme", "name": "acme",
                           "object_kind": None, "title": None})
    assert obj.props["objectKind"] == "other"
    assert obj.props["title"] == ""


def test_the_source_discriminator_is_declared_excluded_not_guessed():
    """The label whose default is AMBIGUOUS stays out of the table — pinned.

    `_upsert_source` defaults `sourceKind` to `"document"`;
    `_mint_source_stub` defaults a `session:` ref to `"agentSession"` (its own
    docstring: minting those as `document` was the wart #5012 removed). A
    loader default of `"document"` in `FOLD_ON_CREATE_DEFAULTS` would therefore
    FABRICATE the wrong kind on every session Source — so a NULL `source_kind`
    row is NOT filled from the constants table; #9710 supplies it from the
    per-label row rule (`cache_projection._ON_CREATE_ROW_RULES`) using the
    `session:` prefix rule the stub mint uses. This test fails if a future
    editor "completes" the constants table by adding Source there, or if the
    prefix rule stops matching `_mint_source_stub`.
    """
    assert "Source" not in cp.FOLD_ON_CREATE_DEFAULTS, (
        "Source.sourceKind has two fold defaults ('document' / 'agentSession' "
        "for session: refs) — a single constant here fabricates a kind; it is "
        "derived by the #9710 row rule instead"
    )
    session_stub = _node(
        "Source", {"url": "session:abc", "source_kind": None,
                   "stub_completion": True})
    assert session_stub.props["sourceKind"] == "agentSession", (
        "a session stub completion whose record row is silent about "
        "sourceKind did not get the prefix rule's agentSession (#9710)"
    )
    session_creator = _node(
        "Source", {"url": "session:abc", "source_kind": None,
                   "stub_completion": False})
    assert session_creator.props["sourceKind"] == "document", (
        "a creator-arm session Source got the stub-mint prefix rule; "
        "`_upsert_source` defaults a silent kind to document (#9710)"
    )
    document_source = _node(
        "Source", {"url": "https://x.test/a", "source_kind": None,
                   "stub_completion": False})
    assert document_source.props["sourceKind"] == "document", (
        "a non-session Source whose record row is silent about sourceKind did "
        "not get the fold's document default (#9710)"
    )


def test_the_subject_null_case_is_fold_parity_and_the_param_carries_no_default():
    """Subject's null half is the FOLD's rule, exactly like Object's (#9572).

    The rationale for `FOLD_ON_CREATE_DEFAULTS` must not claim parity it does
    not have — nor a DECISION it no longer makes. Object's clauses coalesce, so
    null-as-silence is what the fold does there; since #9572 Subject's
    `ON CREATE` does the same (`s.subjectKind=coalesce($sk, 'other')`) with the
    parameter built as `ev.get("subject_kind")` — a NULL default. An ABSENT key
    and a PRESENT-and-null key therefore behave identically (both `'other'`), so
    the loader's `'other'` fill reproduces the fold instead of overriding it.

    The fabricated default is what this pin keeps out, and it is not cosmetic:
    with `ev.get("subject_kind", "other")` restored, "the caller named none"
    and "the caller named other" are the SAME value at the `ON MATCH` arm
    (`coalesce($sk, s.subjectKind)`), so a bare re-create clobbers a stored
    `team` — the #9572 defect itself.

    Source-parsed like the sibling pin, so the claim reds here if the fold
    changes shape or the declaration drifts back to the discharged residual.
    """
    fold = _fold_source()
    # Object: null-as-silence IS the fold's rule (both clauses coalesce).
    assert re.search(r"o\.objectKind=coalesce\(\$ok, 'other'\)", fold)
    assert re.search(r"o\.title=coalesce\(\$title, ''\)", fold)
    # Subject: the same rule ON CREATE (#9572).
    # ⚠️ Truncate on `ON MATCH SET`, NOT `ON MATCH`: the #9572 comment block sits
    # between `s.name=$name` and the clause it explains and contains the words
    # "ON MATCH as", which cut this slice 90 characters in and made the guards
    # below inspect a comment. `_fold_source()` removes that class of trap too.
    create = fold[fold.index("ON CREATE SET s.id=$id, s.name=$name"):]
    create = create[:create.index("ON MATCH SET")]
    assert re.search(r"s\.subjectKind=coalesce\(\$sk, 'other'\)", create), (
        "the Subject `ON CREATE` clause no longer supplies the fold's own "
        "'other' fallback — re-derive FOLD_ON_CREATE_DEFAULTS from the fold"
    )
    assert not re.search(r"s\.subjectKind=\$sk", create), (
        "the Subject `ON CREATE` clause went back to writing `$sk` bare, which "
        "REMOVES the property on a present-null key (#7936) and re-opens the "
        "absent-vs-present-null split this pin discharged"
    )
    # The parameter must stay NULL-defaulted. A fabricated default here is what
    # makes a caller value and an absent one the same value (#9572).
    assert re.search(r'"sk":\s*ev\.get\("subject_kind"\)', fold), (
        "the Subject parameter is not NULL-defaulted any more — a bare "
        "re-create must send NULL, never a kind the caller did not name"
    )
    assert not re.search(r'"sk":\s*ev\.get\("subject_kind",', fold), (
        "the Subject parameter regained a fabricated default — at "
        "`coalesce($sk, s.subjectKind)` it is indistinguishable from a caller "
        "naming that kind, so a bare re-create clobbers a stored kind (#9572)"
    )
    # ON MATCH must PRESERVE what is stored: the invariant the fix protects.
    assert re.search(
        r"s\.subjectKind=coalesce\(\$sk, s\.subjectKind\)", fold), (
        "the Subject `ON MATCH` arm no longer preserves a stored kind"
    )
    # And the declaration says PARITY where an editor of the table reads it,
    # with the discharged residual recorded rather than left standing.
    src = (REPO_ROOT / "tortoise" / "cache_projection.py").read_text()
    assert re.search(r"THE SUBJECT HALF IS PARITY TOO \(#9572\)", src), (
        "FOLD_ON_CREATE_DEFAULTS lost the note declaring that Subject's null "
        "half is fold parity (#9572) — the table would read as a loader "
        "decision it no longer is"
    )
    assert not re.search(r"RESIDUAL — the Subject clause does NOT coalesce", src), (
        "FOLD_ON_CREATE_DEFAULTS still claims the pre-#9572 residual: the fold "
        "COALESCES on Subject now, so that note is stale in the direction that "
        "reads as a decision the loader makes"
    )


def test_a_named_kind_and_a_tail_kind_are_never_overwritten_by_the_default():
    """The default is a FALLBACK, not a write — a named kind wins, wherever it rode."""
    named = _node("Subject", {"id": "Probe", "name": "Probe",
                             "subject_kind": "team"})
    assert named.props["subjectKind"] == "team"
    # A tail value outranks the fallback. ⚠️ The FOLD does not read a tail
    # `subjectKind` (it is in `_SUBJECT_HANDLED`, so `_persist_extra_props` skips
    # it), so this ordering is the LOADER's contract, not a parity claim: the
    # loader must never replace something the record said with a fallback.
    from_tail = _node("Subject", {"id": "Probe", "name": "Probe",
                                  "subject_kind": None,
                                  "props": {"subjectKind": "role"}})
    assert from_tail.props["subjectKind"] == "role"
    # A tail NULL takes the fallback too — and since #9572 that IS fold parity:
    # `s.subjectKind=coalesce($sk, 'other')` with `$sk` NULL-defaulted makes a
    # present-null key and an absent column behave identically, so the record's
    # silence means the same thing on both sides of the cache. Declared at
    # `cache_projection.FOLD_ON_CREATE_DEFAULTS`, and pinned by
    # `test_the_subject_null_case_is_fold_parity_and_the_param_carries_no_default`.
    null_tail = _node("Subject", {"id": "Probe", "name": "Probe",
                                  "subject_kind": None,
                                  "props": {"subjectKind": None}})
    assert null_tail.props["subjectKind"] == "other"
    named_obj = _node("Object", {"id": "acme", "name": "acme",
                                 "object_kind": "org", "title": "Acme"})
    assert (named_obj.props["objectKind"], named_obj.props["title"]) == (
        "org", "Acme")


def test_the_declared_fold_defaults_are_the_folds_own_constants():
    """PIN the declaration against the fold's clauses, so drift reds HERE.

    A second declaration is only safe when something fails if it goes stale.
    `FOLD_ON_CREATE_DEFAULTS` restates constants the fold owns
    (`_upsert_subject`'s `coalesce($sk, 'other')` fallback and the
    `subjectKind` parameter that feeds it, `_upsert_object`'s two `coalesce`
    fallbacks, and #9721's `_upsert_event` `props` dict); if the fold changes
    one, this test reds with the constant named, rather than silently
    re-opening the live ≠ record gap.

    Source-parsed on purpose: the alternative is a live graph, and a pin that
    only runs where an engine is reachable cannot guard the ordinary lane. It
    reads `_fold_source()` (comments stripped) because the fold's comment blocks
    quote the clause shapes, so a comment would otherwise satisfy a pattern. The
    live half of the same claim is
    `tests/test_cache_projection_live.py::test_a_record_sourced_node_carries_the_discriminator_the_fold_supplies`.

    ⚠️ SCOPE, stated so the pin is not read as more than it is: it checks the
    clauses it NAMES — it is not a discovery sweep, so a fold constant nobody
    listed here is invisible to it (the exclusion list in
    `FOLD_ON_CREATE_DEFAULTS` is hand-maintained; #9710 carries the known
    members). Each pattern targets the `ON CREATE SET` node property, not a
    bare params entry, because a params default that the clause stops APPLYING
    would leave this table fabricating a default. ⚠️ `:Event` is the one label
    whose clause is a `$props` MAP rather than a per-property `SET` item, so its
    patterns target the dict entry AND the `e += $props` write that applies it —
    a map entry nobody writes is the same stale default, one indirection over
    (#9721).
    """
    fold = _fold_source()
    antecedents = {
        # both halves: the `ON CREATE SET` write AND the parameter that feeds it
        # (#9572 — the write COALESCEs and the parameter is NULL-defaulted, so a
        # bare re-create sends no kind and `ON MATCH` preserves the stored one)
        ("Subject", "subjectKind"): (
            r"s\.subjectKind=coalesce\(\$sk, 'other'\)",
            r'"sk":\s*ev\.get\("subject_kind"\)',
        ),
        ("Object", "objectKind"): (
            r"o\.objectKind=coalesce\(\$ok, 'other'\)",
        ),
        ("Object", "title"): (
            r"o\.title=coalesce\(\$title, ''\)",
        ),
        # #9721: `_upsert_event`'s §4.5-REQUIRED `eventKind`, written
        # UNCONDITIONALLY by `e += $props` on both arms — so the entry is a
        # create-time default. ⛔ THE OTHER SIX ENTRIES OF THAT `props` MAP ARE
        # NOT DECLARED and are pinned ABSENT below: `:Event` has other writers
        # that never set them, so a NULL column cannot decide which writer made
        # the row (#15940).
        # ⛔ `_or_absent(...)`, not `inner.get(..., "")` (#15937 review cycle 2,
        # finding 1): a PRODUCER THAT SENDS `eventKind: null` must write the same
        # value as one that omits the key, or the record (where both land as
        # NULL) cannot decide the name — the #9572/#7936 rule this table lives
        # by. ⛔ And not a bare `or` either (cycle 9, P3-2): `""` is falsy, so
        # `value or default` would coerce an explicit EMPTY enum value.
        # ⚠️ #16465 hoisted `inner.get("eventKind")` into the local
        # `_event_kind = inner.get("eventKind")` (no default — the same value),
        # so the pin matches the hoisted spelling; the SEMANTICS it guards
        # (`_or_absent`, not `inner.get(..., "")`) are unchanged.
        ("Event", "eventKind"): (
            r'"eventKind":\s*_or_absent\(_event_kind,\s*""\)',),
    }
    declared = {
        (label, prop): value
        for label, props in cp.FOLD_ON_CREATE_DEFAULTS.items()
        for prop, value in props.items()
    }
    assert set(declared) == set(antecedents), (
        "the declared fold defaults and the pinned fold clauses disagree — a "
        f"default was added or removed: declared-only "
        f"{sorted(set(declared) - set(antecedents))}, pinned-only "
        f"{sorted(set(antecedents) - set(declared))}"
    )
    for key, patterns in antecedents.items():
        for pattern in patterns:
            assert re.search(pattern, fold), (
                f"the fold clause that supplies {key[0]}.{key[1]}'s default is "
                f"gone or changed (/{pattern}/ not found in "
                "projection/entities.py) — re-derive FOLD_ON_CREATE_DEFAULTS "
                "from the fold, do not guess. A NEW constant the fold owns is "
                "the same finding: this table is the record→cache side of it."
            )
    # A constant with a SECOND home drifts silently: `_mint_subject_stub`
    # (`projection/edges.py`) writes the same `subjectKind='other'` literal for a
    # stub-minted Subject, so a change there would red nothing above.
    edges = (REPO_ROOT / "tortoise" / "projection" / "edges.py").read_text()
    assert re.search(r"s\.subjectKind='other'", edges), (
        "`_mint_subject_stub` in projection/edges.py no longer writes the same "
        "`subjectKind='other'` literal this table transcribes for Subject — the "
        "stub-minted half of the constant drifted. Re-derive, do not guess."
    )
    # The Object twin's SECOND home is RETIRED, and asserting the literal is
    # GONE is the pin that keeps it retired. `_event_plain_merge` used to write
    # `o.objectKind='other'` for the stub Object an event's mechanism link
    # minted; #3590 D1/D9 removed that mint (an `EventRecorded`'s `object` is a
    # MENTION: it resolves to a live holder or drops its link and mints
    # nothing), so the fold has exactly ONE home for this constant now — the
    # `ON CREATE SET … coalesce($ok, 'other')` clause pinned above. The
    # Subject twin survives (`_mint_subject_stub`, asserted just above, the
    # recorded bounded exception) — which is why this half is asserted in the
    # NEGATIVE: a lane that re-adds an Object stub mint must come here and
    # re-derive the table, instead of silently re-opening the two-home drift
    # this pin exists to catch.
    assert not re.search(r"o\.objectKind='other'", fold), (
        "`o.objectKind='other'` is back in the fold source — that literal "
        "belonged to the fold-side Object name-stub mint #3590 D1 retired. If "
        "a stub mint is genuinely returning, re-derive "
        "FOLD_ON_CREATE_DEFAULTS and this pin together."
    )
    # The values the patterns above force, asserted so the table cannot drift
    # while the patterns still match (they pin the CONSTRUCTION, not the literal).
    assert declared[("Subject", "subjectKind")] == "other"
    assert declared[("Object", "objectKind")] == "other"
    assert declared[("Object", "title")] == ""
    assert declared[("Event", "eventKind")] == ""
    # ⛔ `:Event` is the one label whose create clause is a `$props` MAP, so the
    # dict entry above is only a DEFAULT because a clause applies the whole map
    # unconditionally. BOTH arms of `_upsert_event` must still do it, and the
    # guarded arm has TWO such statements — the candidate MERGE and the
    # guard-rejected SUFFIX MERGE — so a `re.search` here would let a mutation
    # that drops the second one stay green (#15937 review finding 2: the suffix
    # statement is *"the only statement that carries them on a first write"*).
    assert re.search(r'"ON CREATE SET e \+= \$(?:create_)?props, "', fold), (
        "`_event_plain_merge` no longer writes the Event `$props`/`$create_props` map "
        "unconditionally on create — every Event default in "
        "FOLD_ON_CREATE_DEFAULTS claims a value that clause supplies")
    guarded = re.findall(r'"MERGE \(e:Event \{id: \$eid\}\) ON CREATE SET '
                         r'e \+= \$props"', fold)
    assert len(guarded) == 2, (
        "`_event_guarded_merge` must write the Event `$props` map on create in "
        f"BOTH of its MERGEs (candidate + guard-rejected suffix); found "
        f"{len(guarded)}")
    # ⛔ AND THE TWO KEYS THAT ARE DELIBERATELY ABSENT (#9721). `endedAt` /
    # `parentEvent` are read with NO default, so they ride the map as Cypher
    # `null` — which `SET e += $props` REMOVES. They are therefore already at
    # parity on a silent row, and a table entry here would FABRICATE a property
    # the live fold leaves absent. Asserted in the negative so an editor who
    # "completes" the row reds instead, with the reason attached.
    for absent in ("endedAt", "parentEvent"):
        assert ("Event", absent) not in declared, (
            f"FOLD_ON_CREATE_DEFAULTS declares `Event.{absent}`, but the fold "
            "reads it with NO default (`inner.get(...)`), so `SET e += $props` "
            "REMOVES it: the live node has no such property and this table "
            "would fabricate one (#9721)")
        # ⛔ THE TRAILING COMMA IS THE WHOLE PIN (#15937 review cycle 6, P3-1).
        # Without it the pattern also matches `inner.get("endedAt") or ""` — the
        # HOUSE STYLE six lines above in the same dict — so a fallback would be
        # added while this pin stayed green. Verified by execution: the comma
        # keeps the shipped form matching and reds both `or <default>` and
        # `inner.get(k, <default>)`. The cost is that a no-op `or None` also
        # reds, which is the safe direction — the message says re-derive.
        assert re.search(rf'"{absent}":\s*inner\.get\("{absent}"\),', fold), (
            f"the fold no longer emits `{absent}` as a DEFAULT-FREE entry — if "
            "it grew a fallback, the table must grow the matching default and "
            "this negative pin must move (#9721)")
    # ⛔ THE FIVE THE FOLD WRITES AND THIS TABLE MAY NOT (#15940 / #15937 review
    # finding 1). Each is a `props` default of `_upsert_event`, and each is left
    # BARE by another `:Event` writer (the session capture, the corpus
    # `DocumentCreated`), so a NULL column cannot decide which writer produced
    # the row. Declaring them would put the value on a node the LIVE writer left
    # bare — a warm/cold disagreement — so the pin is NEGATIVE and carries the
    # repair's address. Making one of them decidable (a write-side change that
    # gives every writer the same create-time props) is what moves this pin.
    for undecidable in ("subject", "object", "startedAt", "participants",
                        "format"):
        assert ("Event", undecidable) not in declared, (
            f"FOLD_ON_CREATE_DEFAULTS declares `Event.{undecidable}`, but a NULL "
            "column cannot tell `_upsert_event` apart from the session capture / "
            "corpus writers, which leave the name BARE — filling it would "
            "fabricate on their nodes and make a record-sourced read disagree "
            "with a cache read of the same id (#15940)")
        assert re.search(
            rf'"{undecidable}":\s*_or_absent\(inner\.get\("{undecidable}"\)',
            fold), (
            f"the fold no longer reads `{undecidable}` from the payload through "
            "`_or_absent` — re-derive the residual (#15940) before moving this "
            "pin")
    # ⛔ `classificationLevel` IS DECIDABLE since the fold's `_or_absent` sweep, and it
    # is held out for a DIFFERENT reason than the five above (#15937 review
    # cycle 6, P3-2 — this pin used to share their message and so stated the
    # opposite of the declaration block): every record-producing writer supplies
    # `'internal'` (`_session_event_write`, both corpus arms, `session_indexer`),
    # so a NULL column names the fold's own default. It stays undeclared because
    # a table that declares ONE name of a set whose siblings still fabricate is a
    # rule an editor cannot re-derive from — the honest unit is the fold's whole
    # `props` map, once every name in it is decidable (#15940).
    assert ("Event", "classificationLevel") not in declared, (
        "FOLD_ON_CREATE_DEFAULTS declares `Event.classificationLevel` ahead of "
        "the rest of the residual — it IS decidable, so re-opening this pin is a "
        "legitimate change, but it belongs with the five still-undecidable "
        "names, not before them (#15940)")
    assert re.search(
        r'"classificationLevel":\s*_or_absent\(\s*\n?\s*inner\.get\('
        r'"classificationLevel"', fold), (
        "the fold no longer reads `classificationLevel` from the payload "
        "through `_or_absent` — re-derive the residual (#15940) before moving "
        "this pin")
    # ⛔ AND EVERY `:Event` WRITER MUST STILL SUPPLY `eventKind`, or the one
    # declared name stops being decidable: a writer that omitted it would make a
    # NULL column mean "absent on the live node" instead of "the fold wrote ''".
    # ⛔ EVERY writer the declaration block tabulates, not the two that happened
    # to spell one literal (#15937 review cycle 2, finding 2: the corpus entry and
    # both `hosted_api` sites were uncovered, so deleting one stayed green).
    for writer_file, pattern in (
            # `sdk._session_event_write`
            ("sdk.py", r'"name":\s*metadata\.get\("summary", name\),\s*\n'
                       r'\s*"eventKind":\s*"AgentSession"'),
            # the corpus `DocumentCreated` props dict
            ("sdk.py", r'"eventKind":\s*"DocumentCreated"'),
            # `session_indexer`'s props dict
            ("session_indexer.py", r'"eventKind":\s*"AgentSession"'),
            # `hosted_api`'s two `:Event` SET clauses
            ("hosted_api.py", r"e\.eventKind='AgentSession'"),
            ("hosted_api.py", r"e\.eventKind=\$ek"),
    ):
        src = (REPO_ROOT / "tortoise" / writer_file).read_text()
        assert re.search(pattern, src), (
            f"{writer_file} no longer supplies an `eventKind` the fold did not "
            "write — then `event_kind IS NULL` no longer means 'the fold wrote "
            "its own default', and FOLD_ON_CREATE_DEFAULTS['Event'] must not "
            "declare it (#9721)")
    # ⛔ AND NO DECLARED DEFAULT MAY BE MUTABLE (#9721 review finding 1/3). The
    # table is held once and applied to every node built from a row, so a mutable
    # value would be shared BY IDENTITY between nodes; nothing deep-copies it, and
    # the copy rule was withdrawn with `participants` when that name turned out
    # not to be decidable. A label that ever needs one owes the copy rule, the
    # test and the declaration together.
    for key, value in declared.items():
        assert isinstance(value, (str, int, float, bool, tuple,
                                  type(None), frozenset)), (
            f"{key[0]}.{key[1]} is MUTABLE ({type(value).__name__}) — the table's "
            "value is shared by every node built from a row, so a list/dict here "
            "is one object two nodes can mutate (#9721)")


def test_the_folds_silence_helper_treats_ONLY_none_as_silence():
    """`_or_absent` — `None` is silence, `""` is a STATED value (#9721 cycle 9).

    Two over-corrections were measured on `_upsert_event`'s `props` map, in
    OPPOSITE directions, and this helper is the one shape that satisfies both:

    * `inner.get(k, default)` fires on an ABSENT key only, so an explicit `null`
      put `None` in the map and `SET e += $props` REMOVED the property — one
      record shape (NULL column) built two different live nodes (#15937 cycle 2);
    * `value or default` fixes that but coerces an explicit **empty**
      `classificationLevel`/`format` to `'internal'`/`'jsonl'` while the record
      stores `''` — a stated value, so a warm/cold divergence one shape over
      (#15937 cycle 9, P3-2).

    Pinned on the helper's own contract rather than through the fold, so the
    invariant survives any re-spelling of the dict.
    """
    from tortoise.projection.entities import _or_absent

    assert _or_absent(None, "") == "", "an absent/null key must take the default"
    assert _or_absent(None, "internal") == "internal"
    assert _or_absent(None, []) == []
    assert _or_absent("", "internal") == "", (
        "an EXPLICIT empty value was coerced to the default — the record stores "
        "a stated `''` and would then disagree with the live node")
    # ⛔ A FALSY NON-`None` VALUE, which is the row that actually discriminates:
    # every plausible implementation returns `""` for `_or_absent("", "")`, so
    # that row could not tell the shipped rule from either over-correction
    # (#15937 review cycle 12, F2). `0` reds under `return default` AND under
    # `value or default`, and passes only for `None`-is-silence.
    assert _or_absent(0, "") == 0
    assert _or_absent("public", "internal") == "public"
    # Mutable defaults are not echoed back by identity: a caller-supplied list
    # must win over the default, and the default must not be mutated in place.
    supplied = ["alice"]
    assert _or_absent(supplied, []) is supplied


def test_a_record_sourced_event_carries_the_one_name_the_record_can_decide():
    """LIVE ≠ RECORD closed for `:Event`'s `eventKind` — and ONLY that (#9721).

    `_upsert_event` builds a `props` dict of DEFAULTS and writes ALL of it with
    `e += $props`, so the LIVE node of a fold-created event carries seven
    properties a record row can be silent about. Only ONE of them is decidable
    from the row: `eventKind` is ONTOLOGY §4.5-REQUIRED, every `:Event` writer
    supplies it, and `''` is written by the fold alone — so `event_kind IS NULL`
    means "the fold's own default" and the fill reproduces the fold.

    The other six — five for the writer-class reason and `classificationLevel`
    sequenced behind them — are asserted ABSENT (the declaration pin above) and
    their
    consequence is measured HERE: a row shaped like another writer's node gets
    NOTHING added, because the record cannot tell it apart from a fold node. That
    is the honest outcome — the alternative is a property on a node the live
    writer left bare (#15940).
    """
    event_row = {
        "id": "e-2", "event_id": "e-2", "event_status": "completed",
        "name": "probe", "props": {},
    }
    # The fold's ONE declared default, on the record side.
    silent = _node("Event", dict(event_row))
    assert silent.props["eventKind"] == "", (
        "a record-sourced :Event lost the ONTOLOGY §4.5-REQUIRED `eventKind` "
        "the fold writes as `''` when a producer omits it")
    # ⛔ AND NOTHING ELSE IS INVENTED on the same row — the six undeclared
    # names stay absent, exactly as the session capture's live node has them.
    for undecidable in ("subject", "object", "startedAt", "participants",
                        "classificationLevel", "format"):
        assert undecidable not in silent.props, (
            f"a record-sourced :Event gained `{undecidable}`, which the record "
            "cannot decide belongs there — the live session/corpus node has no "
            f"such property, so a cold read would disagree with a warm one "
            "(#15940)")
    # `id` was in the issue's list and is NOT lost: #15734 made it the Event's
    # contract key AND a NOT-NULL column, so the row always carries it.
    assert silent.props["id"] == silent.props["eventId"] == "e-2"
    # The DEFAULT-FREE pair stays absent, exactly as the fold leaves it.
    assert "endedAt" not in silent.props and "parentEvent" not in silent.props

    # A row that CARRIES a kind keeps its own value — the default is a FALLBACK.
    carried = _node("Event", dict(event_row, event_kind="meeting"))
    assert carried.props["eventKind"] == "meeting"


#: The fold's OWN table, derived from the label its defaults are keyed by — never a
#: hand-restated member list, so a new fold default cannot leave this arm short.
_FOLD_LABEL_TABLES = (("Subject", "subject"), ("Object", "object"),
                      ("Event", "event"))

#: The tables whose column lists are the universe for the property-space arm: the
#: four an entity/node row is built from, NOT the whole `table_columns()` answer
#: (a count restated here would rot as tables are added). Measured: no column in
#: ANY table it answers carries an uppercase character, so the camel-case arm is
#: equivalent over the full set; the own-table arm below is what keeps the check
#: exact.
_FOLD_COLUMN_SPACE_TABLES = ("subject", "object", "event", "source")


def _snake(prop: str) -> str:
    """`subjectKind` → `subject_kind`: the record's spelling of a property name."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", prop).lower()


def test_the_fold_defaults_keys_are_property_space_and_their_columns_exist():
    """The value-filling class does NOT widen the field set — measured in columns.

    CARRIED HERE by `#13439` out of `tests/test_10000_cache_projection_doc_pin.py`
    (its `test_the_value_filling_class_is_proved_in_COLUMN_space_and_the_proof_is_measured`),
    whose doc-reading arms are gone: the epic artifact
    `docs/epics/2026-10-10-7879-postgres-record/06-cache-projection.md` is the
    **target**, not this test's subject, so re-wording it must not red the suite.
    THESE arms are not doc text and could not be retired with it — they measure
    `cache_projection` against the record's own column lists, so any diff to this
    module or to the fold's declarations selects `core` and runs them.

    The distinction they keep: `FOLD_ON_CREATE_DEFAULTS` is keyed in PROPERTY
    space (`subjectKind` — what the node carries) while `projected_columns`
    answers in COLUMN space (`subject_kind` — what the record row carries). The
    value-filling class is safe only because the fold supplies a VALUE for a
    field the record already HAS; a key whose snake spelling is not a column of
    the fold's OWN table is a field-set WIDENING (`#10394` review P3, the
    conflation `#17.2` point 3 relies on) and must be re-derived, not absorbed.

    MUTATION (proved non-vacuous, both arms measured on a scratch copy):
    `projected_columns('object')` dropping `object_kind` REDs this test on the
    own-table arm while `test_the_declared_fold_defaults_are_the_folds_own_constants`
    (which pins the fold's CLAUSES against the declared table, not the columns)
    stays GREEN — the antecedent pin names the fold's CLAUSES, so a column-side
    drift does not reach it; and adding `"widgetKind"` to
    `FOLD_ON_CREATE_DEFAULTS["Object"]` REDs this test on the own-table arm AND
    that antecedent pin, because a new fold default is the one edit both are built
    to see.

    ⛔ NO UNIQUENESS CLAIM, in either direction. Measured on a scratch copy: the
    `object_kind` drop reds this test AND several other arms in this file while
    staying GREEN on the antecedent pin, and the `widgetKind` addition reds both
    named arms. So the antecedent pin's blindness to a column-side drift is the
    one asymmetry here, and "what only this arm sees" is simply not measured — it
    appeared in an earlier revision of this docstring and was false.
    """
    owned = dict(_FOLD_LABEL_TABLES)
    column_space = {table: set(cp.projected_columns(table))
                    for table in _FOLD_COLUMN_SPACE_TABLES}
    declared = {(label, prop)
                for label, defaults in cp.FOLD_ON_CREATE_DEFAULTS.items()
                for prop in defaults}
    assert declared, (
        "`FOLD_ON_CREATE_DEFAULTS` is empty — the value-filling class this arm "
        "measures does not exist any more. Re-derive the census before trusting it")
    unknown = sorted({label for label, _ in declared} - set(owned))
    assert not unknown, (
        f"`FOLD_ON_CREATE_DEFAULTS` carries label(s) {unknown} with no known fold "
        "table. Either the fold grew a label this arm does not map (add it here, "
        "deriving the table from the label) or a row was mis-keyed")

    # The CONTROL: a single-word key spells identically in both spaces, so with no
    # camel-case key left there is nothing for the property-space arm to check and
    # the arm would pass vacuously.
    camel = sorted(prop for _, prop in declared if _snake(prop) != prop)
    assert camel, (
        "no `FOLD_ON_CREATE_DEFAULTS` key is camel-case any more — the "
        "property/column namespace split this arm measures has collapsed. "
        "Re-derive the census (the module docstring's point 3) before trusting it")

    for label, prop in sorted(declared):
        table = owned[label]
        assert _snake(prop) in column_space[table], (
            f"`{label}.{prop}`'s snake spelling `{_snake(prop)}` is not in "
            f"`projected_columns({table!r})` — the fold's OWN table. Either the "
            "fold now supplies a VALUE for a field the record does not HAVE (a "
            "field-set WIDENING, a different class) or it is landing on another "
            "table. Re-derive the census before trusting the value-filling class")
        if _snake(prop) != prop:
            assert not any(prop in cols for cols in column_space.values()), (
                f"`{label}.{prop}` is BOTH a `FOLD_ON_CREATE_DEFAULTS` key "
                "(PROPERTY space) and a record COLUMN — the two namespaces have "
                "collapsed, so `projected_columns` is no longer the wrong space "
                "for the fold's keys. Re-derive the census")


# ── 3. one-way by construction ──────────────────────────────────────────────


def test_the_materializer_issues_no_cache_read():
    """No statement on this path may consult the cache to decide what to write.

    The projection builds its whole plan from the RECORD; the only read the
    plan contains is the endpoint `MATCH` inside a relation upsert, which
    resolves a record coordinate. A statement that RETURNed properties, or that
    read `:Meta`, would be the cache deciding — the defect §2.2 names.
    """
    view = _view()
    for stmt in cp.record_plan(view.nodes, view.relations):
        text = stmt.cypher
        assert ":Meta" not in text
        assert "RETURN" not in text, f"a read leaked into the plan: {text}"
        assert "MERGE" in text


def test_relation_endpoints_resolve_by_label_and_key_not_by_a_bare_id():
    """Interface E's rule, at the edge: a rebuilt edge binds by `(label, key)`.

    Since #9881 a `:Subject`'s contract key IS its `id` (the name became a
    mutable natural key), so the rebound edge binds `Subject{id: …}` — and the
    `relation` row's `tgt_key` holds that id, not the name. The rule this pins
    is unchanged: the binding is the label's DECLARED key column, never a bare
    `{id: $key}` guess (`#2489`/`#5086`); what moved is which column that is.
    """
    rel = cp.RecordRelation(
        rel_type="aboutSubject", src_label="Point", src_key="p-1",
        tgt_label="Subject", tgt_key="acme", idx=0, props={})
    compact = cp.relation_statement(rel).cypher.replace(" ", "")
    assert "tgt:Subject{id:$tgt_key}" in compact, compact
    assert "src:Point{id:$src_key}" in compact, compact


def test_relation_props_ride_the_edge_and_the_predicate_is_the_rel_type():
    rel = cp.RecordRelation(
        rel_type="IMPL", src_label="Point", src_key="op-1",
        tgt_label="Point", tgt_key="in-1", idx=2,
        props={"label": "addresses", "anchor": "extractedFrom"})
    stmt = cp.relation_statement(rel)
    assert "MERGE (src)-[r:IMPL {idx:$idx}]->(tgt)" in stmt.cypher
    assert stmt.params["idx"] == 2
    assert stmt.params["props"]["anchor"] == "extractedFrom"


# ── 4. rebuild == record, and idempotent ────────────────────────────────────


def test_rebuild_equals_record_no_extra_node_and_no_extra_field():
    """The rebuild's field set is EXACTLY the record VIEW's — never a superset of it.

    ⚠️ "The record VIEW's", not "the record's COLUMNS". ⛔ Comparing the plan
    against `projected_columns()` is the field-set/VALUE-and-SPELLING conflation
    §17.2 exists to forbid, and it manufactures a difference both ways: measured on
    this file's own `_view()` `:Object` row (`{"id","name","props":{}}`), the plan
    is `{id, name, objectKind, title}`, which against the 16 COLUMN names reports
    `objectKind` as "extra" — while `object_kind` IS a projected column; only the
    camelCase spelling differs. Against the record's projected PROPERTIES the same
    plan is a strict SUBSET (no extra, 12 of 16 missing), because `_props_from_row`
    SKIPS a column whose value is `None`. The ONE widening name is `status`, and it
    appears only when the row carries a supersession carrier: then the plan is
    `_view()`'s set + `{status}`, i.e. one property with no column at all. So the
    identity that holds is against `set(node.props)` — the VIEW — and `§17.2`
    states the same distinction by direction. The assertion below compares `written`
    against that set, which is the only comparison where both sides speak the same
    vocabulary.
    """
    view = _view()
    plan = cp.record_plan(view.nodes, view.relations)
    assert plan.node_keys() == {(n.label, n.key) for n in view.nodes}
    for node in view.nodes:
        stmt = next(
            s for s in plan.statements
            if s.cypher.startswith(f"MERGE (n:{node.label} ")
            and s.params["key"] == node.key
        )
        written = set(stmt.params["props"])
        if "embedding" in stmt.params:
            # The vector is written as its own clause, not in the props map.
            written.add("embedding")
        assert written == set(node.props), (
            f"{node.label}/{node.key}: the cache would carry "
            f"{sorted(set(node.props) - written)} less than the record and "
            f"{sorted(written - set(node.props))} beyond it"
        )


def test_projection_is_idempotent():
    view = _view()
    first = cp.record_plan(view.nodes, view.relations)
    second = cp.record_plan(view.nodes, view.relations)
    assert [(s.cypher, s.params) for s in first] == \
        [(s.cypher, s.params) for s in second]


def test_a_point_embedding_is_written_with_the_vertex_form():
    got = _node("Point", {"id": "p-1", "embedding": [0.5, 0.25]})
    stmt = cp.node_statement(got)
    assert "vecf32($embedding)" in stmt.cypher
    assert stmt.params["embedding"] == [0.5, 0.25]


def test_a_verbatim_embedding_is_written_verbatim():
    """`embedding_verbatim` is the caller-owned vector's storage FORM."""
    got = _node("Point", {"id": "p-1", "embedding": [0.5],
                          "embedding_verbatim": True})
    stmt = cp.node_statement(got)
    assert "vecf32" not in stmt.cypher
    assert stmt.params["embedding"] == [0.5]
    # ⛔ The marker is PRIMARY and must survive WITH the vector, not only without
    # it: a record-sourced rebuild that dropped it leaves a caller-owned float64
    # vector unmarked, and the next journaled re-emit narrows it through
    # `vecf32` (#5004 — the `live != rebuild` class this flag prevents).
    assert stmt.params["props"]["embedding_verbatim"] is True


def test_a_verbatim_marker_without_a_vector_is_still_written():
    """The no-vector half of the same PRIMARY field."""
    got = _node("Point", {"id": "p-2", "embedding_verbatim": True})
    stmt = cp.node_statement(got)
    assert stmt.params["props"]["embedding_verbatim"] is True


def test_the_projection_narrows_exactly_the_declared_stored_vector_props():
    """#8615 — WHICH properties ride `vecf32` is declared once, in `stored_form`.

    The record↔cache check (`tortoise/reconciliation.py`) narrows the truth side
    by that same declaration, so the two cannot disagree about the form the
    cache holds. A second, hand-copied list is how this drifts.
    """
    got = _node("Point", {"id": "p-1", "embedding": [0.5, 0.25]})
    stmt = cp.node_statement(got)
    narrowed = {prop for prop in cp.stored_vector_props()
                if f"vecf32(${prop})" in stmt.cypher}
    assert narrowed == set(cp.stored_vector_props())
    assert set(cp.stored_vector_props()) == {"embedding"}
    # each declared vector property rides as its OWN clause, never inside props
    for prop in cp.stored_vector_props():
        assert prop not in stmt.params["props"]


def test_a_verbatim_projection_narrows_no_declared_vector_prop():
    got = _node("Point", {"id": "p-1", "embedding": [0.5],
                          "embedding_verbatim": True})
    stmt = cp.node_statement(got)
    for prop in cp.stored_vector_props():
        assert f"vecf32(${prop})" not in stmt.cypher
        assert f"n.{prop} = ${prop}" in stmt.cypher



# ── 3c. #11747 — a vector only lands on a label the QUERY leg serves ────────


def test_an_unserved_record_label_cannot_be_given_a_vector():
    """`#11747` — `:Session` has no query path, so the vector must not be stored.

    ⛔ The door is real, and it is the RECORD's: `public.session` is the ONE table
    whose `chk_*_props_no_derived` refuses NOTHING (`NOT (props ?| ARRAY[]::text[])`,
    an empty array), and it has no `embedding` column — so a vector can reach this
    projection through the row's open-set `props` tail and nowhere else. Before
    this fix it landed on the node while `run_vector_query` refuses
    `entity_type='session'` before it builds a query: a vector paid for and
    unreadable, which is exactly what `#5090` DoD row 2 forbids.

    ⛔ Dropped in the row→property map, not only at the writer: `record_serve.read_node`
    answers from `node_from_row` by contract, so a view that kept the vector would make
    the record read advertise one the cache refuses.
    """
    node = _node("Session", {"props": {"embedding": [0.5, 0.25]}})
    assert "embedding" not in node.props
    # NOT SILENT: this module refuses to drop a name it cannot name.
    assert "embedding" in node.dropped_vectors
    assert "Session" in node.dropped_vectors["embedding"]
    stmt = cp.node_statement(node)
    assert "embedding" not in stmt.params
    assert "embedding" not in stmt.params["props"]
    assert "n.embedding" not in stmt.cypher
    assert dict(stmt.dropped_vectors) == dict(node.dropped_vectors), (
        "the statement must CARRY the view's drop log, not re-derive a second one")


def test_the_gate_is_what_removes_the_tail_vector_not_the_tail():
    """Non-vacuity: the SAME `props`-tail shape on a SERVED label keeps its vector.

    Without this, `test_an_unserved_record_label_cannot_be_given_a_vector` would still
    pass if the tail had simply stopped carrying the name — it would be measuring
    nothing. A record label the query leg DOES serve must keep the vector the tail
    delivered.
    """
    node = _node("Point", {"props": {"embedding": [0.5, 0.25]}})
    assert "embedding" in node.props
    assert node.dropped_vectors == {}
    assert "embedding" in cp.node_statement(node).params


def test_the_writer_refuses_a_directly_built_unserved_node():
    """The writer's own check, for a `RecordNode` that never went through `node_from_row`.

    `record_plan` is a public door: a caller may build the node itself, and the writer
    is the last place that can refuse. One declaration decides both
    (`UNSERVED_VECTOR_LABELS`), so they cannot disagree about which labels are refused.
    """
    node = cp.RecordNode(label="Session", key="s-1",
                         props={"id": "s-1", "embedding": [0.5, 0.25]})
    stmt = cp.node_statement(node)
    assert "embedding" not in stmt.params
    assert "n.embedding" not in stmt.cypher
    assert "embedding" in stmt.dropped_vectors


def test_the_unserved_vector_label_class_is_derived_from_the_query_vocabulary(monkeypatch):
    """Both directions, so neither side of the set can drift away unnoticed.

    * the DERIVED assertion pins the rule: the class is `NODE_TABLES` minus what
      `run_vector_query` serves, read from the set's **ONE owner**
      (`tortoise.vector_write.served_store_labels`, `#11641`) — not a list here,
      and not a second derivation of `tortoise.security` in this module;
    * the LITERAL pins today's answer, so a record label ADDED without a query
      path (which would otherwise silently inherit the storing behaviour) or a
      served label DROPPED reds and sends the reader to the one place that must
      agree, rather than being absorbed by a derivation nobody reads.

    ⛔ The DELEGATION arm is the one that can actually red on a divergence: this
    module used to compute its own copy of the set, and a per-label exception
    added to the OWNER (or a narrower restore bound reached through the
    vector-write seam) then left every assertion above green, because both sides
    read the SAME input. Moving the owner's answer is what tells a delegation
    from a copy (`#11747` review, finding 1).
    """
    from tortoise import vector_write as vw
    from tortoise.security import VALID_ENTITY_TYPES, entity_label
    from tortoise.vector_write import served_store_labels

    served = {entity_label(t) for t in VALID_ENTITY_TYPES}
    assert cp.served_vector_labels() == served_store_labels() == served
    assert frozenset(cp.NODE_TABLES) - served_store_labels() == cp.UNSERVED_VECTOR_LABELS
    assert sorted(cp.UNSERVED_VECTOR_LABELS) == ["Session"]

    # The delegation arm: move the OWNER's answer and the projection must follow.
    wider = frozenset(served | {"Batch"})
    monkeypatch.setattr(vw, "served_store_labels", lambda: wider)
    assert cp.served_vector_labels() == wider, (
        "the projection kept its own copy of the served set: the owner now says "
        f"{sorted(wider)} and this module still says "
        f"{sorted(cp.served_vector_labels())}")


@pytest.mark.parametrize("label", ["Point", "Event", "Source"])
def test_a_served_label_still_stores_its_vector(label):
    """The other direction: the gate must not MOVE the hole by over-narrowing.

    `Object`/`Subject` are absent from this list on purpose, and not because of
    this gate: their `embedding` is DERIVED (recomputed live from `name`, §2.6),
    which the schema's own `props` CHECK enforces, so a record-sourced rebuild
    carries none — a narrowing that predates `#11747`. This test pins that the
    three labels whose vector IS record authority keep storing it.
    """
    stmt = cp.node_statement(_node(label, {"embedding": [0.5, 0.25]}))
    assert "embedding" in stmt.params
    assert "n.embedding" in stmt.cypher
    assert stmt.dropped_vectors == {}


@pytest.mark.parametrize("seed", [
    {"embedding": [0.5, 0.25]},                      # the record's COLUMN door
    {"props": {"embedding": [0.5, 0.25]}},           # the open-set TAIL door
])
def test_the_vector_gate_withholds_nothing_on_a_served_label(seed):
    """Whatever a served label's row yields, the gate records no DROP.

    This is `UNSERVED_VECTOR_LABELS` membership read through the writer: a served
    label may still project nothing (a DERIVED column, or a tail name the schema
    refuses) for reasons that are not this gate's, but it must never be recorded
    in `dropped_vectors` — that map means *"the label is unserved"*.
    """
    for label in sorted(set(cp.NODE_TABLES) - cp.UNSERVED_VECTOR_LABELS):
        try:
            stmt = cp.node_statement(_node(label, seed))
        except cp.CacheProjectionError as e:
            # ⛔ ANOTHER OWNER's refusal, not this gate's: for `Object`/`Subject` the
            # schema refuses `embedding` as a `props` KEY (the value is DERIVED from
            # `name`, §2.6), and `_props_from_row` refuses the row rather than
            # dropping the name. Asserted as that refusal, so a bare `continue`
            # cannot turn this test vacuous.
            assert "schema's own CHECK" in str(e), e
            continue
        assert stmt.dropped_vectors == {}, (
            f"{label} is served by run_vector_query — nothing may be withheld for it")


def test_a_DROPPED_vector_does_not_leave_the_verbatim_marker_behind():
    """`#11747` review, finding 6b — a marker must not outlive the value it describes.

    `embedding_verbatim: true` is a PRIMARY claim about the STORAGE FORM of the
    vector. A `:Session` whose tail carried BOTH the vector and the marker used to
    store the marker and no vector — measured
    ``params['props'] == {'id':…, 'turn_count':…, 'embedding_verbatim': True}``
    with no ``embedding`` clause and no ``n.embedding``: a property asserting a
    storage form for a value the same statement withheld.

    ⚠️ Non-vacuity in BOTH directions: a node that never had a vector keeps the
    marker exactly as before (that behaviour is deliberate — a record-sourced
    cache must not be POORER than the record).
    """
    from tortoise.stored_form import VERBATIM_MARKER

    unserved = sorted(cp.UNSERVED_VECTOR_LABELS)
    assert unserved, "no unserved label to measure — the pin below would be vacuous"
    for label in unserved:
        node = _node(label, {"props": {"embedding": [0.5, 0.25],
                                      VERBATIM_MARKER: True}})
        assert "embedding" in node.dropped_vectors, (label, node.dropped_vectors)
        stmt = cp.node_statement(node)
        assert VERBATIM_MARKER not in stmt.params["props"], (
            f"{label}: the marker survived the vector it describes — "
            f"{stmt.params['props']}")
    # The unchanged half: a marker with no vector to describe is still carried.
    marker_only = _node("Point", {"props": {VERBATIM_MARKER: True}})
    assert cp.node_statement(marker_only).params["props"][VERBATIM_MARKER] is True


def test_the_PLAN_reports_the_vectors_it_refuses():
    """`#11747` review, finding 1 — the drop is NAMEABLE on the plan, not only per statement.

    `Statement.dropped_vectors` had no reader in production, so a
    `rebuild_from_record` over a tenant whose session rows carry a vector DELETED
    those vectors and printed a clean, complete projection with no mention of it.
    The plan is where the writer's own statement sits beside the node it was built
    from, so it is where the drop becomes a count a caller can report.

    ⛔ Read off the STATEMENTS: `node_statement` can refuse a directly-built
    `RecordNode` that never went through `node_from_row`, and a node-side read
    would miss exactly that case.
    """
    from_server = _node("Session", {"props": {"embedding": [0.5, 0.25]}})
    built_directly = cp.RecordNode(
        label="Session", key="s-direct",
        props={"id": "s-direct", "embedding": [0.5, 0.25]})
    clean = _node("Point", {"embedding": [0.5, 0.25]})

    plan = cp.record_plan([from_server, built_directly, clean])
    assert plan.dropped_vectors() == {"Session": 2}, (
        "both doors must be counted: "
        f"{plan.dropped_vectors()}")
    # And a plan that withholds nothing says so.
    assert cp.record_plan([clean]).dropped_vectors() == {}
    # The report carries it where an operator reads the run's result.
    #
    # ⚠️ `ProjectionReport` is CALLER-FILLABLE: nothing in the tree constructs
    # one on a run path, so these three assertions pin the RENDERER's shape, not
    # a wired surface (`#11747` review, finding 3). Where the drop is actually
    # wired is pinned ELSEWHERE, and the two halves are different tests:
    #   * the report keys → `RestoreOutcome` parse —
    #     `test_9556_record_restore_verb.py::test_the_report_carries_the_drop_from_the_projection_to_the_outcome`
    #     (a STUB projection, so that pin is about the WIRING, not the run);
    #   * the run itself — `test_cache_projection_live.py`:
    #     `test_a_REFUSED_rebuild_does_not_LOG_a_drop_it_never_made` asserts a real
    #     `rebuild_from_record` reports `dropped_vectors == 1`.
    # ⛔ The earlier version of this note cited
    # `test_the_human_line_names_the_DROPPED_vectors_and_denies_the_re_run` as
    # driving "the real `rebuild_from_record` path": it hand-constructs a
    # `RestoreOutcome` and never calls `rebuild_from_record`, so a lane that
    # rewrote the wiring would find that citation green (`#11747` round-4 review,
    # finding F1).
    report = cp.ProjectionReport(nodes_written=3, dropped_vectors=2,
                                 dropped_vector_labels=("Session",))
    assert "2 vector(s) DROPPED" in report.render(), report.render()
    assert "Session" in report.render(), report.render()
    assert "DROPPED" not in cp.ProjectionReport(nodes_written=3).render(), (
        "a projection that withheld nothing must not print a drop clause")


# ── 3d. #12015 — a vector may not land on a RELATIONSHIP (no label at all) ───


def _relation_row(**over):
    row = {"rel_type": "IMPL", "src_label": "Point", "src_key": "op-1",
           "tgt_label": "Point", "tgt_key": "in-1", "idx": 0, "props": {}}
    row.update(over)
    return row


def test_a_relation_row_may_not_store_a_vector():
    """`#12015` — the edge's `props` bag is an OPEN set and `embedding` is legal in it.

    `public.relation`'s own CHECK (`chk_relation_props_no_derived`) refuses only the
    four EP names, so a relation row carrying a vector reached `SET r += $props` and
    stored it on the EDGE: **no label, nothing `run_vector_query` can reach** (`#5090`
    DoD row 2, and `#11641`'s words for the same defect at the DR door).

    The drop happens in the row→view map the RECORD READ answers from, so a view
    cannot advertise bytes the writer refuses — the placement `#11747` chose for the
    node rule, for the same reason.
    """
    rel = cp.relation_from_row(_relation_row(
        props={"label": "addresses", "embedding": [0.5, 0.25]}))
    assert "embedding" not in rel.props, rel.props
    assert rel.props["label"] == "addresses", (
        "only the vector is withheld — the edge's other open-set props ride it")
    assert "embedding" in rel.dropped_vectors, rel.dropped_vectors
    assert "<relationship:IMPL>" in rel.dropped_vectors["embedding"]
    stmt = cp.relation_statement(rel)
    assert "embedding" not in stmt.params["props"], (
        "the vector rides the `props` BAG on an edge (one param), not a top-level "
        f"param — so the bag is what must be checked: {stmt.params}")
    assert dict(stmt.dropped_vectors) == dict(rel.dropped_vectors), (
        "the writer must not report a different drop from the view it was built from")

    # The control: an edge with ordinary props is untouched, and reports nothing.
    clean = cp.relation_from_row(_relation_row(props={"anchor": "extractedFrom"}))
    assert clean.dropped_vectors == {}, clean.dropped_vectors
    assert cp.relation_statement(clean).params["props"] == {
        "anchor": "extractedFrom"}


def test_the_EDGE_writer_refuses_a_directly_built_relation():
    """The edge writer's OWN check — `record_plan` is public, so a caller may hand it one.

    ⛔ WHAT THIS PINS, stated plainly (`#11747` round-3 review, finding 4b's lesson):
    `relation_statement`'s check and nothing else. The `RecordRelation` is built HERE,
    so `relation_from_row`'s drop never runs — deleting the writer's loop reds this
    test, while the row-door drop is pinned by the test above (which asserts on the
    VIEW's props/dropped_vectors). Two doors, two attributable pins.
    """
    stmt = cp.relation_statement(cp.RecordRelation(
        rel_type="IMPL", src_label="Point", src_key="a", tgt_label="Point",
        tgt_key="b", idx=0, props={"embedding": [0.5, 0.25]}))
    assert "embedding" not in stmt.params["props"], stmt.params
    assert "embedding" in stmt.dropped_vectors, stmt.dropped_vectors
    assert "<relationship:IMPL>" in stmt.dropped_vectors["embedding"]


def test_the_PLAN_reports_an_edge_drop_as_a_relationship_type():
    """`#12015` — the plan's drop report carries edges under `#11641`'s spelling.

    A rebuild is what DELETES the vector (the record row is its only carrier), so the
    count has to reach the operator. `hosted_backup` already reports an edge vector as
    `<relationship:TYPE>`; the projection uses the SAME spelling so one defect has one
    vocabulary — and the plan's node loop is bounded by `len(self.nodes)`, so a relation
    statement can never be read as a node's.
    """
    edge = cp.relation_from_row(_relation_row(
        props={"embedding": [0.5, 0.25]}))
    assert cp.record_plan([], [edge]).dropped_vectors() == {
        "<relationship:IMPL>": 1}, cp.record_plan([], [edge]).dropped_vectors()
    # Nodes and edges in ONE plan, each under its own key — the mixed case a bare
    # `zip(self.nodes, self.statements)` would get wrong once relation statements exist.
    node = _node("Session", {"props": {"embedding": [0.5, 0.25]}})
    mixed = cp.record_plan([node], [edge]).dropped_vectors()
    assert mixed == {"Session": 1, "<relationship:IMPL>": 1}, mixed
    # ⛔ ASYMMETRIC on purpose (`#12015` review, finding B — measured MASKED): with a
    # fixture where every statement drops exactly one vector, swapping the statement
    # order still yields the right answer by coincidence, so the node loop's bound
    # (`self.statements[len(self.nodes):]`) can drift unnoticed. Here the node drops
    # NOTHING: if the edge's drop is credited to the node — or the edge arm reads the
    # node slice — the answer names an object that dropped nothing and loses the edge
    # key, which is the wrong-operator-message class this PR exists to remove.
    clean_node = _node("Session", {"props": {"summary": "no vector here"}})
    asymmetric = cp.record_plan(
        [clean_node], [edge, cp.relation_from_row(_relation_row(src_key="op-9"))]
    ).dropped_vectors()
    assert asymmetric == {"<relationship:IMPL>": 1}, (
        "a clean node must never be credited with an edge's drop: " f"{asymmetric}")
    # ⛔ …and the MIRROR case (`#12015` round 4, finding 3 — MEASURED: deleting the
    # relation arm's `self.statements[len(self.nodes):]` slice left all 99 tests green).
    # A dropping NODE beside clean edges must report the node only: with the slice gone,
    # the node's statement is credited to the first edge type, the plan invents a
    # `<relationship:TYPE>` drop, and `record_restore.render()` then prints "The nodes and
    # edges are restored" over a drop that kept a node and lost no edge.
    mirror = cp.record_plan(
        [node], [cp.relation_from_row(_relation_row())]
    ).dropped_vectors()
    assert mirror == {"Session": 1}, (
        "a node's drop must not be credited to an edge type — the relation arm is reading "
        f"the NODE statements: {mirror}")
    # Two edges of the SAME type aggregate under one key.
    same = cp.record_plan([], [edge, cp.relation_from_row(_relation_row(
        src_key="op-2", props={"embedding": [0.5, 0.25]}))]).dropped_vectors()
    assert same == {"<relationship:IMPL>": 2}, same
    # A plan that withholds nothing says so.
    assert cp.record_plan(
        [], [cp.relation_from_row(_relation_row())]).dropped_vectors() == {}
    # The report's drop clause must not call an edge type a "label".
    report = cp.ProjectionReport(nodes_written=1, relations_written=1,
                                 dropped_vectors=1,
                                 dropped_vector_labels=("<relationship:IMPL>",))
    assert "relationship type(s)" in report.render(), report.render()
    assert "<relationship:IMPL>" in report.render(), report.render()


def test_the_declined_edge_property_set_is_DERIVED_not_a_second_list(monkeypatch):
    """`#12015` — one owner for WHICH properties are vectors, on the edge door too.

    A literal `{"embedding"}` here would be the second declaration `#11747` spent a
    review round removing on the served-label side: widen the store seam and the edge
    writer would keep storing the new property with nothing going red.

    ⛔ THE PIN MOVES THE INPUT, or it pins nothing (`#12015` review, finding R3): the
    body is `return stored_vector_props()`, so asserting equality with
    `stored_vector_props()` compares the function with its own implementation — a
    tautology that stays GREEN when the body is replaced by the literal it exists to
    catch (measured: `frozenset({"embedding"})` passed). WIDENING the set is the
    falsifier, exactly as the node rule's pin recomputes its derivation independently.
    """
    assert "embedding" in cp.relation_vector_declined_properties()
    monkeypatch.setattr(cp, "STORED_VECTOR_PROPS",
                        frozenset({"embedding", "embedding_widened"}))
    assert "embedding_widened" in cp.stored_vector_props()
    assert "embedding_widened" in cp.relation_vector_declined_properties(), (
        "the edge rule is a SECOND list: it did not follow the store seam when the "
        f"seam widened — {sorted(cp.relation_vector_declined_properties())}")
    # …and the doors actually read THAT callable, not `STORED_VECTOR_PROPS` directly.
    # ⛔ Widening the set cannot show this (`#12015` review): both sources are widened,
    # so a door rewritten to `sorted(STORED_VECTOR_PROPS)` stays green on the arm above.
    # EMPTYING the callable is the discriminating arm — the door must follow it.
    rel = cp.relation_from_row(_relation_row(
        props={"embedding_widened": [0.5, 0.25]}))
    assert "embedding_widened" in rel.dropped_vectors, rel.dropped_vectors
    monkeypatch.setattr(cp, "relation_vector_declined_properties", lambda: frozenset())
    assert cp.relation_from_row(_relation_row(
        props={"embedding": [0.5, 0.25]})).dropped_vectors == {}, (
        "the row door bypasses `relation_vector_declined_properties` — it is reading "
        "the property set directly, i.e. a SECOND declaration of the rule")


def test_a_dropped_edge_vector_does_not_leave_the_verbatim_marker_behind():
    """`#12015` review — the marker must not outlive the value it describes.

    A relation row's tail is an OPEN set, so `embedding` and `embedding_verbatim` can
    arrive together. The node door has carried this exact rule since `#11747`
    (`node_statement`'s `and not dropped`): a statement that withholds the vector must
    not also assert a storage FORM for it. Both edge doors, because either can be the
    one that builds the statement.
    """
    rel = cp.relation_from_row(_relation_row(
        props={"embedding": [0.5, 0.25], "embedding_verbatim": True, "label": "x"}))
    assert "embedding" in rel.dropped_vectors
    assert cp.VERBATIM_MARKER not in rel.props, rel.props
    assert rel.props["label"] == "x"
    stmt = cp.relation_statement(rel)
    assert cp.VERBATIM_MARKER not in stmt.params["props"], stmt.params
    # The direct door too: the marker is dropped when a vector was withheld.
    direct = cp.relation_statement(cp.RecordRelation(
        rel_type="IMPL", src_label="Point", src_key="a", tgt_label="Point",
        tgt_key="b", idx=0,
        props={"embedding": [0.5, 0.25], "embedding_verbatim": True}))
    assert cp.VERBATIM_MARKER not in direct.params["props"], direct.params
    # Control: no vector, no drop — the marker rides the edge exactly as before.
    clean = cp.relation_from_row(_relation_row(props={"embedding_verbatim": True}))
    assert clean.dropped_vectors == {}
    assert cp.VERBATIM_MARKER in clean.props, clean.props


def test_the_relationship_target_format_has_ONE_owner(monkeypatch):
    """`#12015` review — the report key's format is decided in one place, by CONSUMERS.

    `record_restore` discriminates an edge entry from a record label with
    `is_relationship_target`, and a record label can never shadow it (the only node
    entries are `UNSERVED_VECTOR_LABELS` ⊆ `NODE_TABLES`). Spelling the format out at
    each site is how one of them drifts and silently classifies every entry as a node.

    ⛔ OWNERSHIP IS MEASURED THROUGH A PRODUCER, not by comparing the owner with itself
    (`#12015` review): asserting `relationship_target("IMPL") == "<relationship:IMPL>"`
    and round-tripping it through `is_relationship_target` stays green even when a
    consumer spells the literal out. So the owner is REBOUND and the consumer's output
    must follow it.
    """
    assert cp.relationship_target("IMPL") == "<relationship:IMPL>"
    assert cp.is_relationship_target(cp.relationship_target("IMPL")) is True
    assert cp.is_relationship_target("Session") is False
    for label in cp.NODE_TABLES:
        assert not cp.is_relationship_target(label), label
    # The PRODUCER: a rebound format must appear in the plan's report key.
    monkeypatch.setattr(cp, "relationship_target", lambda rel_type: f"<rel:{rel_type}>")
    edge = cp.relation_from_row(_relation_row(props={"embedding": [0.5, 0.25]}))
    assert cp.record_plan([], [edge]).dropped_vectors() == {"<rel:IMPL>": 1}, (
        "the plan's report key is composed by hand instead of by "
        f"`relationship_target`: {cp.record_plan([], [edge]).dropped_vectors()}")
    # …and the PROBE reads the owner too (it imports it lazily, so a rebind reaches it
    # without an extra import step) — a hand-spelled literal there would ignore this.
    from tools import dod_5090_probe as probe_mod

    assert probe_mod._relationship_target("IMPL") == "<rel:IMPL>", (
        "the probe composes the report key by hand instead of from "
        "`cache_projection.relationship_target`")
    # ⛔ …and so does the OPERATOR LINE (`#12015` review, finding E — measured
    # UNPINNED: `record_restore.render()` rewritten to `t.startswith("<relationship:")`
    # red nothing). This is the consumer with the worst failure mode: a destructive
    # verb telling an operator the wrong object survived. Rebind the PREFIX, not the
    # helper, because a hand-spelled literal keeps matching the old prefix.
    from tortoise import record_restore as rrestore

    monkeypatch.setattr(cp, "RELATIONSHIP_TARGET_PREFIX", "<rel:")
    line = rrestore.RestoreOutcome(
        org_id="o", graph_id="g", cache_graph="test_c",
        record_nodes=1, record_relations=1, nodes_written=1,
        relations_written=1, target_nodes_before=0,
        nodes_selected=1, relations_selected=1, coverage="complete",
        declared_keys=0, dropped_vectors=1,
        dropped_vector_labels=("<rel:IMPL>",),
    ).render()
    assert "The edges are restored" in line, (
        "`record_restore.render()` classifies an entry by a hand-spelled prefix "
        f"instead of `is_relationship_target`, so it names the wrong survivor: {line}")
    assert "The nodes are restored" not in line, line


def test_is_verbatim_is_an_or_across_the_sides_it_is_given():
    """One side's flag is enough — a dropped flag must not hide a narrowing."""
    from tortoise.stored_form import is_verbatim

    assert is_verbatim({}, {}) is False
    assert is_verbatim({"embedding_verbatim": None}) is False
    assert is_verbatim({"embedding_verbatim": False}) is False
    assert is_verbatim({"embedding_verbatim": True}, {}) is True
    assert is_verbatim({}, {"embedding_verbatim": True}) is True


def test_the_stored_width_narrowing_is_total_and_matches_float32():
    """`struct`'s float32 round trip — the number the engine actually holds."""
    from tortoise.stored_form import narrow_to_stored_width

    assert narrow_to_stored_width([0.1, 0.2]) == [
        0.10000000149011612, 0.20000000298023224]
    assert narrow_to_stored_width([]) == []
    # NOT a numeric vector → None ("not comparable this way"), never a raise
    for bad in ([None], ["x"], [object()], [1e300], None, 7, "abc"):
        assert narrow_to_stored_width(bad) is None


def test_a_non_allowlisted_rel_type_is_refused_before_any_statement_is_built():
    """`rel_type` is interpolated into the query STRUCTURE — it must be allowed.

    `public.relation.rel_type` is `text` with no CHECK, so an arbitrary string
    reaches the interpolation. The allowlist is the same one every comparable
    site uses; refusing here means `record_plan` raises BEFORE the wipe, so a
    hostile row cannot build a plan that destroys the cache and then fails.
    """
    bad = cp.RecordRelation(rel_type="x]->(z) DETACH DELETE z //",
                            src_label="Point", src_key="a",
                            tgt_label="Point", tgt_key="b")
    with pytest.raises(cp.UnprojectableRecord):
        cp.relation_statement(bad)
    with pytest.raises(cp.UnprojectableRecord):
        cp.record_plan([], [bad])
    ok = cp.RecordRelation(rel_type="IMPL", src_label="Point", src_key="a",
                           tgt_label="Point", tgt_key="b")
    assert "r:IMPL" in cp.relation_statement(ok).cypher


def test_a_refused_record_row_leaves_the_cache_untouched():
    """A projection that refuses must not half-apply: the plan is built first."""
    bad = list(_view().nodes)
    bad.append({})  # not a RecordNode — the plan cannot be built at all
    with pytest.raises(AttributeError):
        cp.record_plan(bad)


# ── 5. the declaration: not-hot, never empty ────────────────────────────────


def test_an_unmaterialized_record_key_is_not_hot_and_never_empty():
    """The load-bearing consequence, end to end over the REAL marker.

    A record that holds two keys, a projection that materialised one: the
    unmaterialised key is NOT declared hot, so a zero-hit read for it is
    `not-hot`, and an `empty` status over it becomes `degraded` — never the
    `empty` that is indistinguishable from *"no such node"*.
    """
    record_keys = [("Point", "p-1"), ("Point", "p-2")]
    materialized = [("Point", "p-1")]
    decl = cp.declaration_for(record_keys, materialized)
    assert decl.coverage == COVERAGE_PARTIAL
    assert decl.covers(cp.declared_key("Point", "p-1"))
    assert not decl.covers(cp.declared_key("Point", "p-2"))

    marker = mark_residency(decl, hits=0, key=cp.declared_key("Point", "p-2"))
    assert marker == RESIDENCY_NOT_HOT
    assert apply_residency(STATUS_EMPTY, marker) == STATUS_DEGRADED
    # ...and the covered key still reads `hot`, so the marker did not simply
    # fire for everything.
    assert mark_residency(
        decl, hits=0, key=cp.declared_key("Point", "p-1")) == RESIDENCY_HOT


def test_a_homonymous_pair_across_labels_is_not_collapsed_to_one_hot_key():
    """⛔ THE IDENTITY IS `(label, key)`, NEVER THE KEY ALONE.

    `KEY_PROPERTY` gives `Subject` and `Object` the same key (`name`), so
    `Object/acme` and `Subject/acme` are TWO record nodes with ONE key string.
    A declaration that flattens them declares a **hot key that was never
    written**, and a zero-hit read over the OMITTED label then stands as
    `empty` — the §17.2 *"no such node"* false negative this module exists to
    prevent. Reachable through the documented `limit` mode: nodes are sorted by
    `(label, key)` and truncated, so a bound that cuts between two labels
    produces a partial write and (before this fix) a `complete` declaration.
    """
    record_keys = [("Object", "acme"), ("Subject", "acme")]
    materialized = [("Object", "acme")]
    decl = cp.declaration_for(record_keys, materialized)
    assert decl.coverage == COVERAGE_PARTIAL, (
        "the declaration claimed complete coverage for a label it did not write"
    )
    assert decl.hot_keys == frozenset({"Object:acme"})
    assert decl.covers(cp.declared_key("Object", "acme"))
    assert not decl.covers(cp.declared_key("Subject", "acme"))

    marker = mark_residency(decl, hits=0, key=cp.declared_key("Subject", "acme"))
    assert marker == RESIDENCY_NOT_HOT
    assert apply_residency(STATUS_EMPTY, marker) == STATUS_DEGRADED
    # The written label is still hot — the marker did not simply fire always.
    assert mark_residency(
        decl, hits=0, key=cp.declared_key("Object", "acme")) == RESIDENCY_HOT
    # ...and the soundness check sees the collapse too: a `complete` declaration
    # over this partial write is UNSOUND, which is what makes `declaration_for`
    # above non-optional rather than a nicety.
    assert cp.declaration_is_sound(record_keys, materialized, decl) is True
    lied = ResidencyDeclaration(coverage=COVERAGE_COMPLETE, source="liar")
    assert cp.declaration_is_sound(record_keys, materialized, lied) is False


def test_a_complete_projection_declares_complete_coverage():
    keys = [("Point", "p-1"), ("Object", "acme")]
    decl = cp.declaration_for(keys, keys)
    assert decl.coverage == COVERAGE_COMPLETE
    assert mark_residency(
        decl, hits=0, key=cp.declared_key("Point", "p-9")) == RESIDENCY_HOT


def test_declaring_a_key_hot_that_was_not_written_is_the_mutation_this_catches():
    """The mutation: a projection that claims complete coverage unconditionally.

    It is the one-line "fix" that would make the previous test pass vacuously —
    `coverage=complete` makes the marker unable to fire at all (§17.2: *with a
    complete cache the marker CANNOT fire*). Asserted here so the declaration
    cannot silently become a constant.
    """
    record_keys = [("Point", "p-1"), ("Point", "p-2")]
    decl = cp.declaration_for(record_keys, [("Point", "p-1")])
    assert decl.coverage != COVERAGE_COMPLETE, (
        "the declaration claimed complete coverage for a key it did not write"
    )
    lied = ResidencyDeclaration(coverage=COVERAGE_COMPLETE, source="liar")
    assert mark_residency(
        lied, hits=0, key=cp.declared_key("Point", "p-2")) == RESIDENCY_HOT
    assert cp.declaration_is_sound(
        record_keys, [("Point", "p-1")], lied) is False


def test_the_scope_prefixes_the_declared_keys():
    """Two graphs share one cache instance, so the hot set is scoped."""
    decl = cp.declaration_for([("Point", "p-1"), ("Point", "p-2")],
                              [("Point", "p-1")], scope="g_a")
    assert decl.hot_keys == frozenset({"g_a:Point:p-1"})
    assert decl.covers(cp.declared_key("Point", "p-1", scope="g_a"))
    assert not decl.covers(cp.declared_key("Point", "p-1"))


def test_an_empty_record_declares_partial_not_complete():
    """`complete` over an EMPTY scope would claim coverage nothing measured."""
    decl = cp.declaration_for([], [])
    assert decl.coverage == COVERAGE_PARTIAL


# ── 6. the record read shape, over a (fake) connection ──────────────────────


#: The statement's OWN unwrap marker, from `cache_projection._PAYLOAD_EVENT`:
#: the reader declares that it unwraps a nested `payload -> 'event'` envelope,
#: and `_project_journal_rows` honours that declaration (and only that one).
_UNWRAP_MARK = "jsonb_typeof(payload -> 'event') = 'object'"

#: The `restatus` leg's id predicate, as `_LIFECYCLE_EVENTS_FOR_ONE_SQL` spells it.
#: The fake parses the KEY out of the statement it is handed (see
#: `_project_journal_rows`) instead of assuming `id`, so a clause rewritten to a
#: different column cannot keep passing. ⚠️ The spelling became the UNWRAPPED
#: `(COALESCE(...) ->> 'id') = %s` (review round 2, P2 — a nested creation record
#: is materialised by the record and must not be excluded by the single-row
#: door), so the pattern tolerates both the closing paren and its absence and
#: matches the LAST `->> '<key>' … = %s` in the statement.
_ID_CLAUSE_RE = re.compile(r"->> '(\w+)'\)? = (?:ANY\()?%s")

#: The event types the id narrowing covers, READ OUT OF THE STATEMENT (review
#: round 2, P2). It used to be hardcoded here, which made the fake unable to fail
#: on the exact regression the two-door pin names: MEASURED, narrowing the SQL's
#: `IN ('EntityMutated', 'ObjectRegistered', 'SubjectAdded')` down to
#: `IN ('EntityMutated')` left all 75 legs green, because the fake still matched
#: the birth row. The lesson is this file's own doctrine — the fake emulates the
#: statement it is handed, never the shape the caller intended.
_EVENT_TYPE_SET_RE = re.compile(r"event_type IN \(([^)]*)\)")
_QUOTED_RE = re.compile(r"'([^']*)'")


def _project_journal_rows(sql: str, rows, params):
    """Emulate the JSONB projection `_LIFECYCLE_EVENTS_SQL` asks Postgres for.

    The reader's columns are computed by JSON operators, which a DB-free cursor
    cannot run — so this fake honours the statement's OWN declared semantics:

    * it unwraps `payload -> 'event'` only when the SQL asks for it (the
      ``_UNWRAP_MARK`` substring), which is what Postgres does too; and
    * it applies the single-Object narrowing only when the `to_jsonb(`
      containment clause is present, using the trailing `target` bind.

    A statement that reads the top level only therefore leaves a
    nested-envelope row with no `event_kind` — exactly what Postgres would
    return — so a reader that LOST the unwrap fails the fold instead of passing
    on a fake that pre-flattened the shape. Rows already shaped as columns
    (`payload` absent) pass through unchanged.
    """
    unwrap = _UNWRAP_MARK in sql
    narrow = "to_jsonb(" in sql or "= ANY(%s" in sql
    # #9974: the narrowing now has TWO coordinates — the connector/pack fold's
    # `target` (a NAME, binds 1-3) and the `restatus` state op's stable `id`
    # (`target_id`, the trailing bind). Post-fix the statement always binds all
    # four, so the name is read positionally rather than as `params[-1]`: the
    # trailing bind is the id now, and taking it as the name would filter out
    # every event and silently pass a reader that folds nothing.
    # #16224: the id-pinned connector coordinate (`targetObjectId`). Modelled
    # ONLY when the statement actually carries the clause and selects the
    # column, so deleting either line reddens the door test instead of passing
    # on a fake that pre-computed the value the SQL never asked for.
    # Match the NARROWING clause, not the SELECT expression: the select list
    # itself contains `->> 'targetObjectId' AS target_object_id`, so a bare
    # substring test was always true and could not redden when the WHERE
    # clause was deleted. The narrowing binds the value (`'targetObjectId') = …`).
    _target_object_clause = ("'targetObjectId') = %s" in sql
                              or "'targetObjectId') = ANY(%s" in sql)
    _selects_target_object_id = "AS target_object_id" in sql
    # #16472/#16224: the batched statement binds the three NAME arms then the
    # two ID arms: (org, graph, names, names, names, ids, target-object-ids).
    _is_keys = "= ANY(%s" in sql
    if _is_keys:
        keys_names = params[2] if len(params) > 2 else ()
        keys_about_ent = params[3] if len(params) > 3 else ()
        keys_about_camel = params[4] if len(params) > 4 else ()
        keys_ids = params[5] if len(params) > 5 else ()
        keys_tgt = params[6] if len(params) > 6 else ()
        name_target = id_target = tgt_target = None
    else:
        keys_names = keys_about_ent = keys_about_camel = ()
        keys_ids = keys_tgt = ()
        name_target = params[-4] if (narrow and len(params) >= 4) else None
        tgt_target = params[-2] if (narrow and len(params) >= 6) else None
        id_target = params[-1] if (narrow and len(params) >= 4) else None
    # ⛔ #9974 review round 11 (P2): THE FAKE MUST EMULATE THE PREDICATE IT WAS
    # GIVEN. It used to take both coordinates from the reader's INTENDED shape,
    # which left it unable to fail in the two ways that matter:
    #   * a NULL name bind — `name_target in names` is True for a row whose
    #     `object` is also NULL, so a NULL bind acted as a WILDCARD, where
    #     Postgres evaluates `payload ->> 'object' = NULL` as NULL (never true)
    #     and only the id clause can match;
    #   * the id coordinate was compared against `payload -> 'id'` whichever
    #     expression the SQL actually asked for, so rewriting that clause to
    #     `payload ->> 'key'` — a plausible temptation, since the record's own key
    #     resolution is `payload.get("id") or payload.get("key")` — kept both
    #     read-door tests green while production filtered the row out and
    #     `read_node` answered no `status` where the rebuild folded one.
    # The key is now READ OUT OF THE STATEMENT, so an unmodelled rewrite finds
    # nothing here either.
    # The LAST match, not the first: the name clause spells `- >> 'object') = %s`
    # too, so a first-match read would take the NAME key as the id coordinate and
    # narrow every row away (measured — five read-door legs red).
    _id_clauses = list(_ID_CLAUSE_RE.finditer(sql))
    id_key = _id_clauses[-1].group(1) if _id_clauses else None
    # TWO different event-type predicates live in this text: the BASE statement's
    # SELECTION (`event_type = '...'` and `event_type IN (...)`) and the id
    # NARROWING's own `IN (...)`, appended after the `@>` containment clause. They
    # are modelled separately, split at that clause.
    #
    # ⚠️ HONEST HISTORY (review round 5, P2 — this comment previously claimed a
    # measurement that cannot occur): the split was introduced because unioning
    # the two LOOKED like it let the fake keep a `SubjectAdded` row on the narrowed
    # statement. On every statement this PR has ever committed it does NOT: the
    # narrowing set is a strict SUBSET of the base selection
    # (`{EventRecorded, EntityMutated} ∪ ('ObjectRegistered','SubjectAdded')` ⊇
    # `('EntityMutated','ObjectRegistered','SubjectAdded')`), so the union and the
    # split filter IDENTICALLY and nothing pins the difference. Reintroducing the
    # union leaves the suite green (measured). The split is kept because it is the
    # modelling that stays correct if the base set is ever narrowed — NOT because
    # it fixes an observed failure. ⚠️ CORRECTED (review round 5, P2): the note
    # here used to end "a future lane should not read this as evidence that the
    # `read_node` door is protected against base-set shrinkage (it is not: no
    # `read_node(label=\"Subject\")` leg exists)". That leg NOW EXISTS
    # (`test_a_born_terminal_object_rebuilds_terminal_not_live` reads the Subject
    # at the same door), and it was measured against a shrink: narrowing the BASE
    # selection to `IN ('ObjectRegistered')` reds that test. So base-set
    # shrinkage IS caught today. What remains genuinely unpinned is only the
    # union-vs-split modelling difference described in the sentence above, which
    # stays green either way.
    #
    # The defect that IS measured, and pinned, is the one round 3 found: with NO
    # base modelling at all, shrinking `IN ('ObjectRegistered', 'SubjectAdded')`
    # to `IN ('ObjectRegistered')` left every leg green while Postgres drops every
    # `SubjectAdded` row (a Subject born terminal rebuilds with no status and
    # reads LIVE — #9974's harm one label over); the shrink now reds
    # `test_a_born_terminal_object_rebuilds_terminal_not_live` on its Subject
    # assertion.
    _type_sets = list(_EVENT_TYPE_SET_RE.finditer(sql))
    # #16224: in the batched statement `to_jsonb(` first appears in the ABOUT
    # EXISTS clause AFTER the id narrowing, so split at the first `= ANY(%s)`
    # instead; otherwise the narrowing's `IN (...)` would be mis-read as a BASE
    # selection set and the id coordinate could never match.
    _narrow_at = (sql.index("= ANY(%s") if _is_keys
                  else sql.index("to_jsonb(") if "to_jsonb(" in sql
                  else len(sql))
    _base_sets = [m for m in _type_sets if m.start() < _narrow_at]
    _narrow_sets = [m for m in _type_sets if m.start() >= _narrow_at]
    id_event_types = (frozenset(_QUOTED_RE.findall(_narrow_sets[-1].group(1)))
                      if _narrow_sets else frozenset())
    selectable = (frozenset(m.group(1) for m in
                            re.finditer(r"event_type = '([^']*)'", sql))
                  | frozenset(lit for m in _base_sets
                              for lit in _QUOTED_RE.findall(m.group(1))))
    out = []
    for row in rows:
        payload = row.get("payload")
        # A row handed over ALREADY column-shaped (no `payload`) is outside the
        # statement's model — this file's contract for such rows is "pass through
        # unchanged" — so the selection predicate is applied to RECORD rows only.
        from_record = "payload" in row
        if isinstance(payload, dict) or "payload" in row:
            row = dict(row)
            nested = payload.get("event") if isinstance(payload, dict) else None
            src = nested if (unwrap and isinstance(nested, dict)) else (payload or {})
            row["event_type"] = (
                row.get("event_type")
                or src.get("type")
                or (payload.get("type") if isinstance(payload, dict) else None)
            )
            row["event_kind"] = src.get("eventKind")
            row["object_name"] = src.get("object")
            if _selects_target_object_id:
                row["target_object_id"] = src.get("targetObjectId")
            row["about_entities"] = src.get("about_entities")
            row["about_entities_camel"] = src.get("aboutEntities")
            row["label"] = src.get("label")
            row["node_id"] = src.get(id_key or "id")
            state = src.get("state")
            row["restatus_status"] = (state.get("status")
                                      if isinstance(state, dict) else None)
            # #9974: the CREATION record's own `status` — the fourth writer.
            # Read from the payload top level, which is where a
            # `NodeSnapshot` (`ObjectRegistered`/`SubjectAdded`) carries it.
            # ⚠️ STRING ONLY, because Postgres' `->>` returns text for a JSON
            # number too: the statement wraps this column in
            # `CASE WHEN jsonb_typeof(...) = 'string'`, so the fake must apply
            # the same guard or it would report a fold production never makes
            # (review round 2, P2 — `create_object(name, status=5)`).
            birth = src.get("status")
            row["birth_name"] = src.get("name")
            row["birth_status"] = birth if isinstance(birth, str) else None
        if narrow:
            about = row.get("about_entities") or row.get("about_entities_camel")
            names = [row.get("object_name")]
            names.extend(about if isinstance(about, list) else [about])
            if _is_keys:
                _etype = row.get("event_type")
                _about_list = (about if isinstance(about, (list, tuple))
                               else ([about] if about else []))
                _is_recorded = (
                    _etype == "EventRecorded"
                    or (not from_record and _etype is None)
                )
                name_match = (
                    _is_recorded
                    and row.get("object_name") in (keys_names or ())
                )
                about_match = (
                    _is_recorded
                    and (any(w in (keys_about_ent or ()) for w in _about_list)
                         or any(w in (keys_about_camel or ())
                                for w in _about_list))
                )
                # #9974: the id coordinate now covers the CREATION records
                # too — the reader's single-row narrowing must select them, or
                # `read_node` answers no `status` where `rebuild_from_record`
                # folds one (the two-door disagreement this file exists to
                # prevent).
                id_match = (
                    id_key is not None
                    and ((_etype == "EntityMutated"
                          and isinstance(row.get("restatus_status"), str))
                         or _etype in ("ObjectRegistered", "SubjectAdded"))
                    and row.get("node_id") in (keys_ids or ())
                )
                tgt_match = (
                    _target_object_clause
                    and _etype == "EventRecorded"
                    and row.get("target_object_id") in (keys_tgt or ())
                )
                matched = name_match or about_match or id_match or tgt_match
            else:
                name_match = (name_target is not None
                              and name_target in names)
                id_match = (
                    id_key is not None
                    and id_target is not None
                    and row.get("event_type") in id_event_types
                    and row.get("node_id") == id_target
                )
                tgt_match = (
                    _target_object_clause
                    and tgt_target is not None
                    and row.get("target_object_id") == tgt_target
                )
                matched = name_match or id_match or tgt_match
            if not matched:
                continue
        # The SELECTION half: a row whose type the statement cannot select must
        # not reach the fold, or a shrunken `IN (...)` passes the suite while
        # production drops the row. Only RECORD rows carry a type the statement
        # decides (`from_record`); a column-shaped row was handed over whole.
        # ⚠️ Only where the row RESOLVES a type. Postgres reads `event_type` from
        # the `public.journal_event` COLUMN, which a payload-only fixture does not
        # model, so an unresolvable type is "unknown", never "excluded" — the
        # filter must not invent an exclusion the statement did not make.
        etype = row.get("event_type")
        if from_record and selectable and isinstance(etype, str) and etype \
                and etype not in selectable:
            continue
        out.append(row)
    return out


class _FakeCursor:
    def __init__(self, rows_by_table, seen: list[str] | None = None):
        self._rows = rows_by_table
        self._current: list[dict] = []
        self._seen = seen if seen is not None else []
        self._last = ""
        self._tenant = None

    def execute(self, sql, params=None):
        self._seen.append(sql)
        self._last = sql
        if sql in cp._rp.TENANT_GUC_PROLOGUE_SQLS:
            self._tenant = params[0] if params else None
        m = re.search(r"FROM public\.(\w+)", sql)
        table = m.group(1) if m else None
        self._current = self._rows.get(table, []) if table else []
        if table == "journal_event" and "public.source_edit_binding" in sql:
            # This join returns Source deliveries and their original owners.
            # Lifecycle fixtures may already be projected Object/Subject rows.
            self._current = self._rows.get("source_history", [])
        elif sql == cp._LIFECYCLE_EVENTS_RPC_SQL:
            # #16656: narrowed lifecycle reads route through the hardened
            # SECURITY DEFINER RPC `(graph_id, names, ids, limit)`. Project
            # `journal_event` fixtures with the exact batch semantics.
            graph_id, names, ids, lim = params
            rpc_rows = _project_journal_rows(
                cp._LIFECYCLE_EVENTS_FOR_BATCH_SQL,
                self._rows.get("journal_event", []),
                (self._tenant, graph_id, names, names, names, ids, ids),
            )
            self._current = rpc_rows[:lim] if lim is not None else rpc_rows
        elif table == "journal_event":
            self._current = _project_journal_rows(sql, self._current, params)

    def fetchall(self):
        return list(self._current)

    def fetchone(self):
        # R6 (#9600 review cycle 2): the reader installs the tenant scope, whose
        # single verify statement returns (tenant, bypassing). This fake models
        # a correctly scoped, NON-bypassing connection.
        if self._last == cp._rp.TENANT_SCOPE_SQL:
            return (self._tenant, False)
        return (self._tenant,)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn(Psycopg2ConnectionDouble):
    def __init__(self, rows_by_table, seen: list[str] | None = None):
        self._rows = rows_by_table
        self._seen: list[str] = seen if seen is not None else []

    def cursor(self):
        return _FakeCursor(self._rows, self._seen)


class _FilteringFakeCursor(_FakeCursor):
    """`_FakeCursor` that honours the `node_key` / `name` WHERE filters.

    The base fake returns every row of the table regardless of the predicate;
    that cannot model a two-carrier population where `read_node` requests ONE
    key (the ambiguity case #16224 rejects). Only the two filters those doors
    issue are emulated.
    """

    def execute(self, sql, params=None):
        super().execute(sql, params)
        if "FROM public.object" not in sql:
            return
        params = params or ()
        if "name = ANY(%s)" in sql and (
                "node_key = ANY(%s)" in sql or "id = ANY(%s)" in sql) \
                and len(params) > 3:
            wanted_names = set(params[2] or [])
            wanted_ids = set(params[3] or [])
            self._current = [
                r for r in self._current
                if r.get("name") in wanted_names
                or (r.get("node_key") or r.get("id")) in wanted_ids]
        elif "node_key = %s" in sql and len(params) > 2:
            self._current = [r for r in self._current
                             if (r.get("node_key") or r.get("id")) == params[2]]
        elif "node_key = ANY(%s)" in sql and len(params) > 2:
            wanted = set(params[2] or [])
            self._current = [r for r in self._current
                             if (r.get("node_key") or r.get("id")) in wanted]
        elif "name = ANY(%s)" in sql and len(params) > 2:
            wanted = set(params[2] or [])
            self._current = [r for r in self._current
                             if r.get("name") in wanted]


class _FilteringFakeConn(_FakeConn):
    def cursor(self):
        return _FilteringFakeCursor(self._rows, self._seen)


def test_read_record_view_keys_by_the_contract_key():
    conn = _FakeConn({
        "point": [{"id": "p-1", "content": "c", "props": {}},
                  {"id": "p-2", "content": "d", "props": {}}],
        "object": [{"id": "acme", "name": "acme", "props": {}}],
        "relation": [{"rel_type": "aboutObject", "src_label": "Point",
                      "src_key": "p-1", "tgt_label": "Object",
                      "tgt_key": "acme", "idx": 0, "props": {}}],
    })
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    assert {n.key for n in view.nodes} == {"p-1", "p-2", "acme"}
    assert [r.rel_type for r in view.relations] == ["aboutObject"]
    assert view.record_keys == (("Point", "p-1"), ("Point", "p-2"),
                                ("Object", "acme"))


def test_read_record_view_asks_for_the_scope_it_was_given():
    """A reader that forgot the tenancy predicate would project every tenant.

    #9600 review cycle 2 (P1): the reader also has to install the SCOPE those
    predicates are evaluated against — under the app-role DSN a missing GUC is
    zero rows, not an error. So the first two statements are the tenant prologue
    and its verification, and every DATA statement carries both predicates.
    """
    seen: list[str] = []

    class _Cursor(_FakeCursor):
        def execute(self, sql, params=None):
            seen.append(sql)
            super().execute(sql, params)

    class _Conn(Psycopg2ConnectionDouble):
        def cursor(self):
            return _Cursor({})

    cp.read_record_view(_Conn(), org_id="o", graph_id="g")
    assert seen, "the reader issued no query at all"
    assert seen[0] == cp._rp.TENANT_GUC_SCOPE_SQL, (
        "the reader selected before scoping the connection — every row it got "
        "back came from a connection with no tenant GUC")
    assert seen[1] == cp._rp.TENANT_SCOPE_SQL, (
        "the reader did not verify the tenant it set (nor the role it set it "
        "for)")
    for sql in seen[2:]:
        assert "org_id = %s" in sql and "graph_id = %s" in sql


# ── 3c. §2.6's DERIVED half — the cache COMPUTES what the record may not store


def test_the_cache_computes_the_lifecycle_status_the_record_may_not_store():
    """#9974 — `status` is DERIVED (§2.6), so something must DERIVE it.

    The measured defect this pins. §2.6 (`02-identity-and-placement.md`)
    classifies `Object.status` / `Subject.status` as a **cache** — *"the journal
    value is not the record"* — and both schemas refuse the name in `props`, so
    the record correctly stores nothing. Nothing then COMPUTED it: the
    record-sourced projection wrote the record's columns and invoked no fold, so
    after `rebuild_from_record` a superseded Object carried NO `status` at all,
    `live._terminal_excluded` read the absence as LIVE (the legacy-node rule),
    and `entity_identity.resolve_entity_id` resolved the superseded name.

    The carrier is the record's own PRIMARY column: `_fold_object_superseded`
    (Object) and `EntityMutated op=supersede`'s generic fold (Subject, #1423)
    each write `status='superseded'` and `supersededBy` in ONE statement, so
    `supersededBy` present ⇒ the fold set `'superseded'`.
    """
    obj = _node("Object", {"id": "o-1", "name": "alpha",
                           "superseded_by": "alpha-v2"})
    assert obj.props["status"] == "superseded", (
        "a rebuild materialised a superseded Object with no status — the "
        "record refuses the name and the cache did not derive it (#9974)"
    )
    # The record's PRIMARY carrier still rides through unchanged (no over-drop).
    assert obj.props["supersededBy"] == "alpha-v2"

    subj = _node("Subject", {"id": "s-1", "name": "role",
                             "subject_kind": "team",
                             "superseded_by": "role-v2"})
    assert subj.props["status"] == "superseded", (
        "the Subject half of #1423's supersession is the same §2.6 cache and "
        "the same carrier — it must derive identically"
    )
    assert subj.props["supersededBy"] == "role-v2"

    # …and it reaches the STATEMENT, not just the model: an assertion over
    # `RecordNode.props` would pass while `node_statement` dropped the field.
    stmt = cp.node_statement(obj)
    assert stmt.params["props"]["status"] == "superseded"


def test_the_derivation_fabricates_nothing_where_the_record_is_silent():
    """The other direction, which a naive `'live'` default would break.

    `status` is NOT a `FOLD_ON_CREATE_DEFAULTS` constant. Filling `'live'` where
    the record carries no lifecycle signal would replace *"the record did not
    say"* with a positive claim — and for a row the record holds a NON-default
    status for by other means (an event-kind fold, `restatus`) that claim would
    be false. So an Object the record carries NO supersession signal for carries
    NO `status`: the absent value keeps `_terminal_excluded`'s documented legacy
    rule (*"nodes without a stored status are LIVE"*) instead of minting a value
    the record cannot support.

    ⚠️ The silence being read is the PAIR (`supersededBy` OR `supersededAt`),
    not `supersededBy` alone — a blank `supersededBy` is NOT silence when
    `supersededAt` is present, which is exactly the id-only legacy shape
    (:func:`test_an_id_only_supersession_is_derived_not_left_live`) that a
    `supersededBy`-only reading left resurrected.
    """
    obj = _node("Object", {"id": "o-2", "name": "gamma"})
    assert "status" not in obj.props, (
        "the projection invented a lifecycle status the record does not carry "
        "— #9974's residue (restatus / event-kind folds) is a DECISION, not a "
        "constant to fabricate"
    )
    # …and neither is an EMPTY carrier; that edge is measured and pinned
    # separately, in `test_an_empty_carrier_is_not_a_supersession`.


def test_an_empty_carrier_is_not_a_supersession():
    """An EMPTY carrier is not a supersession — measured against a live engine.

    `public.object_current_status` reads the carriers with `IS NOT NULL`, so a
    row whose `superseded_by` is `''` answers `'superseded'` there. The GRAPH
    does not agree, and the graph is what this cache is a cache OF. Measured on
    a live engine:

        update_entity(obj, supersededBy="")   ->  status='live',  supersededBy=''
        update_entity(obj, supersededBy="v2") ->  status='live',  supersededBy='v2'

    ⚠️ #10192 CLOSED that write door — both shapes are now REFUSED unless the
    same call supplies `status='superseded'` (`sdk._refuse_bare_lifecycle_
    carrier`), so a NEW row cannot be minted this way. That refusal keys on the
    record's carrier COLUMN (`record_projection.snake`), so it covers the snake
    spelling of the same column too — a prop-name list of the camelCase pair
    left `update_entity(obj, superseded_by="")` open (PR #10379 review P1). The
    row is still
    reachable (one written before the guard, and the record's own legacy
    id-only `ObjectSuperseded`), which is why this reading is unchanged: truthiness
    — not `IS NOT NULL` — is what agrees with the graph, and the record VIEW is
    the side that over-reports on this edge (a defect in the view, named in
    `DERIVED_FROM_RECORD`'s bound). Deriving on an empty carrier would
    resurrect a node as TERMINAL that the graph holds LIVE.
    """
    for label in ("Object", "Subject"):
        node = _node(label, {"id": "e-1", "name": "epsilon",
                             "superseded_by": "", "superseded_at": ""})
        assert "status" not in node.props, (
            f"an EMPTY carrier derived a lifecycle status on :{label} — the "
            "record view's IS NOT NULL is not the graph's reading (measured: "
            "an empty carrier coexists with a LIVE node)"
        )


def test_the_record_can_clear_the_carriers_it_can_set():
    """The record DOES express un-supersede, by clearing the carriers.

    This pins the bound's `NOT MONOTONE` bullet, which an earlier revision got
    wrong by generalising the status-only `restatus` no-op into "the record
    cannot express un-superseded". What it pins is the record MAPPING: an
    `EntityMutated op=supersede` carrying a null carrier state maps to a
    mutation that writes BOTH columns, so a later rebuild derives nothing FROM
    THE CARRIERS. ⛔ That is not agreement by itself — once the carriers are
    cleared, the supersession word
    survives a rebuild only where the stream carries it (`state.status` on an
    `EntityMutated`, the creation record's `payload.status`, or a connector/pack
    `status_folds` event), and a carrier-only supersession carries it in none of
    them (`apply_supersessions` journals `ObjectSuperseded` with no status word),
    so clearing ITS carriers makes the cache read whatever the stream last stated
    — a stale current-reading word, or nothing at all — while the graph holds
    `superseded` (#9974).

    ⛔ #12745 GOT THE PREMISE WRONG, NOT THIS MAPPING (#12825 restored it).
    `update_entity(status='live', supersededBy=None, supersededAt=None)` on a
    superseded row is **ACCEPTED** — measured at #12882's head: the row goes
    `('live', None, None)`, so no carrier survives for the cache to re-derive
    the dead word from and a rebuild derives nothing (`cache_projection`'s NOT
    MONOTONE bullet), i.e. graph and record AGREE. What the door still REFUSES
    is the INCOHERENT half: `update_entity(status='live')` **alone** — measured
    at this head: refused (`'superseded' is TERMINAL for a :Object`), journal
    delta 0 — where the carriers stay set and the record keeps reading
    `superseded` against a live graph. The guard refuses every dead →
    non-terminal WORD, not just `live` — and the admitted shape is EXACTLY the
    coherent one, so the three neighbours a reader is most likely to infer
    wrongly are named here, each with the pin that decides it:

        status='live' + ONE carrier cleared — REFUSED: the fold is
            `superseded_by IS NOT NULL OR superseded_at IS NOT NULL`, so half a
            clear is not an un-supersede (`test_10371_nonpoint_lifecycle_
            guard.py::test_a_PARTIAL_carrier_clear_is_still_refused`).
        status='live' + the SNAKE pair cleared — REFUSED: this door writes
            `SET n += $props` literally, so `superseded_by=None` clears a shadow
            property and leaves `supersededBy` set, and admitting it would
            resurrect the row while the cache still derived `superseded`
            (#12782; `…::test_the_snake_spelling_cannot_un_supersede_yet`).
        a CARRIER-LESS `superseded -> live` — REFUSED: there is nothing to
            withdraw, so it is not a withdrawal
            (`…::test_a_carrier_less_supersession_is_not_un_superseded`).

    The BARE CLEAR also still reaches this
    mapping: measured,
    `update_entity(obj, supersededBy=None, supersededAt=None)` on a superseded
    row is ACCEPTED and journals
    `EntityMutated op=supersede state={'supersededBy': None, 'supersededAt': None}`
    — the same `type`/`label`/`op` and an identical `state` mapping as the event
    below — while leaving the row terminal. So the record can both EXPRESS the
    clear and RECEIVE it; what the bare clear cannot do is make the row current,
    which is a DOOR decision (`tortoise/cache_projection.py`'s NOT MONOTONE
    bullet carries the same bound). The assertions below are unchanged: they
    exercise `mutations_for`, never the SDK.
    """
    from tortoise.record_projection import mutations_for

    stmts = mutations_for(
        {"type": "EntityMutated", "label": "Object", "op": "supersede",
         "state": {"supersededBy": None, "supersededAt": None}, "id": "o-1"},
        org_id="o", graph_id="g",
    )
    sql = " ".join(s.sql for s in stmts)
    assert "superseded_by" in sql and "superseded_at" in sql, (
        f"the un-supersede write no longer clears both carriers ({sql!r}) — "
        "if it stopped, the record genuinely could not express un-superseded "
        "and the bound's NOT MONOTONE bullet must be re-derived"
    )
    assert any(p is None for s in stmts for p in s.params), (
        "the un-supersede write no longer binds NULL to a carrier — re-derive "
        "the NOT MONOTONE bullet rather than trusting it"
    )


def test_a_status_only_restatus_is_folded_from_the_records_own_stream():
    """THIS WRITER'S HALF OF #9974: a `restatus` value survives a record rebuild.

    ⛔ NOT "#9974 closed". The issue's criterion 2 — a `restatus` exit should be
    a NAMED refusal rather than `SET node_key = node_key` — is still open (its
    own verification comment, 2026-10-31), and this PR does not touch it. Say
    what this leg pins, not what the issue has not yet reached: a docstring that
    claims a closure the tracker contradicts is the defect class this PR's own
    review rounds keep re-finding.

    `status` is a projection-owned cache (§2.6), so the layer tables refuse it
    (`OpDispatch.never_store`, `chk_object_props_no_derived`) — and the LAYER
    tables are not the record. `public.journal_event.payload -> 'state' ->
    'status'` is, and `EntityMutated op=restatus` is in that stream because
    every journal record gets a layer-1 position row. The live fold applies it as
    `MATCH (n:$label {id:$rid}) SET n += $state`; the cache now replays the same
    record, so the two cannot disagree about the value.

    Asserted on the OBSERVABLE value — what a rebuild writes on the node — never
    on a message. The consequence being guarded is the READ one:
    `live._terminal_excluded` emits `(clause IS NULL OR …)`, so an ABSENT status
    reads LIVE and the name keeps resolving.
    """
    row = {"id": "o-1", "name": "acme-migration", "object_kind": "service"}

    # BEFORE the fold the record row alone carries nothing: that is the defect.
    assert cp.node_from_row("Object", row).props.get("status") is None, (
        "the record row now carries a status — `status` is a projection-owned "
        "cache (§2.6) and `chk_object_props_no_derived` refuses it, so this "
        "leg's premise is gone"
    )

    for live_status in ("archived", "deprecated", "retracted", "superseded",
                        "live"):
        node = cp.apply_event_stream_folds(
            (cp.node_from_row("Object", row),),
            (cp.LifecycleEvent(seq=7, event_kind="",
                               restatus_status=live_status,
                               target_id="o-1", target_label="Object"),),
        )[0]
        assert node.props.get("status") == live_status, (
            f"a `restatus` to {live_status!r} came back "
            f"{node.props.get('status')!r} from a record-sourced rebuild — the "
            "cache and the record's own event stream disagree, which is #9974"
        )

    # And the value reaches the STATEMENT that a rebuild executes, not only the
    # in-memory node — a fold that stopped at the model would materialize
    # nothing.
    stmt = cp.node_statement(cp.apply_event_stream_folds(
        (cp.node_from_row("Object", row),),
        (cp.LifecycleEvent(seq=7, event_kind="", restatus_status="archived",
                           target_id="o-1", target_label="Object"),),
    )[0])
    assert stmt.params["props"]["status"] == "archived"


def test_a_restatus_is_applied_unguarded_within_the_replay():
    """A `restatus` is NOT subject to the connector fold's terminal latch.

    The live fold applies a state op as `SET n += $state` with NO terminal guard
    (`projection/__init__.py`, `_ENTITY_MUTATION_STATE_OPS`), while the
    connector/pack fold's every `SET` carries `AND (o.status IS NULL OR NOT
    (o.status IN $excluded))`. Within the replay that difference is real and this
    is the only test that reaches it: a PACK fold writes a TERMINAL word
    (`archive` → `archived`, the shape `_terminal_index` exists for) and a later
    `resume` is refused by the latch — but a `restatus` after it still moves the
    node, because it is the caller's own write.

    ⚠️ SCOPE, because the first draft of this test exercised neither half: the
    earlier fixture chained `github.issue.closed` → `completed`, and `completed`
    is NOT in `commit_ops.OBJECT_TERMINAL_STATUSES`, so a guarded `restatus` arm
    passed it and the docstring's claim was untested. The preconditions here are
    the pack fold's terminal latch and then the `restatus`. The CARRIER-derived
    terminal case is different and deliberately guarded — see
    `test_a_carried_supersession_beats_an_earlier_restatus`.
    """
    index = _terminal_index("archived")
    row = {"id": "o-2", "name": "deal-2", "object_kind": "venture:tranche"}

    def folded(events):
        return cp.apply_event_stream_folds(
            (cp.node_from_row("Object", row),), events, index=index)[0]

    # The pack fold writes a TERMINAL word, then a later pack fold is latched
    # out — the live fold's state machine.
    latched = folded((
        cp.LifecycleEvent(seq=1, event_kind="archive", object_name="deal-2"),
        cp.LifecycleEvent(seq=2, event_kind="resume", object_name="deal-2"),
    ))
    assert latched.props.get("status") == "archived", (
        "a pack fold's terminal word was resurrected — the replay lost the "
        "live fold's per-event terminal guard"
    )

    # …and a `restatus` after it still moves the node, as it does live.
    revived = folded((
        cp.LifecycleEvent(seq=1, event_kind="archive", object_name="deal-2"),
        cp.LifecycleEvent(seq=2, event_kind="", restatus_status="live",
                          target_id="o-2", target_label="Object"),
    ))
    assert revived.props.get("status") == "live", (
        "a `restatus` was refused by the terminal latch — the live fold applies "
        "a state op unguarded (`SET n += $state`), so the rebuild would leave "
        "this node terminal where the graph un-terminated it"
    )


def test_a_terminal_status_latches_the_STAGE_arms_of_the_replay_too():
    """`live ≡ rebuilt` on the POSITION axis: the STATUS latch binds both arms.

    The live fold has TWO latches and applies them on BOTH of its routes —
    `apply_stage_fold`'s own (`isClosed` / a terminal current STAGE) and the
    STATUS-terminal one (`entities.py::_fold_object_status` returns False when
    the stored `status` is terminal, on the declared-stage arm and the built-in
    arm alike).

    The replay kept only the first on its stage arms (the status arm already
    carried `if not _is_terminal_object_word(status)`), so a stream that made the row
    terminal mid-flight — a `restatus` record, the order-blind window this
    module already documents — was REFUSED a stage move live and GIVEN one by a
    rebuild: the rebuilt Object held `pipelineStageId='done'` the graph never
    wrote. #11824 S0 made that shape ordinary (a `deprecated` write touches no
    stage prop), so the rebuild must answer what the graph answers.

    The control is the second half: without the terminal `restatus` the same
    stream DOES advance the stage — so a red here cannot be satisfied by
    suppressing the fold altogether.
    """
    row = {"id": "o-latch", "name": "issue-latch", "object_kind": "issue",
           "status": "live"}

    def folded(events):
        return cp.apply_event_stream_folds(
            (cp.node_from_row("Object", row),), events)[0]

    latched = folded((
        cp.LifecycleEvent(seq=1, event_kind="", restatus_status="deprecated",
                          target_id="o-latch", target_label="Object"),
        cp.LifecycleEvent(seq=2, event_kind="github.issue.closed",
                          object_name="issue-latch"),
    ))
    assert latched.props.get("status") == "deprecated", latched.props
    assert "pipelineStageId" not in latched.props, (
        "a rebuild moved a stage on a row the live fold refuses (its `status` "
        f"is terminal): {latched.props!r}")

    control = folded((
        cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                          object_name="issue-latch"),
    ))
    assert control.props.get("pipelineStageId") == "done", (
        "control: with no terminal status the same fold must still advance the "
        f"stage — otherwise the assertion above proves nothing: {control.props!r}")


def test_the_terminal_status_latch_binds_the_DECLARED_stage_arm_too():
    """The declared/pack arm of the same latch — a SEPARATE arm, so separate pin.

    `apply_event_stream_folds` has TWO stage arms (a pack's declared `stage:`
    target, and the built-in core work-item fold) and each carries its own
    `if not _is_terminal_object_word(status)`. The test above exercises the BUILT-IN
    arm only (`github.issue.closed`), and it was measured that deleting the
    declared arm's conjunct reds NOTHING there — so without this row the fix is
    one `if True:` from silently returning, on the arm the shipped packs
    actually use (`packs/venture` folds `disbursement` to `stage: released`,
    a `slot: terminal` stage).

    Mutant: `if not _is_terminal_object_word(status):` -> `if True:` at the
    `fold_target.axis == FOLD_AXIS_STAGE` branch.
    """
    from tortoise.status_folds import FOLD_AXIS_STAGE, FoldTarget, StatusFoldIndex

    pipe = {
        "defaultStage": "contact",
        "stages": [
            {"id": "contact", "label": "Contact", "order": 0, "slot": "entry"},
            {"id": "released", "label": "Released", "order": 1,
             "slot": "terminal", "outcome": "completed"},
        ],
    }
    index = StatusFoldIndex()
    index.by_event = {"disbursement": [
        FoldTarget("venture:tranche", FOLD_AXIS_STAGE, "released")]}
    index.pipelines_by_kind = {"venture:tranche": pipe}
    index.lifecycle_kinds = frozenset({"venture:tranche"})
    index.kind_forms = frozenset({"venture:tranche", "tranche"})

    row = {"id": "t-latch", "name": "tranche-a", "object_kind": "tranche",
           "status": "live"}

    def folded(events):
        return cp.apply_event_stream_folds(
            (cp.node_from_row("Object", row),), events, index=index)[0]

    latched = folded((
        cp.LifecycleEvent(seq=1, event_kind="", restatus_status="deprecated",
                          target_id="t-latch", target_label="Object"),
        cp.LifecycleEvent(seq=2, event_kind="disbursement",
                          object_name="tranche-a"),
    ))
    assert latched.props.get("status") == "deprecated", latched.props
    assert "pipelineStageId" not in latched.props, (
        "the DECLARED stage arm moved a stage on a row the live fold refuses "
        f"(its `status` is terminal): {latched.props!r}")

    control = folded((
        cp.LifecycleEvent(seq=1, event_kind="disbursement",
                          object_name="tranche-a"),
    ))
    assert (control.props.get("pipelineStageId"),
            control.props.get("isClosed")) == ("released", True), (
        "control: with no terminal status the declared fold must still advance "
        f"the stage — otherwise the assertion above proves nothing: "
        f"{control.props!r}")


def test_a_birth_record_cannot_resurrect_a_terminal_the_graph_holds():
    """Review P1: the birth arm must not overwrite a TERMINAL it finds held.

    MEASURED on the reviewed head (`92ed5d1b5`, and still live at `952e30fa7` —
    the head this pin lands on): the `restatus` leg is UNGUARDED by design (it is
    the caller's own `SET n += $state`), and the birth arm then assigned
    `status = event.birth_status` UNCONDITIONALLY — so
    `[restatus(seq 5,'archived'), birth(seq 9,'live')]` rebuilt **`live`** while
    the live graph holds **`archived`**: seq 9 is a RE-MENTION, so
    `_upsert_object` took the ON MATCH arm, which writes no `status`
    (`projection/entities.py`).

    ⛔ That is #9974's own harm, re-opened by the leg added to close it: a
    rebuilt status of `live` is admitted by `live._terminal_excluded` as CURRENT
    and its name resolves through `entity_identity.resolve_entity_id`. It is NOT
    the benign "absent reads LIVE" flavour — the arm actively asserts CURRENT.
    ⚠️ The value has to be STATED to land here: `sdk._entity_door_props` used to
    seed `status='live'` on every create, and #9974 R1 (#10524) DELETED that
    fabrication, so the route is now a caller-supplied
    `create_object(..., status='live')` or a pre-R1 journal — narrower, and still
    reachable. Reachability of the RE-MENTION is ordinary either way: the first
    journaled creation record is a re-mention whenever the node pre-existed the
    journal (name stub, explicit `id=`, pre-#3590 graph, partial replay from
    `start_seq`), and `_upsert_object` then takes the ON MATCH arm, which writes
    no `status` (`projection/entities.py`).

    MEASURED without the latch (`if not _is_terminal_object_word(status)`): the first
    assertion below reads `'live'`.
    """
    obj = cp.node_from_row("Object", {"id": "o-1", "name": "Acme",
                                      "object_kind": "other"})
    rebuilt = cp.apply_event_stream_folds([obj], [
        cp.LifecycleEvent(seq=5, event_kind="", restatus_status="archived",
                          target_id="o-1", target_label="Object"),
        cp.LifecycleEvent(seq=9, event_kind="ObjectRegistered", is_birth=True,
                          birth_status="live", target_id="o-1",
                          target_label="Object"),
    ])[0]
    assert rebuilt.props.get("status") == "archived", (
        f"the birth arm resurrected a terminal node ({rebuilt.props!r}) — the "
        "graph holds 'archived' because a re-mention takes ON MATCH and writes "
        "no status, so a rebuilt superseded Object answers as CURRENT and its "
        "name resolves"
    )

    # ⛔ The latch must NOT degrade into "ignore the birth arm". A NON-terminal
    # pre-birth fold is still displaced by the creation record (review round 6's
    # case): an id that did not pre-exist folded nothing live, so the creation
    # record is the write that made the node. This half is the POSITIVE sibling
    # the absence-only pins lacked: a mutant that stops ASSIGNING the birth value
    # (`if not birth_seen: birth_seen = True`, no write) leaves this assertion
    # reading `live` and reds it — MEASURED. ⚠️ It does NOT pin
    # `_BIRTH_EVENT_LABELS`: this test synthesises `LifecycleEvent(is_birth=True)`
    # directly and `apply_event_stream_folds` never consults that table, so
    # emptying it leaves this test green too. The table's own pin is
    # `test_the_birth_event_labels_are_the_one_home_creation_map` (review P2).
    still = cp.apply_event_stream_folds([obj], [
        cp.LifecycleEvent(seq=1, event_kind="", restatus_status="live",
                          target_id="o-1", target_label="Object"),
        cp.LifecycleEvent(seq=2, event_kind="ObjectRegistered", is_birth=True,
                          birth_status="archived", target_id="o-1",
                          target_label="Object"),
    ])[0]
    assert still.props.get("status") == "archived", (
        f"the terminal latch became 'ignore the birth arm' ({still.props!r}) — a "
        "NON-terminal pre-birth fold must still be displaced by the creation "
        "record, or the round-6 fix is undone"
    )


def test_the_restatus_fold_cannot_cross_the_label_on_a_shared_id():
    """An id-keyed state op folds only onto its OWN label's node.

    Ids are per-label, not global, so the SAME id can name an `:Object` and a
    `:Subject` at once — and the fold's `target_label` check is what keeps a
    state op off the other family's node. (A `restatus` record carries no `name`
    at all, so "matched on name" is not a reachable failure mode here; the
    collision the fixture builds is.) The label is carried for exactly that
    reason.
    """
    obj = cp.node_from_row("Object", {"id": "x-3", "name": "acme"})
    # ⛔ The SAME id on both labels. With distinct ids, `by_id.get(node.key)` is
    # already None for the Subject and deleting the label filter leaves this test
    # green — the filter would be decoration. Ids are per-label, so a collision is
    # exactly the shape it exists for.
    subj = cp.node_from_row("Subject", {"id": "x-3", "name": "acme"})
    event = cp.LifecycleEvent(seq=1, event_kind="", restatus_status="archived",
                              target_id="x-3", target_label="Object")
    folded = cp.apply_event_stream_folds((obj, subj), (event,))
    by_label = {n.label: n for n in folded}
    assert by_label["Object"].props.get("status") == "archived"
    # ⚠️ This assertion is only reachable because `Subject` is an
    # EVENT_STREAM_FOLDS member (it joined at #9974), AND the fixture gives both
    # labels the same id — with distinct ids the `by_id` lookup is already empty
    # for the Subject and deleting the label filter would leave this green.
    assert "status" not in by_label["Subject"].props, (
        "the restatus leaked onto the :Subject that shares the id — the fold "
        "ignored `target_label`"
    )
    # A restatus naming an id the view does not hold touches nothing.
    absent = cp.apply_event_stream_folds(
        (subj,),
        (cp.LifecycleEvent(seq=1, event_kind="", restatus_status="archived",
                           target_id="x-999", target_label="Object"),))
    assert "status" not in absent[0].props


def test_an_id_only_supersession_is_derived_not_left_live():
    """#9974's own shape, on the carrier the record writes for it.

    The record does NOT always carry `supersededBy`. An id-only (legacy §6b)
    `ObjectSuperseded` — still replayed, and pinned by
    `test_status_projection.py::test_rebuild_all_legacy_6b_id_only_shape_supersedes`
    (#2164/#2193) — folds `status='superseded'` with `supersededBy=''`, and the
    mutation writes `superseded_at` ALONE:

        UPDATE public.object SET superseded_at = %s …          (no supersedes_by)

    So a derivation reading `supersededBy` only derives NOTHING here, and the
    entity is materialized without a `status` — which `_terminal_excluded` reads
    as LIVE. That is #9974 itself, unfixed on a shape the record still emits.
    The sources are therefore BOTH PRIMARY carriers, as alternatives.
    """
    for label in ("Object", "Subject"):
        node = _node(label, {"id": "x-1", "name": "acme",
                             "superseded_at": "2026-01-01T00:00:00Z"})
        assert node.props.get("status") == "superseded", (
            f"an id-only supersession left the rebuilt :{label} with no status "
            "— the record carries `superseded_at`, so this is #9974 again"
        )
    # …and the value reaches the STATEMENT, not only the model.
    stmt = cp.node_statement(_node("Object", {
        "id": "o-4", "name": "acme", "superseded_at": "2026-01-01T00:00:00Z"}))
    assert stmt.params["props"]["status"] == "superseded"


def test_the_derivation_is_pinned_to_the_folds_own_lifecycle_writes():
    """A `status` derivation is only sound while the fold writes the CARRIERS.

    `DERIVED_FROM_RECORD` infers `status='superseded'` from a supersession
    carrier. That inference holds only because the folds write `status`
    together with those carriers — so this pin reads the fold's clauses and the
    mutation builders, and reds if any half moves. Source-parsed for the same
    reason as the `FOLD_ON_CREATE_DEFAULTS` pin: a live graph cannot guard the
    DB-free lane.
    """
    fold = _fold_source()
    # Object: the blind (replay) clause writes status AND supersededBy together.
    assert re.search(r"SET o\.status='superseded', o\.supersededBy=\$sb", fold), (
        "`_fold_object_superseded` no longer writes status and supersededBy in "
        "one clause — DERIVED_FROM_RECORD's inference is no longer sound"
    )
    # The CAS'd live arm keeps the pair together too (both arms are
    # `CASE WHEN live`, so a node is never given one without the other).
    assert re.search(r"SET o\.status = CASE WHEN live THEN 'superseded'", fold), (
        "`_fold_object_superseded`'s CAS arm changed shape — re-derive the "
        "status/supersededBy pairing, do not guess"
    )
    # The fold sets status UNCONDITIONALLY on `supersedes_by` (it is $sb, which
    # may be ''), which is why a blank successor is still a supersession and the
    # id-only shape needs the `supersededAt` carrier rather than a blank check.
    assert re.search(r"supersededBy=\$sb", fold), (
        "the fold no longer binds supersededBy to the raw $sb — a blank-"
        "successor supersession may have become conditional; re-derive"
    )
    # Subject: `commit_ops` builds ONE state map carrying both keys, and the
    # generic `SET s += $s` fold applies it atomically.
    #
    # ⛔ THE VALUE IS AN IDENTIFIER, NOT A LITERAL NAME (conflict-sweep lane F).
    # This pin used to spell `supersededBy": supersedes_by`, and #12120
    # deliberately changed that value to `_stored_successor` — the successor's
    # STORED spelling rather than the record's, so every RAW name-keyed reader
    # (audit 4b/4c, assembly's visible-successor probe, the renderer) can resolve
    # it. The property this pin exists for is "both keys in ONE map", which the
    # change preserves; spelling the old variable made the pin fail on a correct
    # fix, which is a stale pin rather than a regression.
    ops = (REPO_ROOT / "tortoise" / "commit_ops.py").read_text()
    assert re.search(
        r'state = \{"status": "superseded", "supersededBy": \w+[,\n]', ops
    ), (
        "`commit_ops._apply_subject_supersession` no longer journals status and "
        "supersededBy in ONE state map — the Subject derivation lost its carrier"
    )
    # …and the #12120 half, pinned separately so it cannot silently revert: the
    # value must be the STORED spelling, not the record's.
    assert re.search(
        r'state = \{"status": "superseded", "supersededBy": _stored_successor,',
        ops,
    ), (
        "`_apply_subject_supersession` stopped recording the SUCCESSOR's stored "
        "spelling (#12120) — raw name-keyed readers of `supersededBy` can no "
        "longer resolve it"
    )
    # The MUTATION path is the record's second writer, and it is the one that
    # produces `superseded_at` with NO `superseded_by` (an id-only event). Pin
    # that shape, because it is the carrier the derivation nearly missed.
    from tortoise.record_projection import mutations_for
    id_only = mutations_for(
        {"type": "ObjectSuperseded", "ts": "2026-01-01T00:00:00Z", "id": "o-1"},
        org_id="o", graph_id="g",
    )
    sql = " ".join(s.sql for s in id_only)
    assert "superseded_at" in sql and "superseded_by" not in sql, (
        "an id-only ObjectSuperseded no longer writes `superseded_at` alone — "
        "if it started writing `superseded_by` the two carriers converged and "
        "this pin (and the id-only test) must be re-derived"
    )
    # The scope of the table is asserted, so adding a member without this
    # review is a red rather than a silent widening of what the cache invents.
    assert {label: tuple(member[0] for member in members)
            for label, members in cp.DERIVED_FROM_RECORD.items()} == {
        "Object": ("status",), "Subject": ("status",)
    }, (
        "DERIVED_FROM_RECORD gained or lost a derived property — every member "
        "must be a §2.6 DERIVED name with a PRIMARY carrier, and each needs its "
        "own pin"
    )
    # …and every member must read the record's whole OR-predicate, both PRIMARY
    # carriers (§2.6: `supersededBy` and `supersededAt`). A one-carrier member
    # resurrects the shape that carrier does not cover.
    assert {label: tuple(member[1] for member in members)
            for label, members in cp.DERIVED_FROM_RECORD.items()} == {
        "Object": (("supersededBy", "supersededAt"),),
        "Subject": (("supersededBy", "supersededAt"),),
    }, (
        "a DERIVED_FROM_RECORD member stopped covering BOTH PRIMARY "
        "supersession carriers — the record emits each alone (id-only legacy "
        "shape carries only superseded_at), so a one-carrier reading leaves "
        "#9974 open on the other"
    )


# ── 3d. the EVENT-STREAM half — the connector / pack lifecycle (#10198) ─────


def _lifecycle(name, event_kind, seq, **kw):
    """One record-sourced `EventRecorded`, reduced to the fold's inputs."""
    return cp.LifecycleEvent(seq=seq, event_kind=event_kind,
                             object_name=name, **kw)


def _assert_folded_stage(props: dict, stage: str, *, closed: bool,
                         outcome: str = "") -> None:
    """#11824 S0: a connector fold advances the CORE work-item PIPELINE STAGE.

    One helper because ten record-replay pins assert the same two facts, and the
    pair is the whole point of the slice: the fold used to write `in_progress` /
    `completed` as `Object.status` — POSITION words on the LIFECYCLE axis, which
    the four-word vocabulary can no longer hold (design §3.2) — so the stage is
    now where the position lives, and `status` must be UNTOUCHED by the fold.

    The `status` half is asserted, not merely omitted, because a rebuilt graph
    carrying a position word as a status is exactly the defect this removes — and
    a silent regression there would read as CURRENT to every reader.
    """
    assert "status" not in props, (
        f"the connector fold wrote a LIFECYCLE status: {props!r}")
    assert props.get("pipelineStageId") == stage, props
    assert props.get("pipelineStageKey") == "core:workitem", props
    assert props.get("isClosed") is closed, props
    assert props.get("pipelineOutcome") == outcome, props


def test_the_record_folds_a_connector_lifecycle_onto_the_objects_status():
    """#10198 — the connector work-item state IS reconstructible, from the stream.

    MEASURED before this change, on a live engine: a `github.issue.closed`
    Object held `status='completed'`, and the node `rebuild_from_record`
    materialised carried NO `status` — which `live._terminal_excluded` reads as
    LIVE (its documented legacy-node rule), so the work item came back CURRENT
    after a rebuild. `reconciliation` then reported a PERMANENT
    `field_mismatches` on `status` for every tenant with connector work items: a
    declared partial signal that is always on is worthless (#10017 R2's shape).

    No `public.object` row carries the vocabulary — it is declared by packs at
    RUNTIME (`status_folds`) — which is why this reads the record's own EVENT
    STREAM and why it lives in `cache_projection.EVENT_STREAM_FOLDS` rather than
    in `DERIVED_FROM_RECORD` (a COLUMN table).
    """
    obj = _node("Object", {"id": "o-1", "name": "issue-1",
                           "object_kind": "issue"})
    folded = cp.apply_event_stream_folds(
        [obj], [_lifecycle("issue-1", "github.issue.closed", 1)])
    # ⚠️ #11824 S0: this used to assert `props["status"] == "completed"`. The
    # assertion moved to the STAGE (see `_assert_folded_stage`) because
    # `completed` is a position, and the reason #10198 existed is unchanged — a
    # rebuild must reproduce what the live fold wrote, on whichever axis it wrote
    # it.
    _assert_folded_stage(folded[0].props, "done", closed=True, outcome="completed")
    # …and the value reaches the STATEMENT, not only the model: an assertion
    # over `RecordNode.props` would pass while `node_statement` dropped it.
    _assert_folded_stage(cp.node_statement(folded[0]).params["props"], "done",
                         closed=True, outcome="completed")
    # An Object the stream does not NAME is untouched — the fold is keyed on the
    # name the live fold MATCHes, never on "every Object in the view".
    other = _node("Object", {"id": "o-2", "name": "issue-2",
                             "object_kind": "issue"})
    assert "pipelineStageId" not in cp.apply_event_stream_folds(
        [other], [_lifecycle("issue-1", "github.issue.closed", 1)])[0].props


def test_a_carried_stable_id_folds_the_one_object_not_every_same_named_carrier():
    """#16224: the record-replay coordinate `target_object_id` pins a connector
    close to ONE Object by id — a same-named manual `pm:issue` stays untouched.

    Two Objects share the display name `example/widgets-2#7`: the imported issue
    carries the stable id `github-issue-example/widgets-2-7` while a manual
    `pm:issue` mints an opaque id. The close event carries `target_object_id`,
    so the replay folds ONLY the imported Object by id — never the name-matched
    carrier (the live fold's id-address rule, replayed).
    """
    imported = cp.node_from_row(
        "Object", {"id": "github-issue-example/widgets-2-7",
                   "name": "example/widgets-2#7", "object_kind": "pm:issue",
                   "props": {}})
    manual = cp.node_from_row(
        "Object", {"id": "manual-1", "name": "example/widgets-2#7",
                   "object_kind": "pm:issue", "props": {}})
    close = cp.LifecycleEvent(
        seq=1, event_kind="github.issue.closed",
        object_name="example/widgets-2#7",
        target_object_id="github-issue-example/widgets-2-7")
    folded = cp.apply_event_stream_folds((imported, manual), (close,))
    by_key = {n.key: n.props for n in folded}
    _assert_folded_stage(
        by_key["github-issue-example/widgets-2-7"], "done",
        closed=True, outcome="completed")
    assert "pipelineStageId" not in by_key["manual-1"], (
        "the same-named manual `pm:issue` was folded by the imported issue's "
        "close — `target_object_id` must pin the fold to the imported Object")


def test_a_lone_position_terminal_carrier_is_reopened_by_a_legacy_reopen_event():
    """#16224 review 6: live's `_reopen_targets_closed` arm is mirrored.

    A single registered closed incarnation (isClosed/terminal slot, status not
    terminal) is reopened by a legacy `github.issue.reopened` event even with no
    live holder — the live fold explicitly makes that name reachable.
    """
    terminal = cp.node_from_row(
        "Object", {"id": "github-issue-r-7", "name": "repo#7",
                   "object_kind": "pm:issue", "props": {
                       "isClosed": True, "pipelineSlot": "terminal",
                       "pipelineStageId": "done",
                       "pipelineKey": "core:workitem"}})
    reopen = cp.LifecycleEvent(seq=1, event_kind="github.issue.reopened",
                               object_name="repo#7")
    folded = cp.apply_event_stream_folds((terminal,), (reopen,))
    _assert_folded_stage(folded[0].props, "in_progress", closed=False)


def test_replay_liveness_matches_strict_boolean_position_and_outdated_status():
    """#16224 review 6: strict boolean `isClosed`/`outdated` and `outdated`
    status match the live predicate (`coalesce(n.isClosed, false) = false`).

    A non-boolean `1` and a terminal-excluded status word make a carrier
    non-live, so a legacy close folds only the truly live same-named carrier.
    """
    not_live = cp.node_from_row(
        "Object", {"id": "o-not-live", "name": "repo#7",
                   "object_kind": "pm:issue", "props": {"isClosed": 1}})
    live = cp.node_from_row(
        "Object", {"id": "o-live", "name": "repo#7",
                   "object_kind": "pm:issue", "props": {}})
    close = cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                              object_name="repo#7")
    folded = cp.apply_event_stream_folds((not_live, live), (close,))
    by_key = {n.key: n.props for n in folded}
    _assert_folded_stage(by_key["o-live"], "done", closed=True,
                         outcome="completed")
    assert "pipelineStageId" not in by_key["o-not-live"], (
        "a non-boolean isClosed=1 carrier was treated as live")
    # Falsy non-booleans (`0`, `0.0`, `""`) are ALSO not strict boolean false
    # under the live Cypher predicate (`coalesce(n.isClosed, false) = false`).
    for falsy in (0, 0.0, ""):
        zero = cp.node_from_row(
            "Object", {"id": "o-zero", "name": "solo#7",
                       "object_kind": "pm:issue",
                       "props": {"isClosed": falsy}})
        solo = cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                                 object_name="solo#7")
        folded_zero = cp.apply_event_stream_folds((zero,), (solo,))
        assert "pipelineStageId" not in folded_zero[0].props, (
            f"isClosed={falsy!r} was treated as live")
    # A status in TERMINAL_EXCLUDED_STATUSES but not the Object word list
    # (`outdated`) is non-live to the resolver too.
    outdated = cp.RecordNode(
        label="Object", key="o-outdated",
        props={"id": "o-outdated", "name": "solo#7",
               "object_kind": "pm:issue", "status": "outdated"})
    close_solo = cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                                   object_name="solo#7")
    folded_solo = cp.apply_event_stream_folds((outdated,), (close_solo,))
    assert "pipelineStageId" not in folded_solo[0].props, (
        "a status='outdated' carrier was folded by a legacy name event")


def test_an_id_pinned_event_does_not_fold_a_same_named_carrier_via_repeated_about():
    """#16224 review 6: live `_targets()` skips `about == object_name`.

    An id-pinned event whose `about_entities` repeats its display name must not
    hand a same-named live carrier to the pack-declared fold.
    """
    from tortoise.status_folds import StatusFoldIndex

    index = StatusFoldIndex()
    index.by_event = {"disbursement": [("venture:tranche", "released")]}
    index.statuses_by_kind = {"venture:tranche": ("pending", "released")}
    index.lifecycle_kinds = frozenset(index.statuses_by_kind)
    index.kind_forms = frozenset({"venture:tranche", "tranche"})
    target = cp.node_from_row(
        "Object", {"id": "github-issue-r-7", "name": "repo#7",
                   "object_kind": "tranche",
                   "props": {"isClosed": True, "pipelineSlot": "terminal"}})
    manual = cp.node_from_row(
        "Object", {"id": "manual-1", "name": "repo#7",
                   "object_kind": "tranche", "props": {}})
    event = cp.LifecycleEvent(
        seq=1, event_kind="disbursement", object_name="repo#7",
        about_names=("repo#7",),
        target_object_id="github-issue-r-7")
    folded = cp.apply_event_stream_folds(
        (target, manual), (event,), index=index)
    by_key = {n.key: n.props for n in folded}
    assert by_key["github-issue-r-7"].get("status") == "released"
    assert "status" not in by_key["manual-1"], (
        "a repeated about name folded the same-named manual carrier")


def test_a_position_terminal_carrier_is_not_reopened_by_a_legacy_name_fold():
    """#16224 review 5: terminal-by-position carriers are excluded from
    legacy name-keyed folds and the fold is idempotent on re-fold.

    A closed-by-position imported Object (`isClosed`, terminal slot, `done`)
    and a live same-named manual Object share the name. A legacy
    `github.issue.reopened` resolves only the live carrier, exactly as the live
    resolver excludes terminal holders; re-folding the result must not then
    reopen the terminal carrier.
    """
    imported = cp.node_from_row(
        "Object", {"id": "github-issue-r-7", "name": "repo#7",
                   "object_kind": "pm:issue", "props": {
                       "isClosed": True, "pipelineSlot": "terminal",
                       "pipelineStageId": "done",
                       "pipelineKey": "core:workitem"}})
    manual = cp.node_from_row(
        "Object", {"id": "manual-1", "name": "repo#7",
                   "object_kind": "pm:issue", "props": {}})
    reopen = cp.LifecycleEvent(seq=1, event_kind="github.issue.reopened",
                               object_name="repo#7")
    once = cp.apply_event_stream_folds((imported, manual), (reopen,))
    by_key = {n.key: n.props for n in once}
    assert by_key["github-issue-r-7"].get("isClosed") is True
    assert by_key["github-issue-r-7"].get("pipelineStageId") == "done", (
        "a position-terminal carrier was reopened by a legacy name fold")
    assert by_key["manual-1"].get("isClosed") is not True, (
        "the live carrier was not reopened")
    twice = cp.apply_event_stream_folds(once, (reopen,))
    assert {n.key: dict(n.props) for n in twice} == {
        n.key: dict(n.props) for n in once}, (
        "the legacy name fold is not idempotent on re-fold")


def test_a_legacy_name_with_one_terminal_and_one_live_carrier_folds_the_live_one():
    """#16224 review 4: live/replay parity when a name has a terminal carrier.

    The live resolver excludes terminal holders, so a name held by one terminal
    and one live carrier resolves the live one. The replay's ambiguity count
    must match that rule or the two doors disagree.
    """
    terminal = cp.node_from_row(
        "Object", {"id": "github-issue-example/widgets-2-7",
                   "name": "example/widgets-2#7", "object_kind": "pm:issue",
                   "superseded_by": "newer",
                   "superseded_at": "2026-01-01T00:00:00Z", "props": {}})
    live = cp.node_from_row(
        "Object", {"id": "manual-1", "name": "example/widgets-2#7",
                   "object_kind": "pm:issue", "props": {}})
    close = cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                              object_name="example/widgets-2#7")
    folded = cp.apply_event_stream_folds((terminal, live), (close,))
    by_key = {n.key: n.props for n in folded}
    _assert_folded_stage(by_key["manual-1"], "done", closed=True,
                         outcome="completed")
    assert by_key["github-issue-example/widgets-2-7"].get("status") == \
        "superseded", (
        "the terminal carrier was rewritten by a legacy name fold")
    assert "pipelineStageId" not in by_key["github-issue-example/widgets-2-7"], (
        "the terminal carrier received the connector stage fold")


def test_a_stale_target_object_id_falls_back_to_name_on_replay():
    """#16224 review 3: replay mirrors the live stale-id fallback.

    The live fold trusts a carried id only when the Object exists
    (`_object_id_exists`) and otherwise falls back to name resolution. Replay
    must do the same: a stale id folds the uniquely-named Object, and an id
    that exists elsewhere in the population pins the fold to THAT Object (a
    same-named carrier is not folded by name).
    """
    obj = cp.node_from_row(
        "Object", {"id": "github-issue-example/widgets-2-7",
                   "name": "example/widgets-2#7", "object_kind": "pm:issue",
                   "props": {}})
    stale = cp.LifecycleEvent(
        seq=1, event_kind="github.issue.closed",
        object_name="example/widgets-2#7",
        target_object_id="github-issue-example/widgets-2-999")
    folded = cp.apply_event_stream_folds((obj,), (stale,))
    _assert_folded_stage(folded[0].props, "done", closed=True,
                         outcome="completed")
    # …the id names a DIFFERENT Object in the population: it must fold that
    # one, never the same-named one by name.
    target = cp.node_from_row(
        "Object", {"id": "github-issue-example/widgets-2-9",
                   "name": "example/widgets-2#9-renamed",
                   "object_kind": "pm:issue", "props": {}})
    pinned = cp.LifecycleEvent(
        seq=2, event_kind="github.issue.closed",
        object_name="example/widgets-2#7",
        target_object_id="github-issue-example/widgets-2-9")
    folded2 = cp.apply_event_stream_folds((obj, target), (pinned,))
    by_key = {n.key: n.props for n in folded2}
    assert "pipelineStageId" not in by_key[obj.key], (
        "an existing targetObjectId naming another Object still folded a "
        "same-named carrier by name")
    _assert_folded_stage(by_key[target.key], "done", closed=True,
                         outcome="completed")


def test_an_id_pinned_close_folds_the_object_even_when_the_display_name_differs():
    """#16224: the stable id is the coordinate, not the display name.

    An event whose `object` name no longer matches the Object's current name
    still folds by `target_object_id` — so deleting the `matches_by_id` arm of
    `apply_event_stream_folds` reddens this leg while name-keyed folding would
    silently miss the rename.
    """
    imported = cp.node_from_row(
        "Object", {"id": "github-issue-example/widgets-2-7",
                   "name": "example/widgets-2#7 (renamed)",
                   "object_kind": "pm:issue", "props": {}})
    close = cp.LifecycleEvent(
        seq=1, event_kind="github.issue.closed",
        object_name="example/widgets-2#7",
        target_object_id="github-issue-example/widgets-2-7")
    folded = cp.apply_event_stream_folds((imported,), (close,))
    _assert_folded_stage(folded[0].props, "done", closed=True,
                         outcome="completed")


def test_a_legacy_name_keyed_close_refuses_an_ambiguous_name_on_replay():
    """#16224: a pre-fix record with no `targetObjectId` must not fold every
    same-named carrier on replay.

    The live fold refuses an ambiguous name (`resolve_fold_name`); the replay
    must match that fail-closed direction instead of closing both the imported
    Object and the unrelated manual `pm:issue`.
    """
    imported = cp.node_from_row(
        "Object", {"id": "github-issue-example/widgets-2-7",
                   "name": "example/widgets-2#7", "object_kind": "pm:issue",
                   "props": {}})
    manual = cp.node_from_row(
        "Object", {"id": "manual-1", "name": "example/widgets-2#7",
                   "object_kind": "pm:issue", "props": {}})
    close = cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                              object_name="example/widgets-2#7")
    folded = cp.apply_event_stream_folds((imported, manual), (close,))
    for node in folded:
        assert "pipelineStageId" not in node.props, (
            f"{node.key}: a legacy ambiguous name was folded on replay "
            f"({node.props!r}) — the live fold refuses this name")
    # …and the refusal must not depend on the caller passing BOTH carriers:
    # every record door (single-row, batched, view) sees the same population.
    from tortoise import record_serve as rs

    imported_row = {"node_key": "github-issue-example/widgets-2-7",
                    "id": "github-issue-example/widgets-2-7",
                    "name": "example/widgets-2#7",
                    "object_kind": "pm:issue", "props": {}}
    manual_row = {"node_key": "manual-1", "id": "manual-1",
                  "name": "example/widgets-2#7",
                  "object_kind": "pm:issue", "props": {}}
    conn = _FilteringFakeConn({
        "object": [imported_row, manual_row],
        "journal_event": [{
            "seq": 1,
            "payload": {"type": "EventRecorded",
                        "eventKind": "github.issue.closed",
                        "object": "example/widgets-2#7"},
        }],
    })
    for oid in (imported_row["id"], manual_row["id"]):
        props = rs.read_node(conn, org_id="o", graph_id="g",
                             label="Object", key=oid)
        assert props is not None and "pipelineStageId" not in props, (
            f"read_node({oid}) folded a legacy ambiguous name: {props!r}")
    # Request only ONE carrier: the batch door must still refuse the
    # ambiguous name (its population fetch, not the requested row count,
    # decides).
    batch = rs.read_nodes_batch(conn, org_id="o", graph_id="g",
                                label="Object", keys=[imported_row["id"]])
    assert all("pipelineStageId" not in p for p in batch.values()), batch
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    assert all("pipelineStageId" not in n.props
               for n in view.nodes if n.label == "Object")


def test_a_target_object_id_event_is_read_by_the_single_row_and_batched_narrowing():
    """#16224 review 2: both read doors admit an id-pinned event.

    The event's display name (`...-old-name`) differs from the Object's current
    name, so ONLY the `targetObjectId` coordinate can select it. The same
    event must be returned by the UNBOUNDED statement (mapping the payload key
    into `LifecycleEvent.target_object_id`), the single-row narrowing
    (`read_node`), and the batched-key narrowing (`targets`/`target_ids`).
    """
    from tortoise import record_serve as rs

    oid = "github-issue-example/widgets-2-9"
    conn = _FakeConn({
        "object": [{"id": oid, "name": "example/widgets-2#9",
                    "object_kind": "pm:issue", "props": {}}],
        "journal_event": [{
            "seq": 1,
            "payload": {"type": "EventRecorded",
                        "eventKind": "github.issue.closed",
                        "object": "example/widgets-2#9-old-name",
                        "targetObjectId": oid},
        }],
    })
    # Unbounded statement: the payload key reaches `LifecycleEvent`.
    events = cp.read_lifecycle_events(conn, org_id="o", graph_id="g")
    assert [e.target_object_id for e in events] == [oid]
    # Single-row door: `read_node` narrows by the Object's CURRENT name and its
    # key, so only the targetObjectId clause admits this row.
    props = rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                         key=oid)
    assert props is not None
    _assert_folded_stage(props, "done", closed=True, outcome="completed")
    # Batched-key door.
    keyed = cp._lifecycle_events(conn.cursor(), org_id="o", graph_id="g",
                                 targets=["example/widgets-2#9"],
                                 target_ids=[oid])
    assert [e.target_object_id for e in keyed] == [oid]


def test_read_record_view_folds_the_event_stream_onto_the_object():
    """The fold is applied where the RECORD is read, so every door inherits it.

    Not only in the materializer: `reconciliation` and `record-restore` read the
    view, and a view whose `status` disagreed with the cache it is compared to
    would keep the permanent `field_mismatches` this issue exists to remove.
    """
    from datetime import UTC, datetime

    conn = _FakeConn({
        "source_history": [
            {"seq": 3, "event_type": "SourceCreated",
             "recorded_at": datetime(2026, 10, 28, tzinfo=UTC),
             "payload": {"id": "s-1", "url": "https://example.test/article"},
             "edit_key": "seq:3", "owner_id": "s-1"},
        ],
        "object": [{"id": "o-1", "name": "issue-1", "object_kind": "issue",
                    "props": {}}],
        "journal_event": [
            {"seq": 1, "event_kind": "github.issue.open",
             "object_name": "issue-1", "about_entities": None,
             "about_entities_camel": None},
            {"seq": 2, "event_kind": "github.issue.closed",
             "object_name": "issue-1", "about_entities": None,
             "about_entities_camel": None},
        ],
    })
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    obj = next(n for n in view.nodes if n.label == "Object")
    _assert_folded_stage(obj.props, "done", closed=True, outcome="completed")
    # The events ride the VIEW, so a caller that re-projects this view folds by
    # the same stream instead of by nothing (that is what `rebuild_from_record`
    # does — the application is idempotent).
    assert set(view.source_edits.values()) == {"s-1"}
    assert [e.seq for e in view.lifecycle_events] == [1, 2]
    assert cp.apply_event_stream_folds(
        view.nodes, view.lifecycle_events) == view.nodes



def _nested(seq, event, **envelope):
    """One record row as `ConversationMiner._emit_event` persists it (#5475).

    `record_projection._journal_row` stores the record minus `ENVELOPE_KEYS`,
    and `version` / `event` / `createdAt` are NOT envelope keys — so the durable
    payload nests the event and `payload ->> 'eventKind'` is NULL for it.
    """
    payload = {"version": "1.0", "type": "EventRecorded", "event": event,
               "createdAt": "2026-10-28T12:00:00Z"}
    payload.update(envelope)
    return {"seq": seq, "payload": payload}


def test_a_nested_envelope_event_still_folds_the_lifecycle():
    """One of the record's three writing doors nests the event (review P2).

    `mining.ConversationMiner._emit_event` builds
    `{"version", "type", "event": {…}, "createdAt"}` and writes it to the
    record; the LIVE fold unwraps it (`inner = event.get("event", event)`),
    so a record-side reader that read only the TOP level folded NOTHING for
    every mined event, silently — the guide "a rebuild folds by exactly the
    declaration a live write folds by" false for one of the production doors.

    The pre-fix reader returns no event at all here, so both the view fold and
    the single-row door (`read_node`) answer without a status.
    """
    from tortoise import record_serve as rs

    conn = _FakeConn({
        "object": [{"id": "o-1", "name": "issue-1", "object_kind": "issue",
                    "props": {}}],
        "journal_event": [
            _nested(1, {"eventKind": "github.issue.open",
                        "object": "issue-1"}),
            _nested(2, {"eventKind": "github.issue.closed",
                        "object": "issue-1"}),
        ],
    })
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    obj = next(n for n in view.nodes if n.label == "Object")
    _assert_folded_stage(obj.props, "done", closed=True, outcome="completed")
    assert "status" not in obj.props, (
        "a nested-envelope EventRecorded was dropped by the record-side reader "
        "— the live fold folds it")
    # …and the SINGLE-ROW door: its narrowing predicate is the second half of
    # the same bug (a nested payload matched neither `object` nor
    # `about_entities`, so the event never came back).
    assert [e.seq for e in cp.read_lifecycle_events(
        conn, org_id="o", graph_id="g", target="issue-1")] == [1, 2]
    _assert_folded_stage(
        rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                     key="o-1"), "done", closed=True, outcome="completed")
    # …and an unrelated target still narrows to nothing, so the unwrap did not
    # defeat the single-row filter.
    assert cp.read_lifecycle_events(
        conn, org_id="o", graph_id="g", target="issue-9") == ()


def test_the_fold_survives_a_one_shot_label_iterable():
    """`labels` is declared `Iterable`, so a GENERATOR must fold too (#10258).

    The single-Object gate on the event-stream fold used to read `set(labels)`
    AFTER the node loop had already drained the iterable. For the canonical
    generator caller — `(label for label in …)` — that set was EMPTY, the gate
    was `False`, and `lifecycle_events` came back `()`, so every
    connector-tracked Object lost its `status` and `live._terminal_excluded`
    read the ABSENT value as LIVE: exactly the #10198 defect this change
    exists to remove, with no raise, no log and no signal.

    Both production call sites pass a tuple, so this was latent rather than
    live — but the parameter is declared `Iterable` and the failure is silent,
    which is how it stays latent until it is not.
    """
    rows = {
        "object": [{"id": "o-1", "name": "issue-1", "object_kind": "issue",
                    "props": {}}],
        "journal_event": [
            {"seq": 1, "event_kind": "github.issue.open",
             "object_name": "issue-1", "about_entities": None,
             "about_entities_camel": None},
            {"seq": 2, "event_kind": "github.issue.closed",
             "object_name": "issue-1", "about_entities": None,
             "about_entities_camel": None},
        ],
    }
    tuple_view = cp.read_record_view(_FakeConn(rows), org_id="o", graph_id="g")
    gen_view = cp.read_record_view(
        _FakeConn(rows), org_id="o", graph_id="g",
        labels=(label for label in cp.NODE_TABLES))
    # The gate: the generator caller reads the SAME stream, not an empty one.
    assert [e.seq for e in gen_view.lifecycle_events] == [1, 2], (
        "the label iterable was consumed before the `Object` gate read it — "
        "a generator caller folds NO events, silently")
    # …and therefore the same folded state, on the same nodes.
    assert tuple(gen_view.nodes) == tuple(tuple_view.nodes)
    obj = next(n for n in gen_view.nodes if n.label == "Object")
    _assert_folded_stage(obj.props, "done", closed=True, outcome="completed")


def test_both_about_entities_spellings_are_preferred_not_unioned():
    """The live fold PREFERS one spelling; the reader must not union them.

    `entities.py` reads `inner.get("about_entities") or
    inner.get("aboutEntities") or []`, so a payload carrying BOTH with different
    contents folds only the snake_case list there. The pre-fix reader
    concatenated the two, folding Objects the live graph never touched — the
    same silent-divergence class as the nested envelope, in the same reader.
    """
    from tortoise.status_folds import StatusFoldIndex

    index = StatusFoldIndex()
    index.by_event = {"disbursement": [("venture:tranche", "released")]}
    index.statuses_by_kind = {"venture:tranche": ("pending", "released")}
    index.lifecycle_kinds = frozenset(index.statuses_by_kind)
    index.kind_forms = frozenset({"venture:tranche", "tranche"})

    conn = _FakeConn({
        "journal_event": [{"seq": 1, "payload": {
            "eventKind": "disbursement",
            "about_entities": ["snake"],
            "aboutEntities": ["camel"],
        }}],
    })
    events = cp.read_lifecycle_events(conn, org_id="o", graph_id="g")
    assert [e.about_names for e in events] == [("snake",)], (
        "the reader unioned the two `about_entities` spellings — the live fold "
        "prefers the snake_case one and never folds the camelCase list")
    snake = _node("Object", {"id": "t-1", "name": "snake",
                             "object_kind": "tranche"})
    camel = _node("Object", {"id": "t-2", "name": "camel",
                             "object_kind": "tranche"})
    folded = {n.props["name"]: n.props.get("status")
              for n in cp.apply_event_stream_folds([snake, camel], events,
                                                   index=index)}
    assert folded == {"snake": "released", "camel": None}, (
        f"the rebuild folded an Object the live fold never touched: {folded}")


def test_the_event_stream_fold_is_last_writer_by_journal_seq():
    """`seq` is the order, and the INPUT order must not matter.

    The live fold applies events in journal order; a rebuild that took the
    database's row order (or the caller's list order) would fold `open` after
    `closed` on a different day and call a closed issue `in_progress`.
    """
    obj = _node("Object", {"id": "o-1", "name": "issue-1",
                           "object_kind": "issue"})
    opened = _lifecycle("issue-1", "github.issue.open", 1)
    closed = _lifecycle("issue-1", "github.issue.closed", 2)
    for order in ((opened, closed), (closed, opened)):
        _assert_folded_stage(
            cp.apply_event_stream_folds([obj], order)[0].props, "done",
            closed=True, outcome="completed")
    reopened = _lifecycle("issue-1", "github.issue.reopened", 3)
    reopened_props = cp.apply_event_stream_folds([obj], [closed, reopened])[0].props
    # #11824 S0: the reopen is what makes the CLOSING fold target a terminal
    # STAGE rather than the lifecycle word `deprecated` — a stage is reopenable
    # (`apply_stage_fold`'s `reopen=True`), a lifecycle ending is not. So this
    # asserts the durable close is CLEARED, not merely that the stage moved.
    _assert_folded_stage(reopened_props, "in_progress", closed=False)


def test_a_lifecycle_declaring_kind_owns_its_state_not_the_connectors():
    """#2729's ownership contract, from the record side.

    A kind that declares `statuses` OWNS its state: the built-in connector fold
    must not silently re-label it (`github.issue.closed` -> `completed` is
    outside a tranche's declared vocabulary). The index is the PROJECTION's own
    (`_status_fold_index`), so a rebuild folds by the same declaration a live
    write folds by — and the builtin must still apply to a kind that declares no
    lifecycle.
    """
    from tortoise.status_folds import StatusFoldIndex

    index = StatusFoldIndex()
    index.by_event = {"disbursement": [("venture:tranche", "released")]}
    index.statuses_by_kind = {
        "venture:tranche": ("pending", "conditions-met", "released", "denied")}
    index.lifecycle_kinds = frozenset(index.statuses_by_kind)
    index.kind_forms = frozenset({"venture:tranche", "tranche"})

    tranche = _node("Object", {"id": "t-1", "name": "tranche-a",
                               "object_kind": "tranche"})
    folded = cp.apply_event_stream_folds(
        [tranche], [_lifecycle("tranche-a", "disbursement", 1)], index=index)
    assert folded[0].props["status"] == "released"
    assert "status" not in cp.apply_event_stream_folds(
        [tranche], [_lifecycle("tranche-a", "github.issue.closed", 1)],
        index=index)[0].props, (
        "the connector compatibility fold re-labelled a lifecycle-owning kind — "
        "one word, two incompatible lifecycles (#2725)")

    issue = _node("Object", {"id": "o-1", "name": "issue-1",
                             "object_kind": "issue"})
    folded = cp.apply_event_stream_folds(
        [issue], [_lifecycle("issue-1", "github.issue.closed", 1)],
        index=index)[0]
    # #11824 S0: the built-in half is a STAGE move now, so the ownership proof is
    # the same proof on the other axis — the declaring kind is not touched, and
    # the kind that declares nothing gets the core work-item stage.
    _assert_folded_stage(folded.props, "done", closed=True, outcome="completed")
    assert "status" not in folded.props, (
        "the built-in compatibility fold wrote a lifecycle status")

def test_an_about_entities_target_is_folded_but_not_the_builtin_half():
    """The live fold's asymmetry, reproduced exactly.

    A pack-declared fold is applied to any `about_entities` entry that is an
    Object of the declaring kind (the extraction pipeline emits events with
    `about_entities` and no `object`); the built-in connector fold reads the
    event's DECLARED `object` only (`if builtin_status is not None and name`).
    A rebuild that applied the connector fold to `about_entities` would write
    `completed` onto Objects the live graph never touched.
    """
    from tortoise.status_folds import StatusFoldIndex

    index = StatusFoldIndex()
    index.by_event = {"disbursement": [("venture:tranche", "released")]}
    index.statuses_by_kind = {"venture:tranche": ("pending", "released")}
    index.lifecycle_kinds = frozenset(index.statuses_by_kind)
    index.kind_forms = frozenset({"venture:tranche", "tranche"})

    tranche = _node("Object", {"id": "t-1", "name": "tranche-a",
                               "object_kind": "tranche"})
    assert cp.apply_event_stream_folds(
        [tranche],
        [cp.LifecycleEvent(seq=1, event_kind="disbursement",
                           about_names=("tranche-a",))],
        index=index)[0].props["status"] == "released", (
        "a declared fold stopped reaching an `about_entities` target")

    issue = _node("Object", {"id": "o-1", "name": "issue-1",
                             "object_kind": "issue"})
    assert "status" not in cp.apply_event_stream_folds(
        [issue],
        [cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                           about_names=("issue-1",))],
        index=index)[0].props, (
        "the built-in connector fold was applied to an `about_entities` target "
        "the live fold never touches")


def test_an_id_pinned_event_still_reaches_about_targets_and_skips_the_declared_name():
    """#16224 review 5 P3: id-pinned `about_names` keep the live asymmetry.

    A declared pack fold reaches an `about_entities` entry even when the event
    is pinned to another Object by `target_object_id` (the live fold builds its
    targets from `_targets()`: explicit id + each about name). An about entry
    equal to the event's own `object` is skipped — the live `_targets()` drops
    it because the explicit target already speaks — so a same-named node is
    never folded from the mention arm.
    """
    from tortoise.status_folds import StatusFoldIndex

    index = StatusFoldIndex()
    index.by_event = {"disbursement": [("venture:tranche", "released")]}
    index.statuses_by_kind = {"venture:tranche": ("pending", "released")}
    index.lifecycle_kinds = frozenset(index.statuses_by_kind)
    index.kind_forms = frozenset({"venture:tranche", "tranche"})

    tranche = _node("Object", {"id": "t-1", "name": "tranche-a",
                               "object_kind": "tranche"})
    pinned = _node("Object", {"id": "p-1", "name": "elsewhere",
                              "object_kind": "note"})
    reached = cp.apply_event_stream_folds(
        [tranche, pinned],
        [cp.LifecycleEvent(seq=1, event_kind="disbursement",
                           object_name="elsewhere",
                           target_object_id="p-1",
                           about_names=("tranche-a",))],
        index=index)
    assert {n.key: n.props for n in reached}["t-1"].get("status") == "released", (
        "an id-pinned event's `about_names` entry stopped reaching its declared "
        "fold target")

    victim = _node("Object", {"id": "v-1", "name": "dup-a",
                              "object_kind": "tranche"})
    skipped = cp.apply_event_stream_folds(
        [victim, pinned],
        [cp.LifecycleEvent(seq=1, event_kind="disbursement",
                           object_name="dup-a",
                           target_object_id="p-1",
                           about_names=("dup-a",))],
        index=index)
    assert "status" not in {n.key: n.props for n in skipped}["v-1"], (
        "an about mention equal to the event's own `object` folded a "
        "same-named node the live `_targets()` skips")


def test_a_superseded_object_is_never_resurrected_by_a_connector_event():
    """The terminal guard, which is the whole point of a lifecycle cache.

    Running it the other way would make a rebuild resurrect an Object the graph
    holds terminal — a dual-tracked work item superseded conversationally, then
    closed on GitHub, comes back as `completed` and visible in
    `recall_state`'s default view (the #2164/#3309 defect, re-opened on the
    record path).
    """
    obj = _node("Object", {"id": "o-1", "name": "issue-1",
                           "object_kind": "issue", "superseded_by": "v2"})
    assert obj.props["status"] == "superseded"
    folded = cp.apply_event_stream_folds(
        [obj], [_lifecycle("issue-1", "github.issue.closed", 1)])
    assert folded[0].props["status"] == "superseded"


def test_the_event_stream_fold_can_never_write_a_terminal_status():
    """The bound, stated as an invariant instead of a promise.

    ✅ THIS PARAGRAPH IS SUPERSEDED (#9974). It used to say the record carries
    no signal for a TERMINAL `restatus` (`deprecated`/`archived`/`retracted`) and
    that a rebuild therefore could not honour one the GRAPH set. That was true of
    the LAYER tables only: the value's carrier is the record's layer-1 history
    (`public.journal_event.payload -> 'state' -> 'status'`), which the cache now
    folds — see `EVENT_STREAM_FOLDS`' «A TERMINAL `restatus` IS honoured now» and
    `test_a_restatus_is_applied_unguarded_within_the_replay`. What SURVIVES here,
    and is what this test actually pins, is narrower: no BUILT-IN connector fold
    declares a terminal target, so the connector vocabulary alone can never write
    one.

    ⚠️ This test alone is NOT the guard, and reading it as one was the review's
    finding: it asserts over `BUILTIN_CONNECTOR_FOLDS` (the half with no
    terminal target, untouched by this change), so it passed unchanged on the
    pre-fix code. What actually protects a terminal Object is the PER-EVENT
    replay guard, asserted in
    `test_a_terminal_pack_fold_latches_instead_of_being_resurrected` — the half
    that CAN break it — and here the built-in half is kept only as the cheap
    catalogue check it always was.
    """
    from tortoise.commit_ops import OBJECT_TERMINAL_STATUSES
    from tortoise.pipeline import CORE_WORK_ITEM_PIPELINE
    from tortoise.status_folds import BUILTIN_CONNECTOR_FOLDS

    # ⚠️ #11824 S0 moved what this can assert, and the MOVE is the finding: the
    # built-in fold's targets are STAGE ids now, so "no built-in fold targets a
    # terminal STATUS word" became vacuously true (the values are not status
    # words at all). The invariant that still carries the original intent has two
    # halves, and both are asserted:
    #
    #   1. no built-in fold target is a terminal LIFECYCLE word — the connector
    #      vocabulary alone can never END an Object; and
    #   2. every target resolves in the declared core pipeline, and the CLOSING
    #      ones land on a TERMINAL SLOT — which is deliberate and is the reason
    #      this is safe at all: a terminal STAGE is reopenable
    #      (`advance_stage(..., reopen=True)`, exactly what
    #      `github.issue.reopened` does), while a lifecycle ending is final.
    #      Without (2) a closed issue could never be reopened.
    assert not (set(BUILTIN_CONNECTOR_FOLDS.values())
                & OBJECT_TERMINAL_STATUSES), (
        "a built-in connector fold now targets a TERMINAL Object status — the "
        "record has no carrier for that decision, and the built-in half folds "
        "on the event's declared `object`, so it would hide a terminal stage's "
        "reopen path")
    stages = {s["id"]: s for s in CORE_WORK_ITEM_PIPELINE["stages"]}
    for event, target in BUILTIN_CONNECTOR_FOLDS.items():
        assert target in stages, (
            f"{event!r} targets {target!r}, which the core work-item pipeline "
            f"does not declare — the fold would silently write nothing")
    for closing in ("pm:cardCompleted", "github.issue.closed"):
        assert stages[BUILTIN_CONNECTOR_FOLDS[closing]]["slot"] == "terminal", (
            f"{closing!r} must land on a TERMINAL stage — a close that does not "
            "close is a fold that folds nothing")


def _terminal_index(terminal_word: str):
    """A pack-shaped index whose fold targets a TERMINAL word (`archived`).

    `status_folds.validate_status_decl` admits this (it only requires the target
    to be one of the kind's declared `statuses`), so the fold must handle it —
    and the LIVE fold does, as a state machine: after `archive` writes
    `archived`, the guard `AND (o.status IS NULL OR NOT (o.status IN $excluded))`
    refuses the later `resume`.
    """
    from tortoise.status_folds import StatusFoldIndex

    index = StatusFoldIndex()
    index.by_event = {
        "archive": [("venture:tranche", terminal_word)],
        "resume": [("venture:tranche", "active")],
    }
    index.statuses_by_kind = {
        "venture:tranche": ("active", terminal_word)}
    index.lifecycle_kinds = frozenset(index.statuses_by_kind)
    index.kind_forms = frozenset({"venture:tranche", "tranche"})
    return index


def test_a_terminal_pack_fold_latches_instead_of_being_resurrected():
    """The live fold is a STATE MACHINE, not a last-writer pick (review P2).

    Live: `archive` writes `archived`, then the guarded `SET` refuses `resume`,
    so the Object stays terminal and out of `recall_state`'s default view. The
    pre-fix record-side fold took the LAST writer by `seq` and wrote `active` —
    a terminal Object RESURRECTED on rebuild, the #2164/#3309 class the live
    test `test_a_superseded_object_is_never_resurrected_by_a_connector_event`
    exists to prevent (that one only covers the `superseded` carrier).

    Both temporal orders are asserted, because the reverse one shows the other
    half of the divergence: the pre-fix fold could also HIDE an Object the graph
    presents as active (writing `archived` over a later `resume` is refused
    live, applied on rebuild).
    """
    from tortoise.commit_ops import OBJECT_TERMINAL_STATUSES

    tranche = _node("Object", {"id": "t-1", "name": "tranche-a",
                               "object_kind": "tranche"})
    for word in sorted(OBJECT_TERMINAL_STATUSES):
        index = _terminal_index(word)
        archive = _lifecycle("tranche-a", "archive", 1)
        resume = _lifecycle("tranche-a", "resume", 2)
        assert cp.apply_event_stream_folds(
            [tranche], [archive, resume], index=index)[0].props["status"] \
            == word, (
            f"a later event resurrected a terminal Object — live refuses the "
            f"write (`o.status IN $excluded`), so `{word}` must latch")
        # The reverse order: `resume` then `archive` ends terminal on BOTH paths.
        assert cp.apply_event_stream_folds(
            [tranche], [_lifecycle("tranche-a", "resume", 1),
                        _lifecycle("tranche-a", "archive", 2)],
            index=index)[0].props["status"] == word
    # …and a non-terminal fold still folds: the guard is on TERMINAL statuses,
    # not on "a fold already ran" (live overwrites `active` with `active`).
    index = _terminal_index("archived")
    assert cp.apply_event_stream_folds(
        [tranche], [_lifecycle("tranche-a", "resume", 1)],
        index=index)[0].props["status"] == "active"

    # …and a terminal status the ROW carries (a supersession) still stops the
    # whole replay, including a pack fold that would otherwise resurrect it.
    superseded = _node("Object", {"id": "t-2", "name": "tranche-b",
                                   "object_kind": "tranche",
                                   "superseded_by": "v2"})
    assert cp.apply_event_stream_folds(
        [superseded], [_lifecycle("tranche-b", "resume", 1)],
        index=index)[0].props["status"] == "superseded"


def test_the_fold_vocabulary_is_status_folds_one_home_and_not_a_copy():
    """`status_folds.py` is the ONE home (#2729); this module must READ it.

    Proven by MUTATION of the one home rather than by a text search: a second
    hand-written map here would keep answering `completed` after the real
    vocabulary moved, which is exactly how a value gets silently omitted from a
    reader (#2901).
    """
    from tortoise import status_folds

    obj = _node("Object", {"id": "o-1", "name": "issue-1",
                           "object_kind": "issue"})
    events = [_lifecycle("issue-1", "github.issue.closed", 1)]
    _assert_folded_stage(
        cp.apply_event_stream_folds([obj], events)[0].props, "done",
        closed=True, outcome="completed")
    with pytest.MonkeyPatch.context() as mp:
        # #11824 S0: the mutation is to ANOTHER DECLARED STAGE of the same core
        # pipeline (`todo`) rather than to an arbitrary word, because the target
        # is a stage id now and the fold correctly REFUSES a stage its
        # declaration does not carry — a mutation to a non-stage would prove the
        # read while failing the fold, which is not what this pins.
        mp.setitem(status_folds.BUILTIN_CONNECTOR_FOLDS,
                   "github.issue.closed", "todo")
        mutated = cp.apply_event_stream_folds([obj], events)[0].props
        assert mutated.get("pipelineStageId") == "todo", (
            "the record-side fold did not read `status_folds` at call time — it "
            "holds a copy of the vocabulary, which is the second home #10198 "
            "forbids")
    # …and its declared scope is pinned, so a widening is a red, not a drift.
    assert cp.EVENT_STREAM_FOLDS == {"Object": ("status",),
                                     "Subject": ("status",)}, (
        "EVENT_STREAM_FOLDS gained or lost a derived property — every member "
        "needs its own evidence that the record's event stream decides it. "
        "`Subject` joined at #9974: its `status` is the projection-owned cache "
        "`ONTOLOGY.md:424` reaches (\"Projection-owned since #1423 — the Subject "
        "twin of the Object status cache\"; §2.6 rules on the Object half), it "
        "reaches the record only through the same `state.status` write, and "
        "leaving it out left one of the two labels that carry the field "
        "divergent")


def test_the_record_read_door_answers_the_same_status_the_rebuild_writes():
    """`record_serve.read_node`'s "the same map a rebuild materializes" contract.

    Its own docstring promises the map a `rebuild_from_record` materializes; a
    read door that stopped at the Object ROW would answer a connector-tracked
    Object without the status the rebuild writes, i.e. two answers to one
    question — the split #9974 exists to remove.
    """
    from tortoise import record_serve as rs

    conn = _FakeConn({
        "object": [{"id": "o-1", "name": "issue-1", "object_kind": "issue",
                    "props": {}}],
        "journal_event": [
            {"seq": 1, "event_kind": "github.issue.closed",
             "object_name": "issue-1", "about_entities": None,
             "about_entities_camel": None},
        ],
    })
    props = rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                         key="o-1")
    assert props is not None
    _assert_folded_stage(props, "done", closed=True, outcome="completed")
    # …and it agrees with the rebuilt node, field for field — one map, not two.
    events = cp.read_lifecycle_events(conn, org_id="o", graph_id="g",
                                      target="issue-1")
    assert events, "the read door read no event at all"
    rebuilt = cp.apply_event_stream_folds(
        [cp.node_from_row("Object", {"id": "o-1", "name": "issue-1",
                                     "object_kind": "issue", "props": {}})],
        events,
    )[0]
    assert dict(props) == dict(rebuilt.props)


def test_a_status_carrying_rename_is_folded_not_just_a_bare_restatus():
    """The predicate is `state.status`, NOT `op='restatus'` (review P1).

    `_ENTITY_MUTATION_STATE_OPS` is `{rename, restatus, revise, supersede}` and
    the live fold applies every one as `SET n += $state`, while
    `classify_entity_mutation_op` labels the record by precedence
    (`supersededBy` > `name` > `status`). So `update_entity(obj, name='acme-2',
    status='archived')` journals an `op='rename'` record that CARRIES
    `state.status='archived'`. A reader filtering on the op label drops the
    value — and `never_store` means no layer table holds it — so the rebuild
    answers LIVE for an archived node.
    """
    sql = cp._LIFECYCLE_EVENTS_SQL
    assert "jsonb_typeof(payload -> 'state' -> 'status') = 'string'" in sql, (
        "the record reader no longer selects by the PAYLOAD — a status carried "
        "by a rename/revise record is invisible again"
    )
    assert "'restatus'" not in sql, (
        "the record reader filters on the op LABEL — `classify_entity_mutation_op` "
        "documents that a consumer wanting every status transition must NOT do that"
    )
    # …and the fold arms on the value, not on a synthesized kind.
    row = {"id": "o-8", "name": "acme-8", "object_kind": "service"}
    node = cp.apply_event_stream_folds(
        (cp.node_from_row("Object", row),),
        (cp.LifecycleEvent(seq=3, event_kind="", restatus_status="archived",
                           target_id="o-8", target_label="Object"),),
    )[0]
    assert node.props.get("status") == "archived"


def test_a_carried_supersession_beats_an_earlier_restatus():
    """The carrier is the row's FINAL state; the stream must not replay over it.

    `DERIVED_FROM_RECORD` derives `superseded` from `superseded_by`/
    `superseded_at` **as they stand now**, so it is not a seed the event stream
    may overwrite. Measured pre-fix: an Object created, un-terminated
    (`status='live'`) and then superseded folded back to `live` — the live graph
    holds `superseded`, and `live._terminal_excluded` then resolved the terminal
    entity's name again, which is #9974's own consequence.
    """
    row = {"id": "o-9", "name": "acme-9",
           "superseded_by": "acme-10",
           "superseded_at": "2026-01-01T00:00:00Z"}
    base = cp.node_from_row("Object", row)
    assert base.props.get("status") == "superseded"      # the carrier's verdict
    folded = cp.apply_event_stream_folds(
        (base,),
        (cp.LifecycleEvent(seq=2, event_kind="", restatus_status="live",
                           target_id="o-9", target_label="Object"),),
    )[0]
    assert folded.props.get("status") == "superseded", (
        "an earlier `restatus` overwrote the row's own supersession — the "
        "rebuild answers LIVE for an entity the graph holds terminal"
    )


def test_a_subject_restatus_is_folded_too():
    """#9974 names `Object` AND `Subject`; `Subject.status` is the same cache.

    #9974's Subject evidence is the `mutations_for({… "label": "Subject",
    "state": {"status": "archived"}})` measurement on the issue (its headline
    reproduction is the Object), and `ONTOLOGY.md:424` carries the Subject twin
    of the cache — so a fold that stopped at `:Object` would close the issue on
    one of the two labels that rule on the field.
    """
    row = {"id": "s-1", "name": "platform-team", "subject_kind": "team"}
    assert cp.node_from_row("Subject", row).props.get("status") is None
    folded = cp.apply_event_stream_folds(
        (cp.node_from_row("Subject", row),),
        (cp.LifecycleEvent(seq=4, event_kind="", restatus_status="retracted",
                           target_id="s-1", target_label="Subject"),),
    )[0]
    assert folded.props.get("status") == "retracted", (
        "a `:Subject` `restatus` was dropped — its name still resolves after a "
        "record-sourced rebuild (`entity_identity` excludes on `n.status`)"
    )


def test_the_read_door_folds_a_restatus_it_reads_by_id():
    """The single-row door must answer the status the rebuild writes (#9974).

    `read_node` narrowed the fold on the node's NAME, so the id coordinate this
    change adds was unreachable — and a `restatus` names its target by id. A door
    that answered nothing while the rebuild answered `archived` is the two-answer
    split #9974 exists to remove.
    """
    from tortoise import record_serve as rs

    conn = _FakeConn({
        "object": [{"id": "o-7", "name": "issue-7", "object_kind": "issue",
                    "props": {}}],
        "journal_event": [
            {"seq": 1, "payload": {"type": "EntityMutated", "op": "restatus",
                                   "label": "Object", "id": "o-7",
                                   "state": {"status": "archived"}}},
        ],
    })
    props = rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                         key="o-7")
    assert props is not None and props.get("status") == "archived", (
        f"the read door answered {props!r} — the rebuild writes 'archived'"
    )
    # …and the rebuild's own view agrees, so the two doors cannot split.
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    obj = next(n for n in view.nodes if n.label == "Object")
    assert obj.props.get("status") == props.get("status")


# ── 3e. the FOURTH `status` writer — the CREATION record (#9974) ────────────


def _birth_row(event_type, node_id, name, status, seq=1):
    """One CREATION record as the record holds it, reduced to the fold's inputs.

    `ObjectRegistered`/`SubjectAdded` is a `NodeSnapshot`: the payload carries the
    snapshot the graph STORED, and the record keeps it in
    `public.journal_event.payload` while its layer table cannot hold `status`
    (no column; `_split_properties` refuses the name). So this is the value's
    only carrier — the same placement `EntityMutated`'s `state.status` has.
    """
    payload = {"type": event_type, "id": node_id, "name": name}
    if status is not None:
        payload["status"] = status
    return {"seq": seq, "payload": payload}


def test_the_lifecycle_statement_is_parenthesised_as_declared():
    """The birth leg is INSIDE the tenant group, and the statement is balanced.

    `_FakeConn` matches this SQL by substring and never parses it, so a real
    syntax error is invisible to every leg here — and one was: appending the
    birth `OR` after the `EntityMutated` group's closing paren left the statement
    unparseable (`syntax error at or near ")"`), which would have taken the
    WHOLE record-sourced path down (`read_record_view`, `rebuild_from_record`,
    `record_reconcile`, `record-restore`, `record_serve.read_node`) with a green
    suite. Balanced parens are necessary, not sufficient — the reviewer executed
    both statements against postgres:16 — so this pins the two properties a
    DB-free test CAN pin: balance, and the birth predicate sitting after the
    `org_id`/`graph_id` predicates (a `OR (...)` hoisted outside the group would
    read every tenant's birth rows).
    """
    for sql in (cp._LIFECYCLE_EVENTS_SQL, cp._LIFECYCLE_EVENTS_FOR_ONE_SQL):
        assert sql.count("(") == sql.count(")"), (
            f"unbalanced parentheses in the lifecycle statement: "
            f"{sql.count('(')} open vs {sql.count(')')} close"
        )
    where = cp._LIFECYCLE_EVENTS_SQL[cp._LIFECYCLE_EVENTS_SQL.index("WHERE"):]
    assert where.index("org_id = %s") < where.index("graph_id = %s") \
        < where.index("ObjectRegistered"), (
        "the birth predicate was hoisted OUTSIDE the tenant scope — it would "
        "fold every tenant's creation records into every graph"
    )
    # ⛔ ORDER ALONE DOES NOT CATCH A HOIST (review round 2, P2 — measured): the
    # leaky form `... AND (A OR (B AND C)) OR (D)` is balanced, ordered after the
    # scope predicates AND ends `))`, so every assertion above passes while the
    # birth leg reads every tenant's rows. What "inside the tenant group"
    # actually means is a PAREN DEPTH of exactly 1 at each non-first leg — the
    # group opened once after the scope predicates and nothing closed it.
    def depth_before(marker: str) -> int:
        head = where[:where.index(marker)]
        return head.count("(") - head.count(")")

    assert depth_before("OR (event_type = 'EntityMutated'") == 1, (
        "the EntityMutated leg is not at depth 1 inside the tenant group"
    )
    assert depth_before("OR (event_type IN ('ObjectRegistered'") == 1, (
        "the birth leg is not at depth 1 inside the tenant group — a hoist "
        "(`) OR (…)`) reads every tenant's creation records"
    )
    # The three legs all sit inside ONE `AND (...)` group: it opens once, after
    # the scope predicates, and closes at the very end.
    assert where.rstrip().endswith("))"), (
        f"the statement does not close its tenant group at the end: "
        f"{where[-60:]!r}"
    )


def test_a_nested_creation_record_is_read_by_the_id_narrowing():
    """An `event`-nested `ObjectRegistered` must not be excluded by the door.

    Review round 2 (P2) measured it: `record_projection._nested_node_carrier`
    accepts an `event`-nested carrier for ANY `path=None` snapshot, so the record
    MATERIALISES such a creation record (verified through `mutations_for`) and the
    full statement folds it through `_PAYLOAD_EVENT` — while a raw
    `payload ->> 'id'` is NULL for it, so `read_node` silently answered no
    `status` where `rebuild_from_record` folded one. That is the two-door split
    this whole file exists to prevent, on a shape the record accepts.

    ⚠️ THE DOOR ASSERTIONS BELOW CANNOT RED ON THAT REGRESSION ON THEIR OWN (review
    P2, measured): `_FakeConn` applies the unwrap whenever `_UNWRAP_MARK` is in the
    statement and then matches only the KEY out of `_ID_CLAUSE_RE` against its own
    pre-unwrapped `node_id`, so reverting the production clause to a raw
    `payload ->> 'id'` leaves both assertions GREEN (measured: this test green,
    `test_the_narrowing_id_expression_matches_the_selects_node_id` red). The
    expression assertion below is therefore part of THIS pin, not decoration —
    without it this test reads as coverage of a regression it cannot see.
    """
    from tortoise import record_serve as rs

    assert f"({cp._PAYLOAD_EVENT} ->> 'id') = %s" in \
        cp._LIFECYCLE_EVENTS_FOR_ONE_SQL, (
        "the single-row narrowing no longer unwraps the payload before reading "
        "`id` — a raw `payload ->> 'id'` is NULL for an event-nested creation "
        "record, which the record still MATERIALISES, so the two doors split"
    )

    conn = _FakeConn({
        "object": [{"id": "o-9", "name": "Nested", "object_kind": "other",
                    "props": {}}],
        "journal_event": [{
            "seq": 1,
            "payload": {"version": "1.0", "type": "ObjectRegistered",
                        "event": {"type": "ObjectRegistered", "id": "o-9",
                                  "name": "Nested", "status": "retracted"}},
        }],
    })
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    obj = next(n for n in view.nodes if n.label == "Object")
    assert obj.props.get("status") == "retracted", (
        f"the full statement did not fold the nested creation record "
        f"({obj.props!r})"
    )
    read = rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                        key="o-9")
    assert read.get("status") == obj.props.get("status"), (
        f"the single-row door answered {read!r} while the rebuild folded "
        f"{obj.props.get('status')!r} — a nested creation record the record "
        f"itself materialises"
    )


def test_the_birth_column_guards_a_non_string_status():
    """The birth column must be guarded IN THE STATEMENT, not only in the fake.

    Review round 3 (P2) measured the shape this pin exists for: the batch-2 fix
    described a `CASE WHEN jsonb_typeof(...) = 'string'` guard that never reached
    the STATEMENT — the fake applied it alone, so Postgres textified a JSON number
    (`{"status": 5}` selects `birth_status = '5'`) while the fake returned none.
    A fake-only guard cannot pin a statement the fake itself invents.

    ⚠️ The FIRST draft of this pin could not fail (review round 4, P2, measured):
    its window was the 160 characters before `birth_status`, which
    `_PAYLOAD_EVENT`'s own `jsonb_typeof(payload -> 'event')` already satisfies,
    and its negative leg was a NON-f-string containing the literal
    `{_PAYLOAD_EVENT}`, so it compared text that can never appear in the
    interpolated statement. Round 4 interpolated the expected column, which
    fixed the POSITIVE legs — but the negative leg was still decoration
    (measured on review): it compared a hand-spelled spelling with two spaces
    and no `END`, which the source's f-string concatenation can never render, so
    `bare not in sql` was trivially true and an UNGUARDED column would have
    passed it. It now reads the birth column EXPRESSION out of the statement and
    asserts it is a guarded `CASE`, which reds on any unguarded spelling
    whatever its whitespace.
    """
    sql = cp._LIFECYCLE_EVENTS_SQL
    pae = cp._PAYLOAD_EVENT
    # Asserted as PIECES, because the source's f-string concatenation puts
    # run-length whitespace between them (the first draft compared a
    # single-space render and could not match either).
    assert f"jsonb_typeof({pae} -> 'status') = 'string'" in sql, (
        "the birth column has no `jsonb_typeof(… -> 'status') = 'string'` "
        "test — Postgres textifies a JSON number, so `create_object(name, "
        "status=5)` would fold the STRING '5' the live graph stores as the int 5"
    )
    assert f"THEN {pae} ->> 'status' END AS birth_status" in sql, (
        "the guarded CASE does not yield the birth column — the guard must pass "
        "the value through, not replace it (`''` is a legal stored status and "
        "must still fold)"
    )

    def birth_column(statement: str) -> str:
        """The select item that yields `birth_status`, read out of the statement.

        Depth-aware on purpose: `_PAYLOAD_EVENT` carries its OWN top-level-comma
        `COALESCE(CASE WHEN …, payload)`, so the naive
        `rsplit(",", 1)` lands inside the payload expression and reports a
        column that starts with `payload)`. Only a comma at paren depth 0
        separates select items.

        ⚠️ The alias is matched WHOLE (`birth_status(?!\\w)`) and required to be
        UNIQUE, because a decoy alias makes this pin unable to say which column
        the reader consumes: with a guarded `… END AS birth_status_decoy,` in
        front of an unguarded `… AS birth_status`, a bare `index("AS
        birth_status")` reads the DECOY's `CASE` and passes the unguarded value
        (measured — this was this leg's own vacuity, found the same way round 4's
        was).
        """
        ends = [m.start() for m in re.finditer(r"AS birth_status(?!\w)", statement)]
        assert len(ends) == 1, (
            f"expected exactly ONE column aliased `birth_status`, found {len(ends)} "
            "— a decoy alias (`…_decoy`, `…_2`) lets an unguarded value column sit "
            "beside a guarded one and this pin would read the wrong expression"
        )
        end = ends[0]
        depth = 0
        start = 0
        for i, ch in enumerate(statement[:end]):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                start = i + 1
        return statement[start:end].strip()

    column = birth_column(sql)
    assert column.startswith("CASE WHEN"), (
        "the UNGUARDED birth column is back — the guard exists in the FAKE only; "
        f"the statement selects {column!r}"
    )


def test_the_narrowing_id_expression_matches_the_selects_node_id():
    """One expression for the coordinate, so the two doors cannot read differently.

    A DB-free pin for the shape review round 2 found: the narrowing must resolve
    the id through the SAME `_PAYLOAD_EVENT` unwrap the select list uses for
    `node_id`. Asserting the expression (not its result) is what a suite without
    Postgres can honestly check.
    """
    assert "payload ->> 'id'" not in cp._LIFECYCLE_EVENTS_FOR_ONE_SQL, (
        "the narrowing compares a RAW `payload ->> 'id'` while the select list "
        "unwraps — a nested creation record would be excluded by the door and "
        "folded by the rebuild"
    )
    # …and the id clause really is in the statement (a pin that only asserts an
    # absence would pass if the whole clause were deleted).
    assert "->> 'id') = %s" in cp._LIFECYCLE_EVENTS_FOR_ONE_SQL, (
        "the id narrowing clause is gone — the single-row door cannot reach a "
        "`restatus` or a creation record at all"
    )


def test_a_born_terminal_object_rebuilds_terminal_not_live():
    """#9974's remaining window: the BIRTH writer, and it read LIVE after a rebuild.

    MEASURED before this leg (embedded engine + the record's own plan seam):
    `create_object("Acme", status="superseded")` holds
    `status='superseded'` in the live graph, the record refuses to store the
    value (`record_projection.OpDispatch.never_store`; `_split_properties` drops
    it from the snapshot too), and NEITHER existing derivation leg could see it —
    the carrier table reads `superseded_by`/`superseded_at` (absent: this is a
    birth, not a supersede) and the event-stream legs read `EventRecorded` and
    `EntityMutated`. So `rebuild_from_record` materialised the node with no
    `status`, and `live._terminal_excluded` reads an ABSENT status as LIVE —
    `resolve_entity_id` then resolved the name to a superseded Object. That is
    the exact artifact #9974 is about, on the one writer that was left.

    ⛔ The fix is DERIVATION, not storage: the record still refuses the name
    (§2.6 / #8179 / #8263 — a recorded decision), and the value is folded from
    the record's OWN history, in `seq` order, exactly as the live fold applied
    it.
    """
    from tortoise import record_serve as rs

    conn = _FakeConn({
        "object": [{"id": "o-1", "name": "Acme", "object_kind": "other",
                    "props": {}}],
        "subject": [{"id": "s-1", "name": "Team", "subject_kind": "other",
                     "props": {}}],
        "journal_event": [
            _birth_row("ObjectRegistered", "o-1", "Acme", "superseded", seq=1),
            _birth_row("SubjectAdded", "s-1", "Team", "archived", seq=2),
        ],
    })
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    by_label = {n.label: n for n in view.nodes}
    assert by_label["Object"].props.get("status") == "superseded", (
        f"a born-superseded Object rebuilt as {by_label['Object'].props!r} — "
        "an absent status reads LIVE, so a superseded Object answers as current"
    )
    assert by_label["Subject"].props.get("status") == "archived", (
        "the Subject half of the same writer was dropped — its name still "
        "resolves after a record-sourced rebuild"
    )
    # …and the value reaches the STATEMENT the rebuild writes, not only the
    # model: a `RecordNode`-only assertion would pass while `node_statement`
    # dropped it.
    assert cp.node_statement(by_label["Object"]).params["props"]["status"] ==         "superseded"
    # The single-row door answers the same status, so the two doors cannot split.
    assert rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                        key="o-1").get("status") == "superseded"
    # ⛔ AND THE SUBJECT HALF AT THE SAME DOOR (review round 3, P2). The
    # narrowing set this door reads is
    # `event_type IN ('EntityMutated', 'ObjectRegistered', 'SubjectAdded')`
    # (`cache_projection._LIFECYCLE_EVENTS_FOR_ONE_SQL`), and until this leg the
    # file's EVERY read-door assertion was `label="Object"` — so dropping
    # `'SubjectAdded'` from that set left the whole suite GREEN while a
    # born-archived Subject folded at the rebuild door (`read_record_view`,
    # asserted above) and answered NO status here. That is the two-door split on
    # exactly the label this change adds: `live._terminal_excluded` reads the
    # absent status as LIVE, so the Subject's name resolves again after a
    # record-sourced rebuild taken through `read_node`. Measured, not assumed:
    # the shrink leaves 79/79 green without this assertion.
    assert rs.read_node(conn, org_id="o", graph_id="g", label="Subject",
                        key="s-1").get("status") == "archived", (
        "the Subject half of the birth leg did not reach the single-row door — "
        "its status reads absent, which is LIVE "
    )


def test_the_birth_event_labels_are_the_one_home_creation_map():
    """#9974 — the birth label table is a COPY of TWO homes, so it needs a pin.

    `_BIRTH_EVENT_LABELS` restates BOTH of these, restricted to the two labels
    that carry a §2.6 projection-owned `status` (`EVENT_STREAM_FOLDS`: `Object`,
    `Subject`):

    * the JOURNAL fold's home, `projection._ENTITY_CREATION_EVENT_LABEL`; and
    * the RECORD layer's own literal, `record_projection.RECORD_MUTATIONS` —
      `ObjectRegistered` / `SubjectAdded` are `NodeSnapshot`s of `object` /
      `subject`. ⚠️ It does NOT read the fold's map (measured: the only
      cross-check on it is `set(RECORD_MUTATIONS) == set(JOURNAL_EVENT_TYPES)`),
      so "the one home" alone would NOT cover the table that actually decides
      what the record materialises — this test therefore pins both.

    `EventRecorded` is out by construction: `public.event` carries an
    `event_status` COLUMN and its CHECK refuses only `confidence`, so `:Event`.
    `status` is record-held, not a projection-owned cache (and its record key is
    `event_id`, not `id`).

    FAILS IF: a creation event type is added, renamed, or re-pointed in EITHER
    home and this copy is not updated. The birth leg selects by the event type,
    so the new type would select NOTHING, the node would rebuild with NO status,
    and `live._terminal_excluded` would read it LIVE — #9974's harm returning
    silently, with every other pin green. Same one-home discipline the sibling
    copy uses (`tests/test_rebuild_parity_fail_loud_3585.py::
    TestReferenceFoldEntityLabelSetHasOneHome`), which compares LABELS only and
    so would not catch a RENAME here — that is why this pin compares the full
    event-type → label map.
    """
    from tortoise.projection import _ENTITY_CREATION_EVENT_LABEL as fold_home

    status_bearing = set(cp.EVENT_STREAM_FOLDS)
    assert status_bearing == {"Object", "Subject"}, (
        "`EVENT_STREAM_FOLDS` no longer names exactly the two status-bearing "
        f"labels this pin was written for ({status_bearing!r}) — re-read the "
        "EventRecorded exclusion above before widening it"
    )
    assert {
        k: v for k, v in fold_home.items() if v in status_bearing
    } == cp._BIRTH_EVENT_LABELS, (
        "the birth label table drifted from the journal fold's home "
        f"(projection._ENTITY_CREATION_EVENT_LABEL={fold_home!r}, "
        f"cache_projection._BIRTH_EVENT_LABELS={cp._BIRTH_EVENT_LABELS!r}) — a "
        "creation type that home names would select no birth record, so that "
        "node rebuilds with no status and reads LIVE"
    )
    # ⛔ AND THE STATEMENT IS A THIRD COPY (review round 8, P2). `_BIRTH_EVENT_LABELS`
    # only LABELS a row the SQL has already selected; the `event_type IN (...)`
    # literals in `_LIFECYCLE_EVENTS_SQL` / `_LIFECYCLE_EVENTS_FOR_ONE_SQL` decide
    # WHICH rows exist. Measured on round 6's head: adding a creation type to every
    # declared home and leaving the SQL alone kept 133/133 green, and production
    # would then select no row for it — the same harm, through the door the pin
    # was supposed to close. So the SQL's birth set is pinned to the table, not
    # described as following it.
    birth_types = set(cp._BIRTH_EVENT_LABELS)
    full_sets = [
        {t.strip().strip("'") for t in m.group(1).split(",")}
        for m in _EVENT_TYPE_SET_RE.finditer(cp._LIFECYCLE_EVENTS_SQL)
    ]
    assert full_sets == [birth_types], (
        "the record-side SELECT's `event_type IN (...)` set(s) no longer match the "
        f"birth table ({full_sets!r} vs {sorted(birth_types)!r}) — a type the table "
        "names would never be SELECTED, so its born-terminal node rebuilds with no "
        "status and reads LIVE"
    )
    one_sets = [
        {t.strip().strip("'") for t in m.group(1).split(",")}
        for m in _EVENT_TYPE_SET_RE.finditer(cp._LIFECYCLE_EVENTS_FOR_ONE_SQL)
    ]
    assert any(birth_types <= s for s in one_sets), (
        "the single-row narrowing does not select every birth type the table names "
        f"({one_sets!r} vs {sorted(birth_types)!r}) — the read door would answer a "
        "status the rebuild door holds, the two-door split #9974 exists to prevent"
    )
    # ⛔ The RECORD layer is a SECOND home, and it is the one that decides what a
    # creation record MATERIALISES — `RECORD_MUTATIONS` is written out again at
    # that door and never consults the fold's map. A type added there (plus its
    # producer and `JOURNAL_EVENT_TYPES`) would leave the assertion above green
    # while the birth leg named nothing for it: the exact drift, one door over.
    # ⚠️ ONE-DIRECTIONAL ON PURPOSE (review round 8, P2): every status-bearing
    # creation the FOLD HOME declares must materialise a `NodeSnapshot` of the
    # same label. It is NOT the converse — "every Object/Subject NodeSnapshot in
    # RECORD_MUTATIONS is a creation" is a premise nothing declares, and asserting
    # it turns a newly added non-creation snapshot (a `NodePatch` today, so the
    # premise happens to hold) into a RED that invites the two wrong remedies:
    # adding the type to `_BIRTH_EVENT_LABELS` (a dead entry) or to the fold home
    # (declaring a non-creation as one).
    for etype, label in fold_home.items():
        if label not in status_bearing:
            continue
        effect = rp.RECORD_MUTATIONS[etype].effect
        assert isinstance(effect, rp.NodeSnapshot) and effect.node.label == label, (
            "the record layer does not materialise the creation record the "
            f"journal fold declares ({etype!r}: expected a NodeSnapshot of "
            f"{label!r}, got {effect!r}) — it would select no birth record, so a "
            "born-terminal node rebuilds with no status and reads LIVE"
        )


def test_a_silent_birth_record_derives_no_status_rather_than_live():
    """#9974 — the OTHER half: where the derivation cannot know, it says NOTHING.

    An unknown status is honest — `live` is the bug. The creation record of a
    bare `create_object("Acme")` carries no caller status, and the cache must
    not invent one: `live._terminal_excluded` already reads an absent status as
    LIVE for the transition it is willing to make on the READ side, and a
    MATERIALISED `live` would additionally claim a positive lifecycle fact the
    record never stated, and would overwrite a `status` a later `restatus`
    replay is meant to own.

    ⛔ This is the leg a `or "live"` default reds (measured: it turns the
    derivation into a fabricator on every status-less creation record — the
    exact class #9974 exists to remove, one writer over).
    """
    from tortoise import record_serve as rs

    conn = _FakeConn({
        "object": [{"id": "o-2", "name": "Beta", "object_kind": "other",
                    "props": {}}],
        "journal_event": [
            _birth_row("ObjectRegistered", "o-2", "Beta", None, seq=1),
        ],
    })
    view = cp.read_record_view(conn, org_id="o", graph_id="g")
    obj = next(n for n in view.nodes if n.label == "Object")
    assert "status" not in obj.props, (
        f"a status-less creation record was MATERIALISED as {obj.props!r} — a "
        "derived value the record never stated"
    )
    assert "status" not in rs.read_node(conn, org_id="o", graph_id="g",
                                        label="Object", key="o-2")


def test_a_pre_birth_fold_cannot_survive_the_creation_record():
    """A fold that lands BEFORE the node exists must not outlive the birth value.

    Review round 6 (P2), MEASURED on this head's parent: a pack/connector event
    naming a target that does not exist yet folds NOTHING in the live graph
    (`entity_identity.resolve_fold_name` never mints, and an `about_entities` miss
    is the exempt `unfolded-mention`, so the event is legal and journaled) — but
    this replay is NAME-keyed, so it folded the value anyway and then refused the
    CREATION record's status because `status` was no longer `None`.

    Measured scenario: `venture:disbursement` naming `T1` at seq 1 (no node),
    then `create_object("T1", objectKind="venture:tranche", status="archived")`
    at seq 2. The live graph holds `archived` (TERMINAL); the replay answered
    `released` (the pack fold) — a NON-terminal status for a node the graph reads
    as terminal, so the rebuilt Object is recalled and its name resolves: #9974's
    own harm, one ordering case over, and NOT one of the declared residues (the id
    was created BY the birth record, so this is not the ON MATCH bound).
    """
    obj = cp.node_from_row("Object", {"id": "o-1", "name": "T1",
                                      "object_kind": "venture:tranche"})
    pre_birth = cp.LifecycleEvent(seq=1, event_kind="venture:disbursement",
                                  object_name="T1")
    birth = cp.LifecycleEvent(seq=2, event_kind="", is_birth=True,
                              birth_status="archived", target_id="o-1",
                              target_label="Object")
    folded = cp.apply_event_stream_folds([obj], [pre_birth, birth])[0]
    # ⚠️ #11824 S0 SPLIT THIS SCENARIO ACROSS TWO AXES, and both halves are now
    # asserted. `released` is a STAGE of the venture tranche pipeline, so the
    # pre-birth fold writes `pipelineStageId` and touches no `status`; the birth
    # record writes `status` (`archived` → its declared synonym `deprecated`) and
    # touches no stage. The RULE is unchanged and is asserted per axis: a
    # pre-birth fold must not outlive the creation record — so the pre-birth
    # STAGE is cleared too, or the rebuild carries a stage the live graph never
    # wrote, the same divergence one field over.
    assert folded.props.get("status") == "archived", (
        f"the creation record's status did not survive the pre-birth fold "
        f"({folded.props!r}) — the record's own value is stored verbatim (no "
        "second spelling rule on the read side)")
    assert cp._is_terminal_object_word(folded.props.get("status"))
    # ⚠️ The pre-birth fold here is TERMINAL (`released` is the venture tranche's
    # terminal stage), and the replay KEEPS it — the same fail-safe trade the
    # status latch above documents: the rebuild claims LESS life rather than
    # asserting CURRENT.
    assert folded.props.get("pipelineStageId") == "released"
    assert folded.props.get("isClosed") is True
    # …and the NON-terminal case IS reset, because there the keep would make the
    # rebuild assert a position the live graph never wrote (the node did not
    # exist when the event landed).
    non_terminal_pre_birth = cp.apply_event_stream_folds([obj], [
        cp.LifecycleEvent(seq=1, event_kind="github.issue.open",
                          object_name="T1"),
        cp.LifecycleEvent(seq=2, event_kind="", is_birth=True,
                          birth_status="live", target_id="o-1",
                          target_label="Object"),
    ])[0]
    assert "pipelineStageId" not in non_terminal_pre_birth.props, (
        "a pre-birth NON-terminal stage outlived the creation record "
        f"({non_terminal_pre_birth.props!r}) — the live graph folded nothing, "
        "because the node did not exist when that event landed")
    assert non_terminal_pre_birth.props.get("status") == "live"
    # …and a fold AFTER the creation still applies (birth `pending`, later
    # disbursement → `released`), so the fix is not "ignore every other leg".
    later = cp.apply_event_stream_folds([obj], [
        cp.LifecycleEvent(seq=2, event_kind="", is_birth=True,
                          birth_status=None, target_id="o-1",
                          target_label="Object"),
        cp.LifecycleEvent(seq=3, event_kind="venture:disbursement",
                          object_name="T1"),
    ])[0]
    assert later.props.get("pipelineStageId") == "released", (
        f"a post-creation fold stopped applying ({later.props!r})"
    )
    # …and a SILENT birth clears whatever preceded it, deriving nothing.
    silent = cp.apply_event_stream_folds([obj], [
        pre_birth,
        cp.LifecycleEvent(seq=2, event_kind="", is_birth=True,
                          birth_status=None, target_id="o-1",
                          target_label="Object"),
    ])[0]
    assert "status" not in silent.props, (
        f"a silent creation record left a pre-birth fold in place "
        f"({silent.props!r})"
    )
    # ⚠️ The pre-birth fold HERE is terminal (`released`), so — exactly like the
    # status latch above — the replay KEEPS it rather than clearing it: the same
    # deliberate trade, landing in the same fail-safe direction (the rebuild
    # claims LESS life). The NON-terminal reset is asserted further up.
    assert silent.props.get("pipelineStageId") == "released", (
        f"a silent creation record cleared a TERMINAL pre-birth stage "
        f"({silent.props!r}) — the fail-safe keeps the ending")


def test_the_birth_status_is_on_create_only_like_the_live_fold():
    """A re-mention journals ANOTHER creation record; it must not overwrite.

    `_upsert_object` writes `status=$st` **ON CREATE** (derived-or-absent
    since #9974 R1), and
    #3590 journals `ObjectRegistered` on EVERY create — so a second
    `create_object` for the same node is carried by the record and must fold
    NOTHING. A last-writer-wins replay here would resurrect (or retro-terminate)
    a node the live graph left alone: the same class of divergence, from the
    other direction.
    """
    obj = _node("Object", {"id": "o-1", "name": "Acme", "object_kind": "other"})
    folded = cp.apply_event_stream_folds([obj], [
        # ⚠️ THE DISCRIMINATING CASE, and it is the SILENT first birth: the
        # `status is None` gate alone would let a later, status-carrying
        # re-mention through, so only the "earliest creation record speaks" rule
        # suppresses it. Measured: with `birth_seen` removed this case folds
        # `archived`, a TERMINAL status the graph never held (create #1 stored
        # NO status — `$st` is NULL and `SET x = NULL` REMOVES the property — and
        # ON MATCH never replaced it) —
        # `live._terminal_excluded` would then hide a live name.
        cp.LifecycleEvent(seq=1, event_kind="", is_birth=True,
                          birth_status=None,
                          target_id="o-1", target_label="Object"),
        cp.LifecycleEvent(seq=9, event_kind="", is_birth=True,
                          birth_status="archived",
                          target_id="o-1", target_label="Object"),
    ])[0]
    assert "status" not in folded.props, (
        f"a later creation record supplied a status the graph never had "
        f"({folded.props!r}) — the live fold is ON CREATE and never re-writes"
    )
    # …and a supersession the record's CARRIERS already derived is not
    # overwritten by a birth value either. ⚠️ CORRECTED (review P2): this note
    # credited a `status is None` gate, which the birth arm does not have — there
    # is no such gate there (`apply_event_stream_folds`'s `status is None` is the
    # OUTPUT gate that decides whether anything is written at all). The protector
    # is the `_is_terminal_object_word(current)` early return, which skips the whole
    # stream for a node whose carrier already made it terminal. A reader who
    # "restored" the gate this note used to name would re-open the round-6 bug
    # (`test_a_pre_birth_fold_cannot_survive_the_creation_record`). A `status`
    # column still does not exist, so the derived row is the only legal shape.
    derived = cp.node_from_row("Object", {"id": "o-1", "name": "Acme",
                                          "object_kind": "other",
                                          "superseded_by": "acme-v2"})
    assert derived.props.get("status") == "superseded"
    kept = cp.apply_event_stream_folds([derived], [
        cp.LifecycleEvent(seq=1, event_kind="", is_birth=True,
                          birth_status="live",
                          target_id="o-1", target_label="Object"),
    ])[0]
    assert kept.props.get("status") == "superseded", (
        f"a birth value overwrote a supersession ({kept.props!r})"
    )


def test_a_birth_record_cannot_cross_the_label_on_a_shared_id():
    """Ids are per-label, so a birth record must name its own family.

    The label comes from the EVENT TYPE (`_BIRTH_EVENT_LABELS`), which is the
    only declaration of it a creation payload carries. Without the label match, a
    `SubjectAdded` for `s-dup` would write the `:Object` named `s-dup` — a value
    the live fold can never produce.
    """
    obj = _node("Object", {"id": "dup", "name": "Acme", "object_kind": "other"})
    folded = cp.apply_event_stream_folds([obj], [
        cp.LifecycleEvent(seq=1, event_kind="", is_birth=True,
                          birth_status="archived",
                          target_id="dup", target_label="Subject"),
    ])[0]
    assert "status" not in folded.props, (
        f"a `:Subject` birth record wrote the `:Object` of the same id "
        f"({folded.props!r})"
    )


def test_the_connector_fold_never_writes_a_subject_status():
    """The built-in/pack lifecycle leg is `:Object`-only, as the live fold is.

    `_fold_object_status` issues `MATCH (o:Object {id:$n})` and resolves
    `about_entities` against `"Object"`, so it can never write a lifecycle word
    onto a `:Subject`. This reader is keyed on a NAME, and names collide across
    labels — so without the label gate, adding `Subject` to
    `EVENT_STREAM_FOLDS` fabricated `:Subject.status='completed'` from a
    `github.issue.closed` that named the Object. That value is written by every
    `rebuild_from_record` and answered by the single-row door. ⚠️ It is NOT
    "invisible to `record_reconcile`" — that verb's cache side reads raw graph
    properties, so a record-side-only value is counted, not hidden; what
    reconcile cannot do is tell a fabricated value from a correct one once the
    two sides agree. The gate prevents the divergence rather than masking it.
    """
    obj = cp.node_from_row("Object", {"id": "x-1", "name": "acme"})
    subj = cp.node_from_row("Subject", {"id": "s-1", "name": "acme"})
    folded = cp.apply_event_stream_folds(
        (obj, subj),
        (cp.LifecycleEvent(seq=1, event_kind="github.issue.closed",
                           object_name="acme"),),
    )
    by_label = {n.label: n for n in folded}
    # #11824 S0: the Object side is a STAGE move now, so the label gate is proved
    # on the stage axis — and the Subject must carry NEITHER a status NOR a
    # stage, which is the same "the live fold cannot produce that value" claim.
    _assert_folded_stage(by_label["Object"].props, "done", closed=True,
                         outcome="completed")
    assert "status" not in by_label["Subject"].props, (
        "the connector fold wrote a lifecycle word onto the :Subject of the same "
        "name — the live fold cannot produce that value. ⚠️ Reconciliation "
        "DOES see a record-side-only value (`scan_cache_view` reads raw graph "
        "props); what it cannot do is discriminate a fabricated value once both "
        "sides agree — so the gate must prevent this, not report it"
    )
    assert "pipelineStageId" not in by_label["Subject"].props, (
        "the connector fold wrote a PIPELINE STAGE onto the :Subject of the same "
        "name — the live fold matches `:Object` only")


def test_read_node_folds_an_object_whose_name_is_the_empty_string():
    """The read door must not gate the fold on a NAME (#9881 shape).

    Since #9881 an Object's record key is the `id` (`node_key = id`), so `name` is
    not the coordinate the fold needs. ⚠️ A row with NO name is NOT legal
    (`chk_object_node_key_is_contract_key: name IS NOT NULL`), so the reachable
    shape is an EMPTY-STRING name — which the old truthiness gate (`and target`)
    treated exactly like absent. For such a node the door answered nothing while
    `rebuild_from_record` folded it by id. Pinned, because reverting the gate
    otherwise leaves the suite green: every other `read_node` fixture in the repo
    gives its node a non-empty name.
    """
    from tortoise import record_serve as rs

    conn = _FakeConn({
        "object": [{"id": "o-6", "name": "", "object_kind": "issue",
                    "props": {}}],
        "journal_event": [
            {"seq": 1, "payload": {"type": "EntityMutated", "op": "restatus",
                                   "label": "Object", "id": "o-6",
                                   "state": {"status": "archived"}}},
        ],
    })
    props = rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                         key="o-6")
    assert props is not None and props.get("status") == "archived", (
        "an Object with an empty name was answered without the status the "
        "rebuild writes — the fold is still gated on `name`"
    )


def test_a_label_subset_view_still_folds_its_stream():
    """`read_record_view(labels=(…))` must read the stream for ANY fold member.

    The gate used to be a hard-coded `"Object" in labels`, so a caller that asked
    for `Subject` alone — a supported shape, and a generator caller is already
    pinned elsewhere — got `lifecycle_events == ()`, and a `rebuild_from_record`
    over that view materialized the Subject LIVE while `read_node` answered the
    folded status.
    """
    conn = _FakeConn({
        "subject": [{"id": "s-2", "name": "platform-team",
                     "subject_kind": "team", "props": {}}],
        "journal_event": [
            {"seq": 1, "payload": {"type": "EntityMutated", "op": "restatus",
                                   "label": "Subject", "id": "s-2",
                                   "state": {"status": "retracted"}}},
        ],
    })
    view = cp.read_record_view(conn, org_id="o", graph_id="g",
                               labels=("Subject",))
    subj = next(n for n in view.nodes if n.label == "Subject")
    assert subj.props.get("status") == "retracted", (
        "a Subject-only view skipped the record's stream — the rebuild over it "
        "materializes a LIVE Subject while the read door answers terminal"
    )


def test_a_status_only_restatus_carries_no_supersession_column():
    """The pin that keeps `restatus` and `supersede` apart on the RECORD side.

    This assertion lived in the test this PR replaces; dropping it silently would
    let a status-only `restatus` start writing `superseded_by`/`superseded_at`,
    at which point a record row would derive `superseded` from a write that never
    meant to supersede — and the rebuild would hide a name the graph resolves.
    R2's whole argument rests on the carrier being written by a `supersede`
    record, so the separation is pinned rather than assumed.
    """
    from tortoise.record_projection import mutations_for

    for label, table in (("Object", "object"), ("Subject", "subject")):
        stmts = mutations_for(
            {"type": "EntityMutated", "label": label, "op": "restatus",
             "state": {"status": "deprecated"}, "id": "x-1"},
            org_id="o", graph_id="g",
        )
        sql = " ".join(st.sql for st in stmts)
        assert "superseded_by" not in sql and "superseded_at" not in sql, (
            f"a status-only restatus now carries a supersession column on "
            f"{table} ({sql!r}) — `superseded` would leave the NOT-DERIVED "
            "residue and a rebuild would hide a live name"
        )


def test_an_empty_string_status_is_folded_because_the_graph_stores_it():
    """Parity, not tidiness: `status=''` is a value the graph holds.

    `update_entity(obj, status='')` is accepted on `:Object` and the graph stores
    the empty string; `_is_terminal_object_word('')` is false, so the graph reads LIVE.
    Excluding `''` at the reader (the first draft's "repair") kept an earlier
    terminal fold, so the rebuilt cache HID a name the graph resolves — the very
    direction the exclusion claimed to avoid. Folding it reproduces the graph.

    ⛔ ASSERTED THROUGH THE READER, NOT ON ITS SOURCE TEXT (#9974 review round
    11, P2). The first version matched two spellings — `"or not restatus"` in
    `_lifecycle_events`' source and `"<> ''"` in the SQL — and so pinned nothing
    about behaviour: `if restatus == "": continue`, `if not restatus.strip():`,
    `length(...) > 0` and `<> ''''` all leave both strings untouched while
    dropping the value. The leg below fails on ANY of them, because it asks the
    single-row door what it actually answers.
    """
    from tortoise import record_serve as rs

    # Two writes on one Object, in journal order: terminal, then the empty
    # string. The graph ends LIVE (an earlier terminal fold must not survive),
    # so every door that reads the record must answer `''` too.
    conn = _FakeConn({
        "object": [{"id": "o-5", "name": "acme-5", "object_kind": "service",
                    "props": {}}],
        "journal_event": [
            {"seq": 1, "payload": {"type": "EntityMutated", "op": "restatus",
                                   "label": "Object", "id": "o-5",
                                   "state": {"status": "archived"}}},
            {"seq": 2, "payload": {"type": "EntityMutated", "op": "restatus",
                                   "label": "Object", "id": "o-5",
                                   "state": {"status": ""}}},
        ],
    })
    answered = rs.read_node(conn, org_id="o", graph_id="g", label="Object",
                            key="o-5")
    assert answered is not None and answered.get("status") == "", (
        f"the read door answered status={answered.get('status') if answered else None!r} "
        "where the graph holds '' — a reader that drops the empty string keeps "
        "the earlier terminal fold and hides a name the graph resolves"
    )

    # …and the fold applies it, over an earlier terminal value.
    row = {"id": "o-5", "name": "acme-5", "object_kind": "service"}
    folded = cp.apply_event_stream_folds(
        (cp.node_from_row("Object", row),),
        (cp.LifecycleEvent(seq=1, event_kind="", restatus_status="archived",
                           target_id="o-5", target_label="Object"),
         cp.LifecycleEvent(seq=2, event_kind="", restatus_status="",
                           target_id="o-5", target_label="Object")),
    )[0]
    assert folded.props.get("status") == "", (
        f"the rebuild answered {folded.props.get('status')!r} where the graph "
        "holds '' — an empty status reads LIVE, so this hides a live name"
    )
