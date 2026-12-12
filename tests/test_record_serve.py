"""#7970 — the ANCHORED read surface served by the RECORD, and its anchoring.

WHAT THIS PINS. `docs/architecture/STORAGE-ARCHITECTURE.md` §2.0 makes Postgres
the system of record; the epic (#7879) built the schema, the projections and the
residency router, and left the router's own named consumer unbuilt — *"fetching
from the record is #7970"*. `tortoise/record_serve.py` is that fetch. Four
claims, each a test here rather than a sentence in a design doc:

1. **THE DECISION IS A REGISTRY, AND IT NAMES ITS EXCLUSIONS.** Every anchored
   read is either served (with a parity rule) or not served (with a reason). An
   exclusion without a reason is refused at construction, so "we did not serve
   it" can never be mistaken for "we forgot it".
2. **NO SILENT FALLBACK — STRUCTURALLY.** `read_node` takes a database
   connection, a scope and a coordinate. It has no graph handle and the module
   imports no graph driver, so the strict mode's inability to fall back is a
   property of the signature, not a rule someone has to remember. Only the
   `prefer` mode consults the cache, and when it does the answer SAYS SO and the
   event is COUNTED.
3. **AN ABSENCE AND AN IMPAIRMENT ARE NOT THE SAME ANSWER.** A record miss is
   `None` (the record is authoritative) — but only after the record was
   successfully read. A failure to read raises, and in `record` mode it is never
   downgraded to an empty answer or to a 404.
4. **PARITY IS A RULE, NOT AN EYEBALL.** `parity_difference` compares a cache
   answer with the record's and explains every difference: the schema's own
   refused set is the explanation, and a difference it does NOT explain — in
   EITHER direction — is a failure. That is what keeps "the same answer"
   meaningful while the EP carve-out (§17.5) legitimately keeps derived fields
   out of the record.

MUTATION PROOF — the guard each test exists to hold, and the edit that turns it
RED (reverts and their output are recorded in the PR body):

* **Let a record read fall back silently** — make `serve_point`'s `record` mode
  call `cache_answer()` on an opener failure instead of raising →
  `test_record_mode_never_consults_the_cache` RED.
* **Merge an impairment into an absence** — return `None` instead of raising
  when the opener fails → `test_an_unreadable_record_is_not_an_absence` RED.
* **Drop the anchor predicate** — remove `{key_column} = %s` from `_read_row`
  → `test_the_anchor_predicate_is_in_the_sql` RED.
* **Silently take the first row of an unbound anchor** — remove the
  `len(rows) > 1` refusal → `test_the_anchor_must_bind` RED.
* **Hide a fallback** — remove `note_fallback` from the `prefer` paths →
  `test_a_preferred_fallback_is_named_and_counted` RED.
* **Explain away a projection gap** — make `parity_difference` treat ANY
  missing field as explained → `test_parity_reddens_on_an_unexplained_absence`
  RED.
* **Invent a field** — drop the `invented` arm → `test_parity_reddens_on_an_invented_field`
  RED.
* **Serve the EP carve-out from a stored copy** — add `confidence` to the
  record answer → `test_a_record_served_read_carries_no_derived_name` RED.
* **Let the endpoint answer 404 for an impaired record** — replace the 503 with
  404 → `test_the_endpoint_never_turns_an_impaired_record_into_404` RED.

NO DATABASE IS NEEDED for any of the above. The live half — parity on a real
Postgres, and the S9 shape with the cache DESTROYED — is
`tests/test_record_serve_live.py`, which skips visibly when no record DSN is
configured rather than passing vacuously.
"""
from __future__ import annotations

import asyncio
import inspect
from typing import ClassVar

import pytest

from tortoise import record_serve as rs
from tortoise.cache_projection import NODE_TABLES, _refused
from tortoise.record_projection import TENANT_GUC_SQL

TENANT = ("org_t", "g_t")


# ── the fake record ─────────────────────────────────────────────────────────


class _FakeCursor:
    def __init__(self, conn: _FakeConn):
        self._conn = conn
        self.description = None

    def execute(self, sql, params=()):
        self._conn.statements.append((sql, params))
        self._sql = " ".join(sql.split())
        self._params = params
        if self._sql == " ".join(TENANT_GUC_SQL.split()):
            # The prologue: remember the tenant this "transaction" was scoped to.
            self._conn.tenant = params[0]
            self._rows = [{"tenant": params[0]}]
        elif "bypassing" in self._sql:
            # The same round trip's second half: the GUC read back (what the
            # prologue actually set — a lost scope therefore reddens) plus the
            # role posture, which is non-bypassing.
            self._rows = [{"tenant": self._conn.tenant, "bypassing": False}]
        elif self._conn.error is not None:
            raise self._conn.error
        else:
            self._rows = list(self._conn.rows)
        return None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        return None


class _FakeConn:
    """A record connection that answers what a test configures, and remembers."""

    def __init__(self, rows=None, *, error=None, org_id=TENANT[0]):
        self.rows = rows or []
        self.error = error
        self.org_id = org_id
        self.statements: list[tuple[str, tuple]] = []
        self.tenant = None
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = True

    # -- assertions the tests make about the ONE row query it issued ---------
    def row_statements(self):
        return [s for s in self.statements
                if "FROM public." in " ".join(s[0].split())]


def _row(**kwargs):
    """A record row for a Point — the schema's columns, not the graph's names."""
    best = {"id": "p-1", "content": "c", "point_kind": "claim",
            "status": "live", "created_at": "T", "props": {"key": "K"}}
    best.update(kwargs)
    return best


def _opener(fake):
    calls = []

    def _open(_dsn=None):
        calls.append(_dsn)
        if isinstance(fake, Exception):
            raise fake
        return fake

    _open.calls = calls
    return _open


def _cache(props):
    calls = []

    def _answer():
        calls.append(1)
        if isinstance(props, Exception):
            raise props
        return props

    _answer.calls = calls
    return _answer


# ── 1. the decision is a registry that names its exclusions ────────────────


def test_the_registry_serves_the_anchored_surface_and_nothing_else():
    assert set(rs.served_reads()) == {
        rs.READ_POINT_BY_ID, rs.READ_NODE_BY_KEY, rs.READ_ENTITY_UNION_BY_ID}
    # The exclusions are part of the decision, not an omission.
    assert set(rs.not_served_reads()) == {
        "anchored-neighbours", "anchored-ep-scalars", "auto-detect-by-id",
        "entity-accessor", "internal-accessor", "selfhost-endpoint",
        "session-accessor", "whole-graph",
    }


#: A served read whose boundary is a UNION over labels, or a TEMPLATE over labels,
#: has no ONE ``(label, property)`` coordinate — and minting a placeholder pair for
#: it would hand `declared_key(*coordinate)` a coordinate no store can resolve
#: (``"Label"`` is not a ``node_label``; ``"interface-E key"`` is not a property).
#: These reads carry ``coordinate=None`` and state their shape in
#: ``cypher``/``reason`` instead — pinned here, so the exception cannot be claimed
#: silently, and so there is ONE rule rather than an exemption carved out of it.
#:
#: ⛔ ``{read: the token its `cypher` must carry}``, not a bare set (#13392 review:
#: the set version had weakened the shape claim to *non-emptiness* — `assert
#: read.cypher and read.reason` — so "this read's `cypher` says it is a union"
#: stopped being asserted by anything once the TEMPLATE read joined the set. The
#: token is what keeps `coordinate=None` a STATED shape rather than an exemption
#: nothing checks. `READ_NODE_BY_KEY`'s token is its unfilled placeholders: it is
#: a TEMPLATE over labels, so no concrete label appears in its `cypher`.
MULTI_COORDINATE_READS: dict[str, str] = {
    rs.READ_ENTITY_UNION_BY_ID: "union",
    rs.READ_NODE_BY_KEY: "<Label>",
}


def test_every_served_read_carries_its_parity_rule_and_its_coordinate():
    for name in rs.served_reads():
        read = rs.ANCHORED_READS[name]
        assert read.parity, name
        assert read.cypher, name
        if read.coordinate is None:
            assert name in MULTI_COORDINATE_READS, (
                f"{name} declares no coordinate and is not a declared "
                f"multi-coordinate read — every served read either carries a real "
                f"(label, property) pair or says here why it cannot")
            assert read.cypher and read.reason, name
            shape = MULTI_COORDINATE_READS[name]
            assert shape.lower() in read.cypher.lower(), (
                f"{name} declares itself a multi-coordinate read ({shape!r}), but "
                f"its cypher does not say so: {read.cypher!r} — the shape claim is "
                f"what keeps `coordinate=None` from being a silent exemption"
                f" (#13392 review: 'non-empty' is not a shape)")
        else:
            label, prop = read.coordinate
            assert label and prop, name
            assert label not in {"Label", "union"}, (
                f"{name}'s coordinate label {label!r} is a PLACEHOLDER — it names "
                f"no stored label, so declared_key(*coordinate) mints a coordinate "
                f"nobody can resolve (#13353 review, finding 6). A read that is a "
                f"template or a union has no one coordinate: give it `None` and "
                f"declare it in MULTI_COORDINATE_READS.")


def test_every_exclusion_names_who_else_answers_the_same_read():
    """An exclusion must name the OTHER caller-facing surface, not just say no.

    `internal-accessor` is the one that drifted: the SDK accessor is reached by
    the hosted endpoint AND by the MCP tools, so a reason naming only the
    endpoint under-states what the exclusion covers — and the registry is the
    artifact a lane reads.
    """
    reason = rs.ANCHORED_READS["internal-accessor"].reason
    # The CANONICAL route, not its retired alias: `tortoise_get_point` is listed
    # in `tool_registry.RETIRED_USE_INSTEAD`, so naming only it points a reader
    # at a tool the registry no longer advertises.
    assert "tortoise_get_entity" in reason and 'type=\"point\"' in reason
    assert "RETIRED" in reason
    assert "hosted endpoint" in reason
    # ... and it must say WHY they are not wired, not merely that they are not.
    assert "org credential" in reason
    # A SECOND accessor carries the same hazard and must be its own exclusion —
    # the BARE `tortoise_get_entity(id)` reaches `TortoiseSDK.get_entity`, while
    # the typed `type="point"` form reaches `get_point` (the row above).
    entity = rs.ANCHORED_READS["entity-accessor"].reason
    assert "get_entity" in entity
    assert "tortoise_get_entity" in entity
    assert "mid-write" in entity


def test_an_exclusion_without_a_reason_is_refused_at_construction():
    with pytest.raises(ValueError):
        rs.AnchoredRead(name="x", status=rs.NOT_SERVED, cypher="MATCH ...")
    with pytest.raises(ValueError):
        rs.AnchoredRead(name="y", status=rs.SERVED, cypher="MATCH ...",
                        coordinate=("Point", "id"))


# ── 2. no silent fallback — structural ─────────────────────────────────────


def test_the_record_read_has_no_cache_handle_in_its_signature():
    for fn in (rs.read_node, rs.read_point):
        params = set(inspect.signature(fn).parameters)
        assert params <= {"conn", "org_id", "graph_id", "label", "key",
                          "point_id"}, (fn.__name__, params)


def test_the_module_imports_no_graph_driver():
    """The IMPORT graph, not the prose: this module cannot reach a graph client."""
    import ast

    tree = ast.parse(inspect.getsource(rs))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(("." * (node.level or 0)) + (node.module or ""))
    forbidden = {"falkordb", "tortoise.projection", ".projection", ".sdk",
                 "tortoise.sdk", ".embedded_lifecycle", ".embedded"}
    assert not (imported & forbidden), sorted(imported & forbidden)


def test_record_mode_never_consults_the_cache():
    conn = _FakeConn(rows=[_row()])
    cache = _cache(AssertionError("the cache was consulted in record mode"))
    answer = rs.serve_point(tenant=TENANT, point_id="p-1",
                            cache_answer=cache, connect=_opener(conn),
                            mode=rs.MODE_RECORD)
    assert cache.calls == []
    assert answer.served_from == "record"
    assert answer.props["content"] == "c"


def test_off_mode_never_opens_the_record():
    """The default MUST stay byte-identical: no DSN, no connection, no import."""
    conn = _FakeConn(rows=[_row()])
    opener = _opener(conn)
    cache = _cache({"id": "p-1", "content": "from the cache"})
    answer = rs.serve_point(tenant=TENANT, point_id="p-1",
                            cache_answer=cache, connect=opener,
                            mode=rs.MODE_OFF)
    assert opener.calls == []
    assert conn.statements == []
    assert answer.served_from == "cache"
    assert answer.fallback_reason is None      # nothing was skipped
    assert answer.props["content"] == "from the cache"


# ── 3. absence ≠ impairment ────────────────────────────────────────────────


def test_a_record_miss_is_an_absence_in_record_mode():
    conn = _FakeConn(rows=[])
    cache = _cache(AssertionError("must not consult the cache"))
    answer = rs.serve_point(tenant=TENANT, point_id="gone",
                            cache_answer=cache, connect=_opener(conn),
                            mode=rs.MODE_RECORD)
    assert answer.props is None and answer.found is False
    assert answer.served_from == "record"
    assert cache.calls == []


@pytest.mark.parametrize("failure", [
    OSError("connection refused"),          # the driver / the door
    rs.RecordUnavailable("no record DSN"),  # an outage the seam reports
])
def test_an_unreadable_record_is_not_an_absence(failure):
    """BOTH arms of the failure path raise in record mode — no arm falls back."""
    cache = _cache({"id": "p-1"})
    with pytest.raises(rs.RecordUnavailable):
        rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=cache,
                       connect=_opener(failure), mode=rs.MODE_RECORD)
    assert cache.calls == [], "record mode must not fall back, even on an outage"


def test_a_preferred_fallback_is_named_and_counted():
    rs.reset_fallback_counts()
    cache = _cache({"id": "p-1", "content": "cache copy"})
    answer = rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=cache,
                            connect=_opener(OSError("down")),
                            mode=rs.MODE_PREFER)
    assert answer.served_from == "cache"
    assert answer.fallback_reason == rs.FALLBACK_RECORD_UNAVAILABLE
    assert answer.as_wire() == {"servedFrom": "cache",
                                "fallbackReason": "record-unavailable"}
    assert rs.fallback_counts() == {rs.FALLBACK_RECORD_UNAVAILABLE: 1}

    # A MISS is a different reason: it repairs by backfill, not by ops.
    answer = rs.serve_point(tenant=TENANT, point_id="gone", cache_answer=cache,
                            connect=_opener(_FakeConn(rows=[])),
                            mode=rs.MODE_PREFER)
    assert answer.fallback_reason == rs.FALLBACK_RECORD_MISS
    assert rs.fallback_counts() == {rs.FALLBACK_RECORD_UNAVAILABLE: 1,
                                    rs.FALLBACK_RECORD_MISS: 1}


def test_an_unknown_fallback_reason_is_refused():
    with pytest.raises(ValueError):
        rs.note_fallback("because")


# ── the DEFERRED cache answer (#10602 review, ISSUE 1) ────────────────────


def test_a_deferred_cache_answer_names_the_reason_and_counts_nothing():
    """``cache_answer=None`` (prefer): the seam decides, the CALLER reads.

    ``get_point`` runs the record consult on the read lane and the cache's COLD
    OPEN on the construction lane, because the two are budgeted differently and
    one synchronous callback cannot honour both bounds. So the seam keeps the
    DECISION — whether to fall back, and the named reason why — and hands the
    execution back through :class:`CacheAnswerRequired`.

    Nothing is counted on the way out: the fallback is counted by
    :func:`answered_by_cache` when a cache read actually answers, so a read that
    never came back contributes no increment (the metric means "answered by the
    cache").

    RED on the pre-fix shape: deferral did not exist, so ``cache_answer=None``
    raised a ``TypeError`` from inside the seam instead of naming the reason.
    """
    rs.reset_fallback_counts()

    with pytest.raises(rs.CacheAnswerRequired) as miss:
        rs.serve_point(tenant=TENANT, point_id="gone", cache_answer=None,
                       connect=_opener(_FakeConn(rows=[])),
                       mode=rs.MODE_PREFER)
    assert miss.value.reason == rs.FALLBACK_RECORD_MISS

    with pytest.raises(rs.CacheAnswerRequired) as down:
        rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=None,
                       connect=_opener(OSError("connection refused")),
                       mode=rs.MODE_PREFER)
    assert down.value.reason == rs.FALLBACK_RECORD_UNAVAILABLE

    assert rs.fallback_counts() == {}, (
        "a deferred fallback counted before anything answered — the count means "
        "'answered by the cache' and must land with the answer")


def test_a_deferred_cache_answer_never_hides_a_structural_refusal():
    """Deferral moves the cache read, not the error taxonomy.

    A tenancy MISCONFIGURATION is a fault (500 at the route), never a fallback:
    it must escape the deferred shape unchanged, exactly as it escapes the
    callback shape.
    """
    from tortoise.record_projection import RecordProjectionError

    def _boom(_dsn):
        raise RecordProjectionError(
            "the connecting role BYPASSES RLS — arm TORTOISE_RECORD_DSN with "
            "tortoise_record_app")

    with pytest.raises(RecordProjectionError):
        rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=None,
                       connect=_boom, mode=rs.MODE_PREFER)


def test_the_deferred_shape_is_prefer_only():
    """``off`` has no other answer and ``record`` never needs one.

    A missing callback in ``off`` mode would be a silent "nothing to serve"; in
    ``record`` mode the real callback is passed so the never-called contract
    stays visible at the call site. Both are refused loudly.
    """
    for mode in (rs.MODE_OFF, rs.MODE_RECORD):
        with pytest.raises(ValueError):
            rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=None,
                           connect=_opener(_FakeConn(rows=[_row()])),
                           mode=mode)


def test_answered_by_cache_counts_with_the_answer_and_names_it():
    """The one place a LANDED fallback is recorded, for both fallback shapes."""
    rs.reset_fallback_counts()
    answer = rs.answered_by_cache(
        read=rs.READ_POINT_BY_ID, coordinate="Point:p-1",
        props={"id": "p-1", "content": "cache"},
        reason=rs.FALLBACK_RECORD_MISS)
    assert answer.served_from == "cache"
    assert answer.fallback_reason == rs.FALLBACK_RECORD_MISS
    assert answer.props == {"id": "p-1", "content": "cache"}
    assert rs.fallback_counts() == {rs.FALLBACK_RECORD_MISS: 1}

    with pytest.raises(ValueError):
        rs.answered_by_cache(read=rs.READ_POINT_BY_ID, coordinate="Point:p-1",
                             props=None, reason="because")


# ── the anchor ─────────────────────────────────────────────────────────────


def test_the_anchor_predicate_is_in_the_sql():
    conn = _FakeConn(rows=[_row()])
    rs.read_point(conn, org_id="org_t", graph_id="g_t", point_id="p-1")
    (sql, params), = conn.row_statements()
    flat = " ".join(sql.split())
    assert "FROM public.point" in flat
    assert "org_id = %s" in flat
    assert "graph_id = %s" in flat
    assert "node_key = %s" in flat, (
        "the identity-contract column is the anchor: it is the PK (indexed) and "
        "the schema's CHECK pins it to the label's key property")
    assert "LIMIT 2" in flat, "the bind check is LIMIT 2, not a page size"
    assert params == ("org_t", "g_t", "p-1")


def test_the_table_and_key_come_from_the_schema_not_from_the_caller():
    """Every record label resolves to the schema's own table + key column."""
    for label in NODE_TABLES:
        key = "k-bind"
        conn = _FakeConn(rows=[])
        rs.read_node(conn, org_id="o", graph_id="g", label=label, key=key)
        (sql, params), = conn.row_statements()
        flat = " ".join(sql.split())
        assert f"FROM public.{NODE_TABLES[label]}" in flat
        # The column is a CONSTANT, never interpolated from the request; the
        # schema's CHECK pins it to `snake(KEY_PROPERTY[label])` per label.
        assert f"{rs.NODE_KEY_COLUMN} = %s" in flat
        assert params == ("o", "g", key)


def test_the_anchor_must_bind():
    """Two rows for a primary-keyed coordinate = the predicate did not restrict."""
    conn = _FakeConn(rows=[_row(), _row(id="other")])
    with pytest.raises(rs.AnchorDidNotBind):
        rs.read_point(conn, org_id="org_t", graph_id="g_t", point_id="p-1")
    # ... and it is NOT swallowed by the preferred mode's fallback.
    cache = _cache({"id": "p-1"})
    with pytest.raises(rs.AnchorDidNotBind):
        rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=cache,
                       connect=_opener(conn), mode=rs.MODE_PREFER)
    assert cache.calls == []


def test_an_unknown_label_is_a_refusal_not_an_empty_answer():
    conn = _FakeConn(rows=[])
    with pytest.raises(rs.RecordServeError):
        rs.read_node(conn, org_id="o", graph_id="g", label="NotALabel", key="k")


def test_the_read_installs_the_tenant_scope():
    conn = _FakeConn(rows=[_row()])
    rs.read_point(conn, org_id="org_t", graph_id="g_t", point_id="p-1")
    flat = [" ".join(s[0].split()) for s in conn.statements]
    assert any(s.startswith(TENANT_GUC_SQL.split("(")[0].strip()) for s in flat), (
        "an UNscoped read under RLS returns zero rows — which would be a false "
        "absence, the one answer this module must never invent")
    assert any("bypassing" in s for s in flat), (
        "the role posture is verified on the read door too (#9600)")


# ── 4. parity: the rule ────────────────────────────────────────────────────


GRAPH_POINT = {
    "id": "p-1", "content": "c", "pointKind": "claim", "status": "live",
    "createdAt": "T", "is_operator": False, "key": "K",
    "content_hash": "abc", "ep_dirty": True, "ep_dirty_at": 1,
}


def test_parity_explains_the_carve_out_and_finds_nothing_else():
    record = {"id": "p-1", "content": "c", "pointKind": "claim",
              "status": "live", "createdAt": "T", "is_operator": False,
              "key": "K"}
    diff = rs.parity_difference(GRAPH_POINT, record, label="Point")
    assert diff.clean, diff.as_dict()
    assert set(diff.explained_missing) == {"content_hash", "ep_dirty",
                                           "ep_dirty_at"}
    # The explanation is the SCHEMA's, not a list this test curates.
    assert set(diff.explained_missing) <= _refused("point")


def test_parity_reddens_on_an_unexplained_absence():
    record = {"id": "p-1", "pointKind": "claim", "status": "live",
              "createdAt": "T", "is_operator": False, "key": "K"}  # no content
    diff = rs.parity_difference(GRAPH_POINT, record, label="Point")
    assert not diff.clean
    assert set(diff.unexplained_missing) == {"content"}


def test_parity_reddens_on_an_invented_field():
    record = {"id": "p-1", "content": "c", "pointKind": "claim",
              "status": "live", "createdAt": "T", "is_operator": False,
              "key": "K", "aFieldTheRecordMadeUp": 1}
    diff = rs.parity_difference(GRAPH_POINT, record, label="Point")
    assert not diff.clean
    assert set(diff.invented) == {"aFieldTheRecordMadeUp"}


def test_parity_reddens_on_a_changed_value():
    record = {"id": "p-1", "content": "DIFFERENT", "pointKind": "claim",
              "status": "live", "createdAt": "T", "is_operator": False,
              "key": "K"}
    diff = rs.parity_difference(GRAPH_POINT, record, label="Point")
    assert not diff.clean
    assert set(diff.changed) == {"content"}


def test_a_field_both_stores_carry_is_always_compared():
    """The carve-out explains an ABSENCE; it never excuses a VALUE.

    This is what keeps a caller's own re-derivation honest: the served endpoint
    recomputes `content_hash` into its response, and a wrong recomputation must
    redden rather than hide behind the carve-out.
    """
    record = {"id": "p-1", "content": "c", "pointKind": "claim",
              "status": "live", "createdAt": "T", "is_operator": False,
              "key": "K", "content_hash": "WRONG"}
    diff = rs.parity_difference(GRAPH_POINT, record, label="Point")
    assert not diff.clean
    assert set(diff.changed) == {"content_hash"}


def test_a_fold_on_create_default_is_not_an_invention():
    """`Object.objectKind`/`title` are cache-side `ON CREATE` constants (#9634)."""
    cache = {"name": "acme", "objectKind": "other", "title": ""}
    record = {"name": "acme"}
    diff = rs.parity_difference(cache, record, label="Object")
    assert diff.clean, diff.as_dict()


def test_a_not_projectable_column_is_EXPLAINED_and_not_a_projection_gap():
    """#10394 door 2, from the SERVED side: the deny must not read as a gap.

    ⛔ WHY THIS IS ITS OWN ARM AND NOT A RESTATEMENT OF THE CARVE-OUT ONE. The
    carve-out (`_refused`) explains a field the SCHEMA forbids the record to
    hold. `cache_projection.CACHE_FORBIDDEN_COLUMNS` is the opposite case — a
    field the record DOES hold and the projection must not materialise (§9.1/D1
    on `source`/`event`, `#10394`) — and without its own explanation here a cache
    node that still holds the pre-purge prose is reported as an
    `unexplained_missing` PROJECTION GAP, whose only sanctioned repair in this
    module is a re-projection. That is an instruction to re-open the door the
    projection exists to keep shut, on the very pair this change closes.

    The control arm is the other half: a genuinely unexplained field still
    reddens, so the new explanation is one declared class and not a blanket
    amnesty.
    """
    from tortoise.cache_projection import cache_forbidden_columns, node_from_row

    prose = "the S1 narrative"
    # #15702 slice 2 — a `:Source` row's contract key is its `id`; the url is
    # the lookup property beside it.
    row = {"id": "src_door2", "url": "docs/door-2.md", "title": "door 2",
           "story_arc": prose}
    # The map the serve path returns for that row.
    served = dict(node_from_row("Source", row).props)

    diff = rs.parity_difference(dict(row), served, label="Source")
    assert diff.clean, diff.as_dict()
    assert set(diff.explained_missing) == {"story_arc"}, diff.as_dict()
    # The explanation is the DECLARATION's, not a list curated here.
    assert set(diff.explained_missing) <= cache_forbidden_columns("source")

    # ⚠️ AND IT IS SPELLED IN GRAPH VOCABULARY: `parity_difference` compares
    # `cache_props` keys (GRAPH property names) while `CACHE_FORBIDDEN_COLUMNS`
    # holds RECORD COLUMN names, so the arm widens through the placement table —
    # the contract `cache_projection.cache_forbidden_columns` states and the
    # `props`-tail filter honours.
    # ⛔ NON-VACUOUS BY CONSTRUCTION, not by promise. A leg over the DECLARED set
    # would pass on a column-names-only comparison too: today's only entry
    # (`story_arc`) spells one way on both tables, so it would pin nothing and a
    # revert of the widen would stay green. This leg installs a real AMBIGUOUS
    # column as a stand-in — `source.session_id` → `sessionId` / `session_id` —
    # and asserts BOTH spellings, the same shape
    # `test_9555_narrative_cache_rebuild.py` arm (2c) uses, so the two graph-side
    # consumers are pinned by one method rather than by two promises.
    import tortoise.cache_projection as _cp

    original = _cp.CACHE_FORBIDDEN_COLUMNS
    ambiguous_spellings = _cp.placement_spellings().get("source", {}).get(
        "session_id", ())
    assert len(ambiguous_spellings) > 1, (
        "`source.session_id` is no longer a multi-spelled column, so this leg's "
        f"stand-in proves nothing about ambiguity (spellings: {ambiguous_spellings})")
    try:
        _cp.CACHE_FORBIDDEN_COLUMNS = dict(original)
        _cp.CACHE_FORBIDDEN_COLUMNS["source"] = (
            frozenset(original.get("source", frozenset())) | {"session_id"})
        for spelled in ambiguous_spellings:
            only_cache = rs.parity_difference({spelled: "S"}, {"url": "u"},
                                              label="Source")
            assert spelled in only_cache.explained_missing, (
                "the parity arm matched only the COLUMN spelling, so an AMBIGUOUS "
                "not-projectable column is reported as an unexplained PROJECTION "
                "GAP — whose only sanctioned repair is a re-projection, i.e. "
                f"#10394's door re-opened. spelling={spelled!r} "
                f"got {only_cache.as_dict()}")
    finally:
        _cp.CACHE_FORBIDDEN_COLUMNS = original

    # …and the amnesty is exactly that class, not every absence.
    gap = rs.parity_difference({"url": "u", "unexplained_prop": "x"},
                               {"url": "u"}, label="Source")
    assert set(gap.unexplained_missing) == {"unexplained_prop"}, gap.as_dict()


def test_a_not_projectable_column_in_the_RECORD_is_NOT_an_invention():
    """#10394 door 2, the MIRROR: a declared asymmetry has TWO directions.

    ⛔ WHY THE ARM ABOVE DOES NOT COVER THIS. It hands the RAW row to
    ``cache_props`` and the projector's map to ``record_props`` — the direction a
    legacy cache node produces. The INVERSION is what a RAW-SQL audit of a
    production pair is handed (the record read with the auditor's own SQL; the
    cache answer is the projector's map), and the ``invented`` loop said *"a
    record field the cache lacks ⇒ the record path made up a field"* without
    asking either declaration. Measured before this arm existed: ``invented:
    ['story_arc']``, ``clean: False`` — i.e. this rule reported the exact state
    the projection exists to create as a RED, and the only sanctioned repair for
    ``invented`` is a re-projection, which re-opens the door. A declaration that
    explains one direction has to explain both, or it is a rule that forbids the
    fix.

    ⚠️ DEFENSIVE for the SANCTIONED shape, and operative for that raw-SQL one
    (#11184 review, P3): `read_node`'s map is the projector's `node_from_row`
    map (plus the event-stream `status` fold for the labels that have one), so a
    caller using the module's own reader cannot produce `story_arc` in this
    loop at all. Stated so the arm is not read as evidence that the `read_node`
    path needs it — it does not, and a raw row also drags the record's COLUMN
    spellings in (the false reds the module's contract sentence warns about).

    The control arm is the other half: a genuinely made-up name still reddens, so
    this is one declared class and not a blanket amnesty on the record side.
    """
    from tortoise.cache_projection import cache_forbidden_columns, node_from_row

    prose = "the S1 narrative"
    # #15702 slice 2 — a `:Source` row's contract key is its `id`; the url is
    # the lookup property beside it.
    row = {"id": "src_door2", "url": "docs/door-2.md", "title": "door 2",
           "story_arc": prose}
    served = dict(node_from_row("Source", row).props)

    diff = rs.parity_difference(served, dict(row), label="Source")
    assert diff.clean, diff.as_dict()
    assert set(diff.explained_missing) == {"story_arc"}, diff.as_dict()
    # The explanation is the DECLARATION's, not a list curated here.
    assert set(diff.explained_missing) <= cache_forbidden_columns("source")

    # …and the amnesty is that class only, in this direction too.
    invented = rs.parity_difference(served,
                                   {**row, "aFieldTheRecordMadeUp": 1},
                                   label="Source")
    assert set(invented.invented) == {"aFieldTheRecordMadeUp"}, invented.as_dict()


def test_the_DECLINED_prose_in_the_RECORD_is_not_an_invention():
    """The SAME mirror rule, applied to the OTHER declared class (#10853).

    ⛔ WHY THIS IS NOT A RESTATEMENT OF THE ARM ABOVE. That one covers
    ``CACHE_FORBIDDEN_COLUMNS``; this one covers
    ``episodic_source_declined_properties()`` — §9.1/D1's turn prose on an
    EPISODIC Source, which the record KEEPS and the projection declines. The
    ``explained_missing`` loop has known that class since #10867; the ``invented``
    loop did not, so the mirror direction reported ``invented: ['summary']`` —
    *"the record path made up a field"* — for the state #10853 deliberately
    creates. Same false RED, same wrong repair, one class over; it was found by
    measuring the general claim this change's own docstring makes about which
    classes are mirrored, not by reading the code.

    The control arms keep it honest: a name outside BOTH declarations still
    reddens, and the SAME name on a NON-episodic (document) Source is still
    explained by nothing — the decline is scoped by the node's identity, so
    blanket-explaining the pair here would decouple this arm from that scoping.

    ⚠️ DEFENSIVE for the `summary` spelling only — and MEASURED twice over
    (#11224's review, P2/P3). (1) ⛔ THIS PIN DOES NOT EXERCISE THE DENY:
    emptying `cache_projection.CACHE_FORBIDDEN_COLUMNS` leaves every assertion
    below green (MEASURED), because this pin's record side carries the DECLINE
    pair only; the deny's mirror direction has its own pin,
    `test_a_not_projectable_column_in_the_RECORD_is_NOT_an_invention` (ABOVE).
    (2) ⛔ And the mirror BRANCH it pins is NOT "defensive for the sanctioned
    shape" either: `summary` is absent from `read_node`'s map by construction,
    but `_searchText` is NOT — a post-#10000 row derives it from the topic
    lexicon, so `node_from_row` PROJECTS it (`#10965`; MEASURED: props
    `['_searchText', 'sourceKind', 'topics', 'url']`). On that population the
    SANCTIONED path reaches this branch and it FORGIVES a real gap: a cache
    answer that lost `_searchText` — the one field the Source FTS index is
    declared on — reads `clean` with `explained_missing {'_searchText'}`
    (MEASURED). That false GREEN is `#11233`'s, not this pin's; the pin's job is
    the `summary` half, where the record keeps the prose and the projection
    declines it. ⚠️ The mirror is the right SHAPE for a caller that hands the
    record side RAW (an audit that opened the record with its own SQL), exactly
    as the sibling arm ABOVE is for the deny; this pin does not feed that shape —
    its record side is the projection's own vocabulary (`{**served, …}`),
    whereas a raw row would additionally red on the record's COLUMN spellings
    (`source_kind` vs `sourceKind`, measured) — so the arm pins the decline
    MIRROR, not the raw-row contract.
    """
    from tortoise.cache_projection import episodic_source_declined_properties, node_from_row

    # ⚠️ BOTH sides are the PROJECTION's own vocabulary, which is what
    # `parity_difference` documents its arguments as (the record's answer IS
    # `node_from_row`'s map). A raw row's COLUMN spelling (`source_kind`) would
    # differ from the property's (`sourceKind`) on the five ambiguous columns and
    # the arm would then be testing the placement table, not this rule.
    episodic_row = {"id": "src_s1", "url": "session:s-1",
                   "source_kind": "agentSession",
                   "summary": "the captured turns", "_search_text": "a, b"}
    served = dict(node_from_row("Source", episodic_row).props)
    assert "summary" not in served, sorted(served)   # the decline, pre-condition
    assert served.get("sourceKind") == "agentSession", served  # the identity arm

    diff = rs.parity_difference(served, {**served, "summary": "the captured turns"},
                                label="Source")
    assert diff.clean, diff.as_dict()
    assert set(diff.explained_missing) <= episodic_source_declined_properties()
    assert set(diff.explained_missing) == {"summary"}, diff.as_dict()

    # …and it is still THAT class only, in this direction.
    invented = rs.parity_difference(
        served, {**served, "aFieldTheRecordMadeUp": 1}, label="Source")
    assert set(invented.invented) == {"aFieldTheRecordMadeUp"}, invented.as_dict()

    # The control that keeps the mirror SCOPED: the decline is decided by the
    # node's OWN identity, so on a DOCUMENT Source the same name is not declared
    # at all — a record that claims one there has genuinely invented it.
    doc_served = dict(node_from_row(
        "Source", {"id": "src_transcript", "url": "docs/transcript.md",
                   "source_kind": "document"}).props)
    assert "summary" not in doc_served, sorted(doc_served)
    doc_diff = rs.parity_difference(doc_served, {**doc_served, "summary": "a label"},
                                    label="Source")
    assert set(doc_diff.invented) == {"summary"}, doc_diff.as_dict()


def test_a_LEGACY_unserved_vector_is_CACHE_HELD_not_a_projection_gap():
    """`#11747` review, finding 2 — the declared drop is declared to the PARITY rule.

    ⛔ THE DESIGN DECISION, recorded here because the review asked for it in the
    open. `#11747` stops the projection storing a vector on a label no query leg
    serves, and it does so in the ROW→PROPERTY map (`node_from_row`) — the map
    `read_node` answers from — so that a record read cannot advertise a vector the
    cache refuses (the "live ≠ rebuild" divergence that read exists to prevent).
    The cost is that the record ANSWER no longer holds the name, so a LEGACY cache
    node that still carries it became an asymmetry this rule had no explanation
    for: MEASURED pre-fix, `clean=False, unexplained_missing={'embedding': …}` —
    a PROJECTION GAP, whose only sanctioned repair is a re-projection that can no
    longer add the field. A permanent red on a correct pair, and one that
    contradicted `record_reconcile` on the same node (`graph_only`).

    So the drop stays on the read door and the arm is added here — never the other
    way around: moving the drop off the read door would restore exactly the
    divergence the drop exists to remove.

    Both directions, on the §9.1/D1 pattern (a raw record row that still carries
    the vector is DECLARED, not an invention), and both CONTROLS keep it honest:
    a name outside the class still reddens, and on a SERVED label the same
    asymmetry is still a gap — nothing is blanket-forgiven.
    """
    from tortoise.cache_projection import (
        node_from_row,
        unserved_vector_declined_properties,
    )

    row = {"id": "s-1", "props": {"embedding": [0.1, 0.2]}}
    record_answer = dict(node_from_row("Session", row).props)
    assert "embedding" not in record_answer, sorted(record_answer)
    assert unserved_vector_declined_properties("Session") == {"embedding"}

    # (1) the LEGACY cache node — the vector is still there, the record answer is
    # not. Pre-fix this pair read `clean=False`.
    diff = rs.parity_difference({**record_answer, "embedding": [0.1, 0.2]},
                                record_answer, label="Session")
    assert diff.clean, diff.as_dict()
    assert set(diff.explained_missing) == {"embedding"}, diff.as_dict()

    # (2) MIRRORED: a RAW record row that still carries the vector is declared,
    # not an invention.
    raw = rs.parity_difference(record_answer,
                              {**record_answer, "embedding": [0.1, 0.2]},
                              label="Session")
    assert raw.clean, raw.as_dict()
    assert set(raw.explained_missing) == {"embedding"}, raw.as_dict()

    # (3a) CONTROL — a name outside the declared class still reddens.
    other = rs.parity_difference({**record_answer, "aFieldTheCacheKept": 1},
                                 record_answer, label="Session")
    assert set(other.unexplained_missing) == {"aFieldTheCacheKept"}, other.as_dict()

    # (3b) CONTROL — on a SERVED label the identical asymmetry IS a projection
    # gap: the projection can and must store that vector, so the arm must not
    # forgive it.
    assert unserved_vector_declined_properties("Point") == frozenset()
    point_answer = dict(node_from_row(
        "Point", {"id": "p-1", "embedding": [0.1, 0.2]}).props)
    assert "embedding" in point_answer, sorted(point_answer)
    without = {k: v for k, v in point_answer.items() if k != "embedding"}
    gap = rs.parity_difference(point_answer, without, label="Point")
    assert set(gap.unexplained_missing) == {"embedding"}, gap.as_dict()


# ── the stored-form rule on the CHANGED arm (#13447 review cycle 3, issue 2) ──
#
# `#13447` makes an `Object`/`Subject` pair carry `embedding` on BOTH sides for the
# first time: the record's as the float64 `jsonb` payload (#13220's column), the
# cache's as the `vecf32($embedding)` clause. The arm compared them with a bare `!=`,
# so the served-read parity instrument false-REDded on essentially every real vector
# — the defect `#8615`/`#9184` already recorded for this pair in
# `reconciliation._props_relation`. Two rows below: the stored-form agreement is
# accepted, and a genuinely different vector still reddens (nothing blanket-forgiven).


def _seam_pair(label: str, record_vector: list, cache_vector: list) -> rs.ParityDiff:
    from tortoise.cache_projection import node_from_row

    record_answer = dict(node_from_row(label, {
        "id": "e-1", "name": "Acme Corp", "embedding": list(record_vector),
        "props": {}}).props)
    assert record_answer.get("embedding") is not None, sorted(record_answer)
    cache_answer = {**record_answer, "embedding": list(cache_vector)}
    return rs.parity_difference(cache_answer, record_answer, label=label)


@pytest.mark.parametrize("label", ["Object", "Subject"])
def test_a_vector_that_agrees_at_the_STORED_WIDTH_is_not_a_CHANGED_pair(label):
    """The cache's `vecf32` rounding of the record's vector is an AGREEMENT.

    Non-vacuity: pre-fix (a bare `!=`) this reds on `changed == {'embedding'}` for
    both labels — the false RED `#13447` would otherwise publish on the very vectors
    it makes round-trip.
    """
    from tortoise.stored_form import narrow_to_stored_width

    record_vector = [0.1] * 384
    cache_vector = narrow_to_stored_width(record_vector)
    assert cache_vector is not None
    assert cache_vector != record_vector, (
        "the fixture must actually exercise the float64→float32 gap, or the "
        "assertion below cannot vary")

    diff = _seam_pair(label, record_vector, cache_vector)
    assert diff.changed == {}, diff.as_dict()
    assert diff.clean, diff.as_dict()


@pytest.mark.parametrize("label", ["Object", "Subject"])
def test_a_genuinely_different_vector_is_STILL_a_CHANGED_pair(label):
    """CONTROL — the narrowing must not bless a different vector.

    The rule narrows the RECORD side only, so a cache value that is not the rounding
    of the record's is still a divergence. Without this row the fix would be
    indistinguishable from "ignore the field".
    """
    diff = _seam_pair(label, [0.1] * 384, [0.9] * 384)
    assert set(diff.changed) == {"embedding"}, diff.as_dict()
    assert not diff.clean


def test_a_record_served_read_carries_no_derived_name():
    conn = _FakeConn(rows=[_row(content_hash="abc", ep_dirty=True)])
    props = rs.read_point(conn, org_id="org_t", graph_id="g_t", point_id="p-1")
    assert not (set(props) & _refused("point")), set(props) & _refused("point")


# ── the THIRD explanation: §9.1/D1's decline (#10867 review ISSUE 1) ────────
#
# `record_serve.parity_difference` and `record_reconcile.scan_cache_view` are two
# of the tree's THREE record↔cache field-comparison instruments (the third,
# `tools/turn_parity_census.py`, compares turn rows rather than Source nodes and
# so is not touched by this decline). #10853 taught `scan_cache_view` that an
# episodic Source's turn prose is CACHE-OWNED; leaving `parity_difference`
# unaware made a DECLARED asymmetry and a real projection gap the same red — the
# "signal indistinguishable from noise" class this change grades P1 elsewhere.

#: A legacy episodic Source as it actually sits in the CACHE: the capture still
#: writes and journals the prose at this head, so the node carries the pair.
LEGACY_SESSION_NODE = {
    "id": "s-1",
    "url": "session:abc",
    "sourceKind": "agentSession",
    "title": "a session",
    "summary": "the user asked for the record to hold the turn text",
    "_searchText": "the user asked for the record to hold the turn text",
}


def _narrowed_record_source(**over: object) -> dict:
    """The record's answer for that node — built through the PROJECTION itself.

    Not a hand-written map on purpose: the record side of this comparison is
    ``cache_projection.node_from_row`` (the same map ``read_node`` returns), so
    the leg exercises the real narrowing instead of restating its outcome.
    """
    from tortoise.cache_projection import node_from_row

    row = {"id": "s-1", "url": "session:abc", "source_kind": "agentSession",
           "title": "a session",
           "summary": "the user asked for the record to hold the turn text",
           "_search_text": "the user asked for the record to hold the turn text"}
    row.update(over)
    return dict(node_from_row("Source", row).props)


def test_parity_explains_the_episodic_source_decline_instead_of_reddening():
    """The recorded prose is DECLINED by the projection, so it is not a gap."""
    record = _narrowed_record_source()
    assert "summary" not in record and "_searchText" not in record, (
        "the projection did not narrow the row — this leg would then prove "
        "nothing about the explanation it is here to pin")

    diff = rs.parity_difference(LEGACY_SESSION_NODE, record, label="Source")
    assert diff.clean, diff.as_dict()
    assert set(diff.explained_missing) >= {"summary", "_searchText"}, diff.as_dict()
    # The explanation is the PROJECTION's declaration, not a list this test
    # curates — a name added to the decline is explained without touching here.
    from tortoise.cache_projection import episodic_source_declined_properties
    assert set(diff.explained_missing) <= episodic_source_declined_properties()


def test_parity_reddens_on_the_same_names_for_a_document_source():
    """The decline is keyed on the two IDENTITY arms, so a document keeps its own.

    This is the negative direction, and it is the one that matters: a rule that
    fired on every Source would explain away a REAL projection gap on every
    transcript document in the cache — the mirror of the defect the decline
    exists to avoid.
    """
    document_node = {"id": "s-2", "url": "corpus://notes/session.md",
                     "sourceKind": "agentSession", "title": "a document",
                     "summary": "a document abstract", "_searchText": "abstract"}
    record = {"id": "s-2", "url": "corpus://notes/session.md",
              "sourceKind": "agentSession", "title": "a document"}
    diff = rs.parity_difference(document_node, record, label="Source")
    assert not diff.clean, (
        "a DOCUMENT Source's own summary was explained away — the decline is "
        "not scoped to the identity arms")
    assert set(diff.unexplained_missing) == {"summary", "_searchText"}, diff.as_dict()


def test_parity_explains_only_the_declined_names_on_a_session_source():
    """Scoped by NAME too: the identity opens the decline, it does not blanket it."""
    node = dict(LEGACY_SESSION_NODE, aFieldTheRecordMadeUp="x")
    diff = rs.parity_difference(node, _narrowed_record_source(), label="Source")
    assert not diff.clean, diff.as_dict()
    assert set(diff.unexplained_missing) == {"aFieldTheRecordMadeUp"}, diff.as_dict()


# ── the mode ───────────────────────────────────────────────────────────────


def test_the_mode_is_off_unless_it_names_a_store(monkeypatch):
    monkeypatch.delenv(rs.RECORD_SERVE_ENV, raising=False)
    assert rs.serve_mode() == rs.MODE_OFF
    for off in ("", "  ", "0", "false", "no", "off", "1", "true", "yes", "on",
                "recordd"):
        monkeypatch.setenv(rs.RECORD_SERVE_ENV, off)
        assert rs.serve_mode() == rs.MODE_OFF, off
    for on in ("record", "RECORD", " Record ", "prefer", "PREFER"):
        monkeypatch.setenv(rs.RECORD_SERVE_ENV, on)
        assert rs.serve_mode() == on.strip().lower()


# ── the endpoint seam — S9's shape, DB-free ────────────────────────────────


def _call_endpoint(monkeypatch, point_id="p-1", *, cache="unusable"):
    """Drive the REAL route function; `cache` is how the graph answers.

    ``unusable`` (the default) raises the moment the cache is touched — the
    record-served read must never reach it. ``empty`` answers "no such point",
    which is what a `prefer`-mode fallback needs in order to produce a 404 that
    still carries its attribution. ``props`` answers a point carrying its own
    property named like an attribution field, and ``confidence`` answers one
    carrying the schema-refused `confidence` that `off` mode round-trips (#4032)
    while an armed read cannot.
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as api

    class _SpySDK:
        def _get_proj(self):
            if cache == "unusable":  # pragma: no cover - the default arm
                raise AssertionError("the endpoint touched the cache")

            class _G:
                def query(self, *_a, **_k):
                    class _R:
                        # `props` serves a point that carries its OWN property
                        # named like the attribution field, which is what the
                        # reserved-name rule is about.
                        result_set: ClassVar[list] = (
                            [[{"id": "p-1", "content": "cache",
                               "pointKind": "claim", "status": "live",
                               "servedFrom": "user-owned",
                               "confidence": 0.8}]] if cache == "props"
                            else [[{"id": "p-1", "content": "cache",
                                   "pointKind": "claim", "status": "live",
                                   "confidence": 0.8}]] if cache == "confidence"
                            else [])
                    return _R()
            return type("P", (), {"g": _G()})()

    async def _sdk(_org, **_kwargs):  # #10602: the seam grew
        built.append(_org)
        return _SpySDK()

    def _no_direct_sdk(*_a, **_k):
        raise AssertionError("the endpoint constructed an SDK directly")

    built: list = []
    # #7970: the route reaches the cache ONLY through the bounded graph-lane seam
    # (`_data_sdk_offloaded`, #3498), which is also the seam the pre-PR code used,
    # so this spy proves "record mode built no handle" on the real path.
    # `_make_sdk` is the OTHER member of the repo's `_SDK_CONSTRUCTION_SEAMS`
    # (tests/test_read_routes_loop_responsiveness.py), so it is trapped too.
    monkeypatch.setattr(api, "_data_sdk_offloaded", _sdk)
    monkeypatch.setattr(api, "_make_sdk", _no_direct_sdk)
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: TENANT)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)
    org = {"id": "org_t", "graph_id": "g_t"}
    try:
        body = asyncio.run(api.get_point(point_id, org=org))
        return body, None, built
    except HTTPException as e:  # pragma: no cover - the failure arms below
        return None, e, built


def test_the_endpoint_answers_from_the_record_with_the_cache_unusable(monkeypatch):
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[_row()])))
    body, err, _built = _call_endpoint(monkeypatch)
    assert err is None
    assert body["servedFrom"] == "record"
    assert body["kind"] == "claim"          # pointKind → kind still applied
    assert body["content"] == "c"
    # `content_hash` is refused as a column, so the endpoint RE-DERIVES it with
    # the writer's own function rather than dropping the field.
    from tortoise.sdk import _content_hash

    assert body["content_hash"] == _content_hash("c")
    assert "ep_dirty" not in body


def test_an_armed_read_drops_the_refused_names_the_cache_answer_carries(monkeypatch):
    """An ARMED read omits `confidence`; the SAME read in `off` mode carries it.

    `public.point` has no `confidence` column and `chk_point_props_no_derived`
    refuses it as a `props` key, so the record cannot answer it — but it is a
    first-class field of THIS route in `off` mode (added for #4032 precisely
    because the REST boundary had been silently dropping it). An armed
    deployment therefore answers a point without a field the same route answers
    with, and `servedFrom` says which STORE answered, never which FIELDS it could
    not: the omission is invisible on the wire, so the endpoint's docstring must
    name it. This pins both halves — the disclosure half is what reddens on the
    pre-fix text, which claimed the differences were exactly two.
    """
    import tortoise.hosted_api as api

    rs.reset_fallback_counts()
    monkeypatch.delenv(rs.RECORD_SERVE_ENV, raising=False)
    off_body, err, _built = _call_endpoint(monkeypatch, cache="confidence")
    assert err is None
    assert off_body["confidence"] == 0.8, (
        "off mode is byte-identical: a stored `confidence` still passes through")

    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[_row()])))
    body, err, _built = _call_endpoint(monkeypatch)
    assert err is None and body["servedFrom"] == "record"
    assert "confidence" not in body, (
        "the record cannot answer a schema-refused name, so it must be ABSENT")
    doc = api.get_point.__doc__ or ""
    assert "confidence" in doc, (
        "the ONLY artifact a caller/operator reads to learn what arming changes "
        "omitted the one difference they can see on the wire")


def test_the_endpoint_never_turns_an_impaired_record_into_404(monkeypatch):
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(rs, "open_record",
                        _opener(OSError("connection refused")))
    body, err, _built = _call_endpoint(monkeypatch)
    assert body is None and err is not None
    assert err.status_code == 503, (
        "'the record could not be asked' is NOT 'no such point' — a 404 here "
        "would be a false absence (§17.2's rule, mirrored)")


def test_a_preferred_miss_keeps_its_attribution_on_the_404(monkeypatch):
    """A 404 is an ANSWERED read: a counted fallback must not become invisible."""
    rs.reset_fallback_counts()
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[])))
    body, err, _built = _call_endpoint(monkeypatch, cache="empty")
    assert body is None and err is not None
    assert err.status_code == 404
    assert err.detail["servedFrom"] == "cache"
    assert err.detail["fallbackReason"] == rs.FALLBACK_RECORD_MISS
    assert rs.fallback_counts() == {rs.FALLBACK_RECORD_MISS: 1}


def test_the_default_path_carries_no_attribution_at_all(monkeypatch):
    """OFF is byte-identical: no `servedFrom`, no `fallbackReason`, no record."""
    rs.reset_fallback_counts()
    monkeypatch.delenv(rs.RECORD_SERVE_ENV, raising=False)
    monkeypatch.setattr(rs, "open_record",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("off mode opened the record")))
    _body, err, _built = _call_endpoint(monkeypatch, cache="empty")
    assert err is not None and err.status_code == 404
    assert err.detail == "Point not found"  # the pre-#7970 shape, a plain string
    assert rs.fallback_counts() == {}


def test_the_endpoint_passes_the_mode_it_routed_on(monkeypatch):
    """The routed mode reaches `serve_point` as a PARAMETER, not re-derived.

    It pins the wiring, not the absence of a re-read: the env and the parameter
    agree here, so a `serve_point` that ignored `mode` would still agree.
    """
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[_row()])))
    seen = {}
    real = rs.serve_point

    def _spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(rs, "serve_point", _spy)
    body, err, _built = _call_endpoint(monkeypatch)
    assert err is None and body["servedFrom"] == "record"
    assert seen["mode"] == rs.MODE_RECORD


def test_a_retracted_point_keeps_the_attribution_too(monkeypatch):
    """Both 404 arms carry attribution — the tombstone arm is still an answer."""
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(rs, "open_record",
                        _opener(_FakeConn(rows=[_row(status="retracted")])))
    body, err, _built = _call_endpoint(monkeypatch)
    assert body is None and err is not None
    assert err.status_code == 404
    assert err.detail["servedFrom"] == "record"


def test_the_endpoint_still_404s_a_real_absence_in_record_mode(monkeypatch):
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[])))
    body, err, _built = _call_endpoint(monkeypatch)
    assert body is None and err is not None and err.status_code == 404


def test_the_endpoint_prefers_the_cache_with_a_named_reason(monkeypatch):
    rs.reset_fallback_counts()
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[])))
    import tortoise.hosted_api as api

    class _CacheSDK:
        def _get_proj(self):
            class _G:
                def query(self, *_a, **_k):
                    class _R:
                        result_set: ClassVar[list] = [[
                            {"id": "p-1", "content": "cache",
                             "pointKind": "claim"}]]
                    return _R()
            return type("P", (), {"g": _G()})()

    async def _sdk(_org, **_kwargs):  # #10602: the seam grew
        # `attach_projection` — these stubs mirror its signature so a keyword the
        # route now passes cannot turn every record-mode case into a TypeError.
        return _CacheSDK()

    # #7970/#10602: `prefer` builds its handle LAZILY — only once the record has
    # not answered — through the bounded graph-lane seam (`_data_sdk_offloaded`,
    # #3498); `record` constructs nothing. So the spy records the seam's calls,
    # and this arm's fallback is what consults the cache.
    monkeypatch.setattr(api, "_data_sdk_offloaded", _sdk)
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: TENANT)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)
    body = asyncio.run(api.get_point("p-1", org={"id": "org_t",
                                                 "org_id": "org_t"}))
    assert body["servedFrom"] == "cache"
    assert body["fallbackReason"] == rs.FALLBACK_RECORD_MISS
    assert body["content"] == "cache"
    assert rs.fallback_counts() == {rs.FALLBACK_RECORD_MISS: 1}


# ── #7970 review findings — the arms those fixes exist to hold ─────────────


def test_record_mode_builds_no_cache_handle_at_all(monkeypatch):
    """The ENDPOINT, not just `serve_point`, must be cache-free in `record` mode.

    Measured defect this pins: the route built its data SDK *before* reading the
    mode, and `_data_sdk` runs `_assert_graph_owned` — whose probe failure is a
    **403 GRAPH_NOT_FOUND**, an impairment answered as absence. So "answers from
    the record with the graph engine stopped" was true of `serve_point` and false
    of the shipped route. Patching the SDK FACTORY (the route's own seam) is what
    makes the claim observable: a construction here is the regression.
    """
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[_row()])))
    body, err, built = _call_endpoint(monkeypatch)
    assert err is None and body["servedFrom"] == "record"
    assert built == [], (
        "record mode constructed a cache handle, so the endpoint is "
        "cache-dependent even when the record answers")


def test_a_record_served_prefer_read_builds_no_cache_handle(monkeypatch):
    """#10602 review, ISSUE 1 (P2): ``prefer``'s handle is built LAZILY.

    The lenient mode exists to answer from the RECORD, and it does so for most
    reads. An eager construction made every one of them pay a graph-pool slot for
    a cold projection open (connect + version probe + ``_ensure_indexes()``,
    budgeted by ``probe_setup_timeout()``: 20 s, up to 300 s) it never used — and
    on a restored/DR graph that open sat in front of the record consult, so an
    answerable read could cross the 10 s transport bound and come back as the
    504 -32009 "the work may still complete" body this change exists to replace.

    Patching the SDK FACTORY is what makes it observable: a construction here is
    the regression (the same seam `test_record_mode_builds_no_cache_handle_at_all`
    uses for `record`).
    """
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[_row()])))
    body, err, built = _call_endpoint(monkeypatch)
    assert err is None and body["servedFrom"] == "record"
    assert built == [], (
        "a record-served `prefer` read constructed a cache handle — the open "
        "must be lazy, so a read the record answers pays nothing (#10602 "
        "review ISSUE 1)")


def test_a_prefer_fallback_STILL_builds_the_handle(monkeypatch):
    """The lazy arm must not become an arm that never builds.

    A record miss is exactly when the cache is needed; a "fix" that simply
    stopped constructing on the `prefer` path would fail every fallback with a
    programming error instead of answering. This pins the other side.
    """
    rs.reset_fallback_counts()
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[])))
    _body, err, built = _call_endpoint(monkeypatch, cache="empty")
    assert err is not None and err.status_code == 404
    assert built, "the fallback arm never constructed its cache handle"
    assert err.detail["fallbackReason"] == rs.FALLBACK_RECORD_MISS


def test_open_record_closes_the_connection_when_the_bound_fails(monkeypatch):
    """A connection that EXISTS when the read is abandoned must be closed.

    The statement_timeout prologue runs after the connect, and `serve_point` only
    closes a connection the opener RETURNED — so a raise between the two leaked a
    live socket per failed armed request, on the path that is already degraded.
    """
    import tortoise.record_writer as rw

    class _BadCursorConn(_FakeConn):
        def cursor(self):
            raise RuntimeError("statement_timeout rejected")

    conn = _BadCursorConn()
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: conn)
    with pytest.raises(rs.RecordUnavailable):
        rs.open_record("postgresql://u:p@h:5432/db")
    assert conn.closed is True, "the abandoned connection was left open"


def test_a_misconfigured_dsn_is_structural_not_an_outage(monkeypatch):
    """A non-Postgres DSN is a misconfiguration, so it must not read as an outage.

    `record_writer.record_dsn` refuses it with `RecordWriteError`. Left bare it
    would reach `serve_point`'s last arm and be counted as `record-unavailable` —
    pointing an operator at the database instead of at the value they set.
    """
    with pytest.raises(rs.RecordServeError) as caught:
        rs.open_record("mysql://u:p@h:3306/db")
    assert not isinstance(caught.value, rs.RecordUnavailable)


def test_an_unprojectable_record_is_structural_not_a_fallback(monkeypatch):
    """A row the reader cannot project is a DEFECT, never a named fallback.

    `cache_projection.node_from_row` raises `UnprojectableRecord` /
    `UnknownRecordColumn` for a row or column it has not been taught — the
    "the record is newer than the reader" class. Downgrading that to
    `record-unavailable` would hide a stale reader behind a plausible cache
    answer, which is the same downgrade the `AnchorDidNotBind` arm refuses.
    """
    from tortoise.cache_projection import UnprojectableRecord

    def _boom(_conn, **_kw):
        raise UnprojectableRecord("no contract key on this row")

    monkeypatch.setattr(rs, "read_point", _boom)
    cache = _cache({})
    with pytest.raises(UnprojectableRecord):
        rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=cache,
                       connect=_opener(_FakeConn(rows=[_row()])),
                       mode=rs.MODE_PREFER)
    assert cache.calls == [], "a structural refusal fell back to the cache"


def test_node_by_key_parity_is_declared_measured_for_point_only():
    """The served capability's parity bound is DECLARED, and it is real.

    `node-by-key` is served for any record label, but parity was measured for
    `Point` only. The asymmetry is the fold's `ON CREATE` DEFAULT: the cache fold
    WRITES a value for a key a producer omitted, while the record stores the
    ABSENCE — and `cache_projection.FOLD_ON_CREATE_DEFAULTS` is the ONE
    declaration that turns that difference from an UNEXPLAINED projection gap
    into an explained one, for the names the record can DECIDE. `Subject`/`Object`
    are decided (#9634); for `:Event` only `eventKind` is (#9721), because the
    label has other writers that leave five of the remaining six bare (the sixth,
    `classificationLevel`, is decidable and sequenced behind them) — so the rule
    must
    explain the first and still redden on the others, or "served" would be read
    as "parity proven for every label" (#15940).
    """
    reason = rs.ANCHORED_READS[rs.READ_NODE_BY_KEY].reason
    assert "Point" in reason and "9710" in reason, reason
    assert "15940" in reason, (
        "the disclosure must name the `:Event` writer-class gap by issue — a "
        "reader told only #9710 cannot tell why `Event` is still unserved")

    # The DECIDABLE half: `eventKind` is the name every `:Event` writer supplies
    # and only the fold writes as `''`, so a silent row's value is explained.
    decided = rs.parity_difference(
        {"eventId": "e-1", "eventKind": ""}, {"eventId": "e-1"}, label="Event")
    assert decided.clean is True, (
        "a DECLARED fold default still read as a projection gap — #9721's "
        f"declaration is not reaching parity_difference: {decided.as_dict()}")
    assert "eventKind" in decided.explained_missing, decided.as_dict()

    # ⛔ AND THE UNDECIDABLE HALF STILL REDDENS, on the same label: these are
    # `_upsert_event`'s own defaults, but another `:Event` writer leaves them
    # bare, so the table may not declare them and this rule must not forgive
    # them (#15940).
    undecided = rs.parity_difference(
        {"eventId": "e-1", "subject": "", "startedAt": "",
         "participants": []},
        {"eventId": "e-1"}, label="Event")
    assert undecided.clean is False, (
        "parity_difference forgave a name FOLD_ON_CREATE_DEFAULTS does not "
        f"declare — the explanation is too wide to be a signal: "
        f"{undecided.as_dict()}")
    assert {"subject", "startedAt", "participants"} <= set(
        undecided.unexplained_missing), undecided.as_dict()

    # A name NEITHER side declares is a plain control: the rule is not vacuous.
    control = rs.parity_difference(
        {"eventId": "e-1", "eventStatus": "completed"}, {"eventId": "e-1"},
        label="Event")
    assert control.clean is False and "eventStatus" in control.unexplained_missing

    carried = rs.parity_difference(
        {"eventId": "e-1", "eventKind": "AgentSession"},
        {"eventId": "e-1", "eventKind": "AgentSession"}, label="Event")
    assert carried.clean is True and not carried.unexplained_missing, (
        "the record DOES carry eventKind — a disclosure that says otherwise "
        "sends the next consumer away from a capability the record has")


def test_a_misconfigured_tenancy_is_structural_not_a_fallback(monkeypatch):
    """The DSN's ROLE is a value problem, so it must not be counted as an outage.

    `record_projection.scope_connection` refuses a role that BYPASSES RLS (the
    production-shape misconfiguration, since `TEST_RECORD_DB_URI` is a superuser)
    with a `RecordProjectionError` whose message names the fix — *"arm
    TORTOISE_RECORD_DSN with tortoise_record_app"*. It is not a
    `RecordServeError`, so before this arm it fell to the availability branch:
    `prefer` counted it `record-unavailable` (an ops reason for a value problem)
    and `record` mode dropped the instruction, keeping only the class name.
    """
    from tortoise.record_projection import RecordProjectionError

    def _boom(_conn, **_kw):
        raise RecordProjectionError(
            "the connecting role BYPASSES RLS — arm TORTOISE_RECORD_DSN with "
            "tortoise_record_app")

    monkeypatch.setattr(rs, "read_point", _boom)
    cache = _cache({})
    with pytest.raises(RecordProjectionError):
        rs.serve_point(tenant=TENANT, point_id="p-1", cache_answer=cache,
                       connect=_opener(_FakeConn(rows=[_row()])),
                       mode=rs.MODE_PREFER)
    assert cache.calls == [], "a tenancy misconfiguration fell back to the cache"


def test_a_credential_without_a_record_tenant_is_a_fault_not_an_outage(monkeypatch):
    """No resolvable tenant is PERMANENT, so it is 500 — never 503 and never 404.

    503 is reserved for 'the record could not be asked' (retryable); a credential
    that resolves no record tenant never becomes resolvable by retrying, so
    answering 503 invites a retry loop that cannot succeed — and 404 would report
    absence, the defect the whole unit forbids.
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as api

    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: None)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)

    async def _no_cache(_org, **_kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("the cache was consulted without a record tenant")

    monkeypatch.setattr(api, "_data_sdk_offloaded", _no_cache)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api.get_point("p-1", org={"id": "org_t",
                                              "org_id": "org_t"}))
    assert caught.value.status_code == 500
    assert "tenant" in str(caught.value.detail)


def test_off_mode_leaks_no_attribution_and_keeps_a_stored_name(monkeypatch):
    """OFF emits NO attribution, so a point's own `servedFrom` passes through.

    The reserved-name rule is one-way: an ARMED read lets the attribution win (a
    caller must be able to tell a real fallback from a stored field), while OFF
    must stay byte-identical to the pre-#7970 response — no wrapper, no keys, and
    the point's own property untouched.
    """
    monkeypatch.delenv(rs.RECORD_SERVE_ENV, raising=False)
    body, err, built = _call_endpoint(monkeypatch, cache="props")
    assert err is None
    assert body["servedFrom"] == "user-owned", (
        "off mode overwrote a stored property with an attribution field")
    assert "fallbackReason" not in body
    assert built != [], "off mode did not consult the cache"


def test_prefer_answers_from_the_record_when_the_cache_cannot_be_opened(monkeypatch):
    """`prefer` must be ABLE to answer when the cache is unavailable.

    Measured defect this pins: the handle was constructed eagerly for `prefer`, so
    `_data_sdk_offloaded` raised **403 GRAPH_NOT_FOUND** before the record was ever
    asked — making the lenient mode strictly LESS able to answer than `record`,
    which is the opposite of its purpose. Since #10602 review ISSUE 1 the handle is
    not constructed until the CACHE is needed at all, so a record-served `prefer`
    read never even reaches this seam (pinned by
    `test_a_record_served_prefer_read_builds_no_cache_handle`).
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as api

    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[_row()])))
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: TENANT)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)

    async def _graph_down(_org, **_kwargs):  # #10602: the seam grew
        raise HTTPException(status_code=403,
                            detail={"error_code": "GRAPH_NOT_FOUND"})

    monkeypatch.setattr(api, "_data_sdk_offloaded", _graph_down)
    body = asyncio.run(api.get_point("p-1", org={"id": "org_t",
                                                 "org_id": "org_t"}))
    assert body["servedFrom"] == "record"
    assert body["content"] == "c"


def test_prefer_counts_an_unresolved_tenant_under_its_own_reason(monkeypatch):
    """A permanent condition gets its own fallback reason, not the outage one.

    `record_tenant_for` returns `None` for every session/JWT read and every
    non-Supabase deployment, so counting it `record-unavailable` would fire the
    OUTAGE counter permanently on a condition the record never caused.
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as api

    rs.reset_fallback_counts()
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: None)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)

    class _EmptySDK:
        def _get_proj(self):
            class _G:
                def query(self, *_a, **_k):
                    class _R:
                        result_set: ClassVar[list] = []
                    return _R()
            return type("P", (), {"g": _G()})()

    async def _sdk(_org, **_kwargs):  # #10602: the seam grew
        return _EmptySDK()

    monkeypatch.setattr(api, "_data_sdk_offloaded", _sdk)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api.get_point("p-1", org={"id": "org_t",
                                              "org_id": "org_t"}))
    assert caught.value.status_code == 404
    assert (caught.value.detail["fallbackReason"]
            == rs.FALLBACK_RECORD_TENANT_UNRESOLVED)
    assert caught.value.detail["message"] == "Point not found"
    assert rs.fallback_counts() == {rs.FALLBACK_RECORD_TENANT_UNRESOLVED: 1}


def test_the_unresolved_tenant_arm_counts_only_when_the_cache_answers(monkeypatch):
    """The count lands with the ANSWER, not with the intent — this arm too.

    `prefer` with an unresolvable tenant takes the fallback branch, and
    `record_tenant_for` returns `None` for EVERY session/JWT read, so this is the
    most-travelled counting path in `prefer` mode. If the cache read itself
    raises — the ordinary case on a self-host deployment whose graph is down —
    the client gets that error and NO fallback may be counted: the metric means
    "answered by the cache". The sibling test on this arm supplies a cache that
    ANSWERS, so it cannot observe the read/count order; this one does.
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as api

    rs.reset_fallback_counts()
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: None)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)

    async def _graph_down(_org, **_kwargs):  # #10602: the seam grew
        raise HTTPException(status_code=403,
                            detail={"error_code": "GRAPH_NOT_FOUND"})

    monkeypatch.setattr(api, "_data_sdk_offloaded", _graph_down)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api.get_point("p-1", org={"id": "org_t",
                                              "org_id": "org_t"}))
    assert caught.value.status_code == 403, (
        "the client gets the cache's own error, never an invented absence")
    assert rs.fallback_counts() == {}, (
        "a fallback the cache never answered was counted")


def test_the_endpoint_answers_500_for_a_tenancy_misconfiguration(monkeypatch):
    """The refusal's INSTRUCTION must reach the client, as a fault (500).

    `RecordProjectionError` is not a `RecordServeError`, so before this arm it
    escaped `get_point` as a raw traceback and the operator instruction ("arm
    TORTOISE_RECORD_DSN with tortoise_record_app") never arrived. 500 — never
    503 (unreadable) and never 404 (absence).
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as api
    from tortoise.record_projection import RecordProjectionError

    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: TENANT)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)

    def _boom(**_kw):
        raise RecordProjectionError(
            "the connecting role BYPASSES RLS — arm TORTOISE_RECORD_DSN with "
            "tortoise_record_app")

    monkeypatch.setattr(rs, "serve_point", _boom)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api.get_point("p-1", org={"id": "org_t",
                                              "org_id": "org_t"}))
    assert caught.value.status_code == 500
    assert "tortoise_record_app" in str(caught.value.detail)


def test_prefer_surfaces_the_cache_failure_when_the_record_also_misses(monkeypatch):
    """A double failure must NOT become an absence, and must not be counted.

    With the cache unopenable AND the record holding no row, the client gets the
    cache's own 403/503 — never a 404 (which would report absence, the §17.2
    defect this unit forbids) and never a rewritten 500. No fallback is counted:
    the metric means "answered by the cache", and this request was not.
    """
    from fastapi import HTTPException

    import tortoise.hosted_api as api

    rs.reset_fallback_counts()
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_PREFER)
    monkeypatch.setattr(rs, "open_record", _opener(_FakeConn(rows=[])))
    monkeypatch.setattr(api, "_resolve_record_tenant", lambda _org: TENANT)
    monkeypatch.setattr(api, "_require_scope", lambda *_a, **_k: None)

    async def _graph_down(_org, **_kwargs):  # #10602: the seam grew
        raise HTTPException(status_code=403,
                            detail={"error_code": "GRAPH_NOT_FOUND"})

    monkeypatch.setattr(api, "_data_sdk_offloaded", _graph_down)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api.get_point("p-1", org={"id": "org_t",
                                              "org_id": "org_t"}))
    assert caught.value.status_code == 403, (
        "a double failure was rewritten — an impaired read became a different "
        "kind of answer")
    assert rs.fallback_counts() == {}, (
        "a fallback that never landed was counted")


def test_an_armed_read_cannot_be_given_a_fake_fallback_by_stored_props():
    """The reserved pair is TOTAL: a stored `fallbackReason` cannot masquerade.

    `as_wire` used to omit the key when there was no fallback, so a record-served
    point whose own props carried `fallbackReason` shipped a response claiming a
    counted fallback that never happened — an ops/backfill signal manufactured
    from customer data.
    """
    answer = rs.ServedAnswer(read=rs.READ_POINT_BY_ID, coordinate="Point:p-1",
                             served_from="record", props={"id": "p-1"})
    wire = answer.as_wire()
    assert set(wire) == {"servedFrom", "fallbackReason"}
    assert wire["fallbackReason"] is None

    props = {"id": "p-1", "servedFrom": "cache", "fallbackReason": "record-miss"}
    props.update(wire)
    assert props["servedFrom"] == "record"
    assert props["fallbackReason"] is None, (
        "a stored property supplied a fallback attribution")


def test_an_armed_record_served_read_cannot_take_a_stored_fallback_reason(monkeypatch):
    """The RESERVED pair holds at the WIRE, not only inside `as_wire`.

    Driving `get_point` matters: the endpoint merges the attribution with
    `props.update(served.as_wire())`, so a "don't emit nulls" tidy there — or a
    `setdefault` — would let a record row whose own `props` carry
    `fallbackReason` ship a fallback attribution that never happened, with the
    isolation test above still green.
    """
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, rs.MODE_RECORD)
    monkeypatch.setattr(
        rs, "open_record",
        _opener(_FakeConn(rows=[_row(props={"fallbackReason": "record-miss",
                                            "servedFrom": "cache"})])))
    body, err, _built = _call_endpoint(monkeypatch)
    assert err is None
    assert body["servedFrom"] == "record"
    assert body["fallbackReason"] is None, (
        "a stored property manufactured a fallback attribution")


def test_an_armed_mode_with_no_dsn_is_structural_not_an_outage(monkeypatch):
    """`RecordUnavailable` here would answer 503 and COUNT a permanent outage.

    This was `RecordUnavailable` until review round 5. Nothing pinned it: every
    other `open_record` test either passes a DSN or fails earlier at the scheme
    check, so reverting the classification left the suite green while `record`
    mode answered "retry" to a deployment that never becomes armed — and every
    `prefer` read incremented `record-unavailable` forever.
    """
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    # The counts are process-global, so this test must own its baseline: without
    # it the assertion at the end reddens for any selection/order where a
    # counting test ran first (measured: `-k` selecting a counting test + this
    # one → `{'record-tenant-unresolved': 1}`).
    rs.reset_fallback_counts()
    with pytest.raises(rs.RecordServeError) as caught:
        rs.open_record(None)
    assert not isinstance(caught.value, rs.RecordUnavailable), (
        "an unarmed record is a misconfiguration, not an impairment")
    assert "TORTOISE_RECORD_DSN" in str(caught.value), (
        "the refusal must name the fix")

    # And the mode that must NOT fall back on it.
    with pytest.raises(rs.RecordServeError):
        rs.serve_point(tenant=TENANT, point_id="p-1",
                       cache_answer=_cache({"id": "p-1"}),
                       mode=rs.MODE_PREFER)
    assert rs.fallback_counts() == {}, (
        "a misconfiguration was counted as a record outage")


def test_a_missing_driver_is_structural_not_an_outage(monkeypatch):
    """No `psycopg2` is a deployment defect, and its message names the extra.

    `_default_connect` raises `RecordWriteError` only for the missing import; the
    wide availability arm used to convert it into `RecordUnavailable`, so an
    armed deployment without the extra answered 503 ("retry"), counted
    `record-unavailable` on every `prefer` read, and DROPPED the "install the
    'postgres' extra" instruction.
    """
    from tortoise.record_writer import RecordWriteError

    rs.reset_fallback_counts()

    def _no_driver(dsn):
        raise RecordWriteError(
            "the record is armed but no Postgres driver is installed — install "
            "the 'postgres' extra")

    # `open_record` imports it from `record_writer` INSIDE the function, so the
    # patch belongs on the module it comes from.
    import tortoise.record_writer as rw
    monkeypatch.setattr(rw, "_default_connect", _no_driver)
    with pytest.raises(rs.RecordServeError) as caught:
        rs.open_record("postgresql://app@127.0.0.1:5432/record")
    assert not isinstance(caught.value, rs.RecordUnavailable)
    assert "postgres" in str(caught.value) and "extra" in str(caught.value), (
        "the instruction to install the extra was dropped")

    with pytest.raises(rs.RecordServeError):
        rs.serve_point(tenant=TENANT, point_id="p-1",
                       cache_answer=_cache({"id": "p-1"}),
                       record_dsn="postgresql://app@127.0.0.1:5432/record",
                       mode=rs.MODE_PREFER)
    assert rs.fallback_counts() == {}, "a missing driver was counted as an outage"


def test_the_documented_coordinates_match_the_schema_reader():
    """#9881 moved `Subject`/`Object` from `name` to `id`; the docs did not follow.

    `node-by-key` is a SERVED read whose correctness IS this coordinate: the
    predicate binds `node_key`, and a wrong key matches no row, which this module
    defines as an ABSENCE. So the documented list is compared against
    `record_projection.key_properties()` — the reader the module itself names as
    the authority — for every label the docs mention.
    """
    import pathlib
    import re

    from tortoise.record_projection import key_properties

    kp = key_properties() if callable(key_properties) else key_properties
    doc = rs.__doc__ or ""
    epic = pathlib.Path(
        "docs/epics/2026-10-10-7879-postgres-record/"
        "10-read-path-anchored-surface.md").read_text()

    # Both house styles occur — `` `Point → id` `` and `` `Point` → `id` `` — so
    # the pairs are scraped, not matched per label.
    # The FUNCTION docstring too: the query-issuing read's is where the CHECK's
    # token list lived, and a module-level-only scrape cannot see it.
    # `require`: only the two artifacts that STATE the coordinate list must name
    # every label. The query docstring names none by design — it is checked for
    # whatever it does name (the `node_key = …` arm below), not for coverage.
    sources = ((doc, "module docstring", True),
               (rs._read_row.__doc__ or "", "_read_row docstring", False),
               (epic, "epic doc", True))
    for text, where, require in sources:
        # The pair is written as ONE clause (`Subject`/`Object` → …) — the shape
        # a stale key survives in, because neither label appears alone.
        # Only for the artifacts that MAKE the claim (the query docstring names
        # no coordinates at all, so there is nothing there to keep in step).
        if re.search(r"`Subject`\s*/\s*`?Object`?\s*→", text):
            shared = set(re.findall(
                r"`Subject`\s*/\s*`?Object`?\s*→\s*`?(\w+)`?", text))
            assert shared == {kp["Subject"], kp["Object"]}, (
                f"{where} says Subject/Object → {sorted(shared)}")

        # The OTHER phrasing a stale key hides in: `node_key = <token>`. Every
        # token an artifact names must be a key the schema reader recognises —
        # #9881's `name` pins survived in exactly this form, invisible to the
        # arrow scrape above.
        for token in re.findall(r"node_key`?\s*=\s*`?(\w+)", text):
            assert token in set(kp.values()), (
                f"{where} pins node_key = {token}, which no label keys on "
                f"(the reader's keys are {sorted(set(kp.values()))})")

        pairs = dict(re.findall(r"`?(\w+)`?\s*→\s*`?(\w+)`?", text))
        for label, key in kp.items():
            if label in ("Subject", "Object"):
                continue  # covered by the shared clause above
            if not require and label not in text:
                continue
            assert label in pairs, f"{where} does not state the coordinate for {label}"
            assert pairs[label] == key, (
                f"{where} says {label} → {pairs[label]}, the schema reader "
                f"says {key}")
