"""#9157 — the eager-init CREATE is DECLARED, at the handle, on every lane.

The defect this file pins: `onboarding.state.eager_init_query()` only BUILDS a
statement, and every one of its five call sites issued that statement on
`proj.db.select_graph(<graph>)` — §17.1's escape (3), one hop below the guarded
handle. So the `:OnboardingState` CREATION writes were unjournalled **and**
undeclared, and the `onboarding.metadata` lane (#9121) did not cover its own
class: a door inventory done against that lane read the class as complete when
it was not.

What "declared" means here, stated so the tests cannot certify something
narrower: the statement is issued on the projection's §17.1 write handle
(`_GuardedGraph`) — the door that consults the classifier — WHILE the
`onboarding.metadata` declaration is in flight. Either half alone is not the
fix: the guarded handle without the declaration is the violation the guard
exists to catch, and the declaration without the guarded handle is a ContextVar
nothing reads (the escape is below the door that reads it).

⛔ WHY THE RUNTIME TEST DRIVES `sdk.org_create` AND NOT A SYNTHETIC HANDLE. The
earlier draft of the #9121 residual pins asserted with a probe that built its
own handle, opened its own scope and issued the statement itself — a tautology
that passes on the pre-fix tree. This one calls the PRODUCT entry point and
observes which door the statement actually took, so it fails on the pre-fix tree
for the right reason (the statement never reaches the handle) rather than
because a test forgot to declare itself.
"""
from __future__ import annotations

import pytest

import tortoise.projection as projection
from tortoise.onboarding import state as _os
from tortoise.projection import (
    DirectCacheWriteRefused,
    FalkorProjection,
    _GuardedGraph,
)
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(tmp_path):
    """A plain embedded SDK — no journal, so nothing here depends on the guard's
    armed state unless a test arms it deliberately."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "eager-init.db"))
    try:
        yield sdk
    finally:
        sdk.close()


@pytest.fixture
def armed_sdk(tmp_path):
    """A JOURNAL-BACKED SDK: `event_log_path` is what arms §17.1 at the handle."""
    journal = tmp_path / "journal.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "eager-init-armed.db"),
                      event_log_path=str(journal))
    try:
        yield sdk
    finally:
        sdk.close()


def _spy_on_handle_writes(monkeypatch):
    """Record `(statement, lane, projection)` for every guarded-handle write."""
    seen: list[tuple[str, str | None, object]] = []
    real = _GuardedGraph.query

    def query(self, cypher, params=None, timeout=None, **kwargs):
        seen.append((cypher, projection._CACHE_WRITE_AUTHORIZED.get(), self._proj))
        return real(self, cypher, params, timeout, **kwargs)

    monkeypatch.setattr(_GuardedGraph, "query", query)
    return seen


def _is_eager_init(cypher: str) -> bool:
    return "MERGE (n:OnboardingState" in cypher


# ── the defect: the statement never reaches the door that can see it ──────

def test_the_eager_init_create_reaches_the_projection_write_handle(sdk, monkeypatch):
    """RED on the pre-fix tree: issued on `proj.db.select_graph(...)`, escape (3).

    MUTATION: revert `sdk.org_create` to
    `proj.db.select_graph(graph_name).query(_init_q, params=_init_p)` and this
    fails with "never reached the handle" — which is exactly the pre-fix defect,
    not a style preference: a write the door cannot see is a write §17.1 cannot
    authorize, refuse, or count.
    """
    seen = _spy_on_handle_writes(monkeypatch)

    sdk._org_create("declared-lane")

    init = [(cypher, lane) for cypher, lane, _proj in seen if _is_eager_init(cypher)]
    assert init, (
        "the :OnboardingState creation never reached the projection's write "
        "handle — it is issued on `proj.db.select_graph(...)` (§17.1 escape 3), "
        "so the §17.1 door never sees it and the class is unjournalled AND "
        "undeclared (#9157)"
    )
    lanes = {lane for _cypher, lane in init}
    assert lanes == {_os.ONBOARDING_WRITE_LANE}, (
        "the eager-init write reached the handle WITHOUT its declaration in "
        f"flight (lanes seen: {lanes}) — 'declared' means the scope is open AT "
        f"the write, i.e. {_os.ONBOARDING_WRITE_LANE!r}, not that a scope "
        "exists somewhere in the call tree (#9157)"
    )


def test_the_declared_write_lands_on_the_org_graph_it_names(sdk, monkeypatch):
    """The handle is the ONLY change: same statement, same target graph.

    A fix that reaches the guarded handle by writing to the SDK's own graph
    instead of `org_<id>` would satisfy the test above and mint the onboarding
    node in the wrong place — so the target is asserted, not assumed.
    """
    seen = _spy_on_handle_writes(monkeypatch)

    result = sdk._org_create("right-graph")
    graph_name = sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) RETURN t.graph_name", params={"id": result["id"]}
    ).result_set[0][0]

    init = [(cypher, proj) for cypher, lane, proj in seen if _is_eager_init(cypher)]
    assert init, "precondition: the declared route is in use (see the test above)"
    for cypher, proj in init:
        assert "org_id: $org_id" in cypher, (
            "the declared statement is not the eager-init shape this lane "
            f"authorizes:\n{cypher}"
        )
        assert getattr(proj, "_graph_name", None) != graph_name, (
            "the write went to the SDK's own projection graph — the eager-init "
            f"CREATE must land on {graph_name!r}, the graph it names (#9157)"
        )
    assert sdk._get_proj().db.select_graph(graph_name).query(
        "MATCH (n:OnboardingState {org_id:$o}) RETURN count(n)",
        params={"o": result["id"]},
    ).result_set[0][0] == 1, "the onboarding node is not in the org graph it names"


# ── the other half: declared, not bypassed ────────────────────────────────

def test_org_create_still_mints_with_the_write_handle_guard_ARMED(armed_sdk,
                                                                  monkeypatch):
    """`_HANDLE_GUARD_ENFORCES = True` must not break the org mint.

    This is the half a "route it through `proj.g` and hope" fix fails: with the
    guard armed, an UNDECLARED statement at the handle raises
    `DirectCacheWriteRefused`. The declaration is what makes the routed write
    legal, so this test fails both when the route is undeclared AND when the
    route is quietly abandoned.
    """
    monkeypatch.setattr(projection, "_HANDLE_GUARD_ENFORCES", True)
    assert armed_sdk._get_proj()._journal_backed, (
        "the fixture must ARM §17.1 (`event_log_path` configured), or this test "
        "cannot tell a declaration from an unguarded write"
    )

    result = armed_sdk._org_create("armed-lane")

    assert result["id"], result
    graph_name = armed_sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) RETURN t.graph_name", params={"id": result["id"]}
    ).result_set[0][0]
    assert armed_sdk._get_proj().db.select_graph(graph_name).query(
        "MATCH (n:OnboardingState {org_id:$o}) RETURN count(n)",
        params={"o": result["id"]},
    ).result_set[0][0] == 1, (
        "the org minted without its onboarding state — a declared write must "
        "still WRITE (#9157: the lane keeps the product working)"
    )


def test_an_undeclared_write_at_the_same_handle_is_still_refused(armed_sdk,
                                                                 monkeypatch):
    """The control for the test above: the guard is armed, and it still refuses.

    Without this, a fixture that silently failed to arm would make the previous
    test vacuous — the classic "green because nothing was measured".
    """
    monkeypatch.setattr(projection, "_HANDLE_GUARD_ENFORCES", True)
    proj = armed_sdk._get_proj()
    with pytest.raises(DirectCacheWriteRefused):
        proj.g.query("CREATE (n:OnboardingState {org_id:'undeclared-9157'})")


# ── the lane's width: it authorizes THIS class, and says so ───────────────

def test_the_declared_runner_refuses_a_statement_outside_the_onboarding_class():
    """`run_eager_init` is a lane, not a general write door.

    The lane's declaration is class-scoped (its reasons are about onboarding
    FLOW metadata). If the helper would run any statement, the next writer that
    wants an undeclared write has a one-call way to get it — so the class check
    is part of the fix, not decoration.
    """
    class _Handle:
        def __init__(self):
            self.ran: list[str] = []

        def query(self, cypher, params=None, **kwargs):
            self.ran.append(cypher)
            return None

    handle = _Handle()
    with pytest.raises(ValueError) as exc:
        _os.run_eager_init(handle, "CREATE (:Point {id:'not-onboarding'})", {"id": "x"})
    assert "OnboardingState" in str(exc.value), (
        "the refusal does not name the class the lane authorizes, so a caller "
        "cannot tell what it violated"
    )
    assert handle.ran == [], "the refused statement reached the graph anyway"

    cypher, params = _os.eager_init_query(
        "CREATE (:TeamMeta {name:$name})", {"name": "lane"}, org_id="org-9157")
    _os.run_eager_init(handle, cypher, params)
    assert handle.ran == [cypher], "the eager-init statement did not reach the handle"


# ── the prose cannot go stale behind the code ─────────────────────────────

def test_the_module_docstring_names_the_route_and_not_the_old_escape():
    """The MODULE docstring is what a reader meets first — pin it too.

    Measured on the first draft of this fix: the declaration block was
    corrected while the module docstring kept saying the eager-init statement
    "is issued by its CALLERS on `proj.db.select_graph(<g>)`", i.e. it described
    the pre-fix defect as current fact. No test read it, so the suite stayed
    green over a docstring that contradicted the code 500 lines below it.
    """
    import pathlib

    source = pathlib.Path(_os.__file__).read_text(encoding="utf-8")
    docstring = source.split('"""', 2)[1]
    flat = " ".join(docstring.split())

    assert "run_eager_init" in flat and "#9157" in flat, (
        "the module docstring no longer states that the eager-init statement "
        "rides the declared lane (#9157) — a reader would re-derive the old "
        f"residual. Docstring:\n{docstring[:600]}"
    )
    assert "issued by its CALLERS on" not in flat, (
        "the module docstring still says the eager-init statement is issued by "
        "its callers on `proj.db.select_graph(...)` — that is the #9157 defect "
        "described as current fact, and it contradicts the declaration block"
    )
    assert "not closed" in flat, (
        "the module docstring must keep saying escape (3) itself is NOT closed: "
        "this fix removes one class from that hole, it does not close it"
    )


def test_the_class_check_cannot_be_laundered_by_a_comment_or_a_literal():
    """The lane's width must not be a substring away from authorizing anything.

    The first version of this fix tested `"MERGE (n:OnboardingState" in cypher`,
    which a comment satisfied. Both laundering shapes are refused here, and a
    legal variant (no `team-named` edge, a fork, compact) is accepted — the
    fragment is read from its BUILDER, so a reformat there cannot turn every org
    mint into a ValueError either.
    """
    class _Handle:
        def __init__(self):
            self.ran: list[str] = []

        def query(self, cypher, params=None, **kwargs):
            self.ran.append(cypher)
            return None

    fragment = _os.onboarding_node_init_fragment()
    for laundered in (
        f"CREATE (p:Point {{id:'smuggled'}}) // {fragment.splitlines()[0]}",
        f"CREATE (p:Point {{note: '{fragment.splitlines()[0]}'}})",
    ):
        handle = _Handle()
        with pytest.raises(ValueError):
            _os.run_eager_init(handle, laundered, {"id": "x"})
        assert handle.ran == [], f"laundered statement reached the graph: {laundered[:80]}"

    accept = _os.eager_init_query(
        "CREATE (:TeamMeta {name:$name})", {"name": "variants"},
        org_id="org-9157", fork=_os.FORK_SELF, compact=True)
    handle = _Handle()
    _os.run_eager_init(handle, *accept)
    assert handle.ran == [accept[0]], (
        "a legal eager-init variant (fork + compact) was refused — the class "
        "check must follow onboarding_node_init_fragment(), not one spelling of it"
    )


def test_the_class_check_refuses_a_write_that_RIDES_ALONG_with_the_fragment():
    """The lane authorizes `:TeamMeta` + the fragment, not "anything containing it".

    ⛔ RED on the FIRST version of this fix, which tested
    `"MERGE (n:OnboardingState" in cypher`. `eager_init_query()` PREPENDS its
    caller's statement, so `eager_init_query("CREATE (:Point {id:$id})", …)`
    carried the fragment and was ACCEPTED — the onboarding lane's authorization
    spent on a write outside the class, which is exactly the "one-call way to
    obtain a lane" the check exists to deny. A write appended AFTER the fragment
    is the mirror shape and is refused for the same reason (the fragment must be
    the statement's SUFFIX).
    """
    class _Handle:
        def __init__(self):
            self.ran: list[str] = []

        def query(self, cypher, params=None, **kwargs):
            self.ran.append(cypher)
            return None

    smuggled_prefix = _os.eager_init_query(
        "CREATE (:Point {id:$id})", {"id": "x"}, org_id="org-9157")
    legal_prefix = _os.eager_init_query(
        "CREATE (:TeamMeta {name:$name, created:$now})",
        {"name": "n", "now": "t"}, org_id="org-9157")

    for why, statement in (
        ("a non-`:TeamMeta` prefix", smuggled_prefix[0]),
        ("a write appended after the fragment",
         legal_prefix[0] + " CREATE (:Point {id:$id})"),
        ("a write laundered through SET on the same MATCH",
         "MATCH (n:TeamMeta) SET n.evil = true\n"
         + _os.onboarding_node_init_fragment()),
    ):
        handle = _Handle()
        with pytest.raises(ValueError):
            _os.run_eager_init(handle, statement, {"id": "x"})
        assert handle.ran == [], (
            f"{why} reached the graph under this lane's authorization: "
            f"{statement[:120]!r}"
        )

    handle = _Handle()
    _os.run_eager_init(handle, *legal_prefix)
    assert handle.ran == [legal_prefix[0]], (
        "the production prefix (`CREATE (:TeamMeta …)` + fragment) was refused — "
        "the lane's width must cover every call site it exists for"
    )


def test_the_door_inventory_does_not_call_teammeta_an_escaped_sibling():
    """`projection/__init__.py` contradicted itself 15 lines apart (#9157 P3).

    The `onboarding.metadata` bullet in the opener inventory — the block that
    ENFORCES §17.1 and the one a door inventory reads — used to say
    `:TeamMeta` "holds no declaration of its own — its writers escape at (3)",
    directly above the paragraph this fix rewrote to say the class is declared.
    After #9157 every `:TeamMeta` CREATE in the tree is one of the five
    eager-init sites, so that sentence stated the opposite of both the code and
    its own neighbour.
    """
    import pathlib

    import tortoise.projection as projection_module

    source = pathlib.Path(projection_module.__file__).read_text(encoding="utf-8")
    anchor = "`onboarding.metadata` (`tortoise/onboarding/state.py`, #9121)"
    start = source.index(anchor)
    flat = " ".join(source[start:start + 4000].split())

    assert "its writers escape at (3)" not in flat, (
        "the door inventory still says `:TeamMeta`'s writers escape at (3) — "
        "after #9157 those writers ARE this lane's eager-init sites, so the "
        "bullet contradicts the paragraph below it and the code"
    )
    for phrase in (":TeamMeta", "run_eager_init", "#9157"):
        assert phrase in flat, (
            f"the `:TeamMeta` sibling argument no longer names {phrase!r} — a "
            "door inventory must be able to check the claim, not trust it"
        )


# ── the factory's own rule: L2 names the graph the HANDLE writes ──────────

class _NamedHandle:
    """A vendor-shaped handle that carries `name` and records its statements."""

    def __init__(self, name: str):
        self.name = name
        self.queries: list[str] = []

    def query(self, cypher, params=None, timeout=None, **kwargs):
        self.queries.append(cypher)
        return "OK"


class _HandleDB:
    """Only what `guarded_write_handle` uses: `select_graph(name)`."""

    def __init__(self):
        self.handles: dict[str, _NamedHandle] = {}

    def select_graph(self, name: str) -> _NamedHandle:
        return self.handles.setdefault(name, _NamedHandle(name))


def _server_projection(graph_name: str) -> FalkorProjection:
    """A SERVER-lane projection with no I/O (L2's name rule only runs there)."""
    proj = object.__new__(FalkorProjection)
    proj._journal_backed = True
    proj._is_embedded = False
    proj._graph_name = graph_name
    proj._path = None
    proj._replay_mint_seq = None
    proj.db = _HandleDB()
    return proj


def test_guarded_write_handle_judges_the_graph_IT_writes_on_a_bulk_wipe():
    """#9409 review: the factory is not a way to launder a foreign-graph wipe.

    `guarded_write_handle(proj, name)` exists to bind a graph that is NOT the
    projection's own, which is exactly why L2 must judge the HANDLE's name: a
    statement door reading `proj._graph_name` approves a graph it never touches.
    Measured on the head before this pin:

        guarded_write_handle(proj_on_test_x, "prod_tenant").query(
            "MATCH (n) DETACH DELETE n")          # dispatched — prod_tenant wiped

    MUTATION: drop `graph_name=self._statement_graph_name()` from
    `_GuardedGraph.query` and the foreign half fails; the own-graph half keeps
    this from being satisfied by refusing the factory outright.
    """
    proj = _server_projection("test_9157")

    foreign = projection.guarded_write_handle(proj, "prod_tenant")
    with pytest.raises(RuntimeError, match="non-test graph"):
        foreign.query("MATCH (n) DETACH DELETE n")
    assert proj.db.handles["prod_tenant"].queries == [], (
        "a foreign-graph wipe was dispatched on the strength of the projection's "
        "`test_`-named graph — the #9209 defect one verb over (#9409 review)"
    )

    own = projection.guarded_write_handle(proj, "test_9157")
    own.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    assert proj.db.handles["test_9157"].queries == ["MATCH (n) DETACH DELETE n"], (
        "the rule must not become a wall: a disposable graph named like the "
        "projection's still wipes"
    )


def test_the_factory_does_not_refuse_the_eager_init_lane_it_was_built_for():
    """The no-over-refusal half: the org mint is not a bulk wipe.

    Judging the handle's own name (`org_<id>`, never `test_*`) must not turn the
    five production sites into refusals — the statement they issue is a CREATE,
    so L2's classifier does not fire on it. This drives the factory end to end,
    on a foreign graph, through the declared runner.
    """
    proj = _server_projection("test_9157")
    graph_name = "org_9157_factory"
    _init_q, _init_p = _os.eager_init_query(
        "CREATE (:TeamMeta {name:$name, created:$now})",
        {"name": "team-9157", "now": "2026-10-21T00:00:00Z"},
        org_id="org-9157",
    )
    _os.run_eager_init(
        projection.guarded_write_handle(proj, graph_name), _init_q, _init_p
    )
    assert proj.db.handles[graph_name].queries == [_init_q], (
        "the eager-init CREATE must reach the factory's handle on the org graph"
    )
