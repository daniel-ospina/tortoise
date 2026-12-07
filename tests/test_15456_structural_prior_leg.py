"""#15456 — the S3 contradiction check must find a prior by TRAVERSAL, not by
full-text searching the new sentence into a fixed-size window.

THE DEFECT THIS PINS
--------------------
`search_graph` builds its prior set from `_derive_queries`, which turns the
EXTRACTION'S OWN OUTPUT into text queries, and the point leg answers them with
`_fts_rows` — a full-text search with a 40-row window (`_POINT_PRIOR_WINDOW`).
Nothing asked *"which claims are attached to this entity?"*, although the edges
that answer it exist and are written by the capture path itself:
``(Point)-[:aboutObject]->(Object)`` (``docs/ONTOLOGY.md`` §3.2) and
``(Point)-[:aboutSubject]->(Subject)`` for a declared §5 Subject kind.

So the same contradiction pair captured five times wired 1/5 (#15428): a prior
whose wording does not RANK inside the window was simply not in the set
`classify_consolidation` adjudicates against — and recall then degrades as the
corpus grows with no code changing.

WHAT THIS SUITE ASSERTS, at the grain of the product behaviour
--------------------------------------------------------------
1. **A live claim attached to the entity the capture resolved is in the prior
   set even when NO full-text query could have returned it** — and the
   classifier then reaches the contradiction through it (`UPDATE`, superseding
   that prior's id). This is the indicator, asserted end to end rather than as
   "a helper was called".
2. **Both attachment spellings are traversed.** ``aboutObject`` is what capture
   writes; ``aboutSubject`` is what the §5 subject binder writes. A leg reading
   one label silently misses the other half, and which half is decided by the
   entity's KIND — i.e. the omission would look like "nothing was ever attached".
3. **A terminal claim is not a contradiction target.** The leg reads the ONE
   terminal predicate (`live._terminal_excluded`), so a superseded/retracted
   claim cannot enter the prior set — otherwise every retracted statement is a
   candidate the new claim must "correct".
4. **The leg fails OPEN and says so.** A read that raises returns the priors the
   other legs found and reports the failure on `structural_prior`; a capture is
   never blocked, and the absence of rows is not passed off as "nothing is
   attached".
5. **It decides nothing.** It only widens the candidate set — the value-difference
   test in `classify_consolidation` still decides — so it cannot manufacture a
   contradiction.

The graph is REAL (the session's `shared_proj`, which is the sanctioned
URI-aware construction: embedded by default, the lane's server when
`TORTOISE_DB_URI` is set — no raw `FalkorProjection` call, so no
`RAW_EMBEDDED_ALLOWLIST`/`TEST_NO_REDIRECT_STEMS` registration is owed). Only
the FTS legs are stubbed: their job is to be BLIND here, which is the condition
under test.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import ClassVar

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2  # noqa: E402, RUF100

# ── harness ────────────────────────────────────────────────────────────────


class _SDK:
    """A graph client with a projection — the ONLY thing the leg reads."""

    def __init__(self, proj):
        self._proj = proj

    def _get_proj(self):
        return self._proj


class _NoProjectionSDK:
    """The shape most of this suite's other callers use: a lightweight double."""


class _MintResult:
    """What the WRITE verb hands back here: no rows, and no error either."""

    result_set: ClassVar[list] = []


class _BrokenGraph:
    """A graph handle whose READS raise, and whose MINTING verb quietly answers.

    `ro_query` is the leg's verb (`query` is GRAPH.QUERY — the verb that CREATES
    the named graph). A double that only knew `ro_query` would green this arm even
    if the leg regressed to `query`: the leg's own `except Exception` turns the
    resulting `AttributeError` into the very `error` this arm asserts, so the arm
    would pass for the wrong reason. The minting verb is therefore PRESENT and
    returns no rows, so a regressed leg reports `rows: 0, error: None` and the
    assertions below red — the arm pins the read verb, not just "something
    failed".
    """

    def ro_query(self, *_a, **_kw):
        raise RuntimeError("graph blip")

    def query(self, *_a, **_kw):
        return _MintResult()


class _BrokenProjection:
    g = _BrokenGraph()


class _EnrichBrokenGraph:
    """A real graph whose ONLY failing read is the point-side ENRICHMENT query.

    #15456 made `_enrich_point_priors` a SEED source, not only a row decorator, so
    its failure now shrinks the prior set. Scoped to the enrichment statement's own
    text so the entity legs and the traversal still answer: the arm has to show a
    PARTIAL report (`rows > 0` + `error`), not a whole-search failure.
    """

    def __init__(self, graph, fail_from: int = 1):
        self._graph = graph
        # Delegate through the PRIVATE verb spelling, as this file's own seeding does
        # (`_Graph.entity` calls `proj.g._query`): the sweep counts an untyped
        # `graph.query`/`.update`/`.delete` receiver as residue and its ratchet forbids
        # a rise, so a test double must not add one. A double decides BEFORE delegating,
        # so nothing about what these arms test changes.
        self._write = graph._query
        self._read = graph._query
        #: 1-based index of the first enrichment call that RAISES. `1` is the default
        #: (every read fails); `2` lets the FIRST read succeed and fails only a later
        #: one, which is a different defect with a different report.
        self._fail_from = fail_from
        self._calls = 0

    #: The injection is scoped to the enrichment STATEMENT, but it must not hinge on
    #: which verb the leg uses: pinning one verb's literal text meant a correct
    #: `query` -> `ro_query` fix (enrichment is a pure READ; `query` is the minting
    #: verb) made the injection silently stop firing, so the arm went red for a
    #: reason it does not name. Both verbs are intercepted.
    def _fails(self, cypher):
        if "collect(DISTINCT o.name)" not in str(cypher):
            return False
        self._calls += 1
        return self._calls >= self._fail_from

    def query(self, cypher, *args, **kwargs):
        if self._fails(cypher):
            raise RuntimeError("enrichment read timed out")
        return self._write(cypher, *args, **kwargs)

    def ro_query(self, cypher, *args, **kwargs):
        if self._fails(cypher):
            raise RuntimeError("enrichment read timed out")
        return self._read(cypher, *args, **kwargs)

    def _query(self, *args, **kwargs):
        return self._graph._query(*args, **kwargs)


class _EnrichBrokenProjection:
    """A live projection whose `g` fails only on the enrichment read, and which
    otherwise delegates every call (`create_about_edge` in the harness, etc.)."""

    def __init__(self, proj, fail_from: int = 1):
        self._proj = proj
        self.g = _EnrichBrokenGraph(proj.g, fail_from=fail_from)

    def __getattr__(self, name):
        return getattr(self._proj, name)


class _MintingRefusedGraph:
    """A real graph whose MINTING verb refuses the enrichment read.

    `_enrich_point_priors` is a pure READ, and `query` is GRAPH.QUERY — the verb that
    CREATES the named graph. This branch moved that read onto `ro_query`; nothing
    pinned it, so regressing it was silently green (measured: 19 + 123 + 352 tests
    across four files, all passing with the minting verb restored). Scoped to the
    enrichment statement's own text so the traversal and the entity legs still answer —
    the arm has to show a CLEAN report, not a failed one.
    """

    def __init__(self, graph):
        self._graph = graph
        # Delegate through the PRIVATE verb spelling, as this file's own seeding does
        # (`_Graph.entity` calls `proj.g._query`): the sweep counts an untyped
        # `graph.query`/`.update`/`.delete` receiver as residue and its ratchet forbids
        # a rise, so a test double must not add one. A double decides BEFORE delegating,
        # so nothing about what these arms test changes.
        self._write = graph._query
        self._read = graph._query

    def query(self, cypher, *args, **kwargs):
        # ⛔ TWO statements on this leg's read path, and the guard must see BOTH:
        # the point-SEED enrichment (`collect(DISTINCT o.name)`) AND the traversal
        # itself (the correlated `CALL { WITH e … }` window). Guarding only the
        # first left the invariant this double exists for UNTESTED on the
        # statement the leg is named after — measured: `graph.ro_query(` →
        # `graph.query(` at the traversal site reddened four arms whose doubles
        # lack `.query`, and `test_the_enrichment_read_uses_the_read_verb` — the
        # arm whose whole subject it is — stayed GREEN.
        if ("collect(DISTINCT o.name)" in str(cypher)
                or "CALL {" in str(cypher)):
            raise AssertionError(
                "a read on the structural-prior leg used the MINTING verb "
                "(`query`, GRAPH.QUERY) — both the point-SEED enrichment and the "
                "attachment traversal are pure reads and must go through `ro_query`")
        return self._write(cypher, *args, **kwargs)

    def ro_query(self, *args, **kwargs):
        return self._read(*args, **kwargs)

    def _query(self, *args, **kwargs):
        return self._graph._query(*args, **kwargs)


class _MintingRefusedProjection:
    def __init__(self, proj):
        self._proj = proj
        self.g = _MintingRefusedGraph(proj.g)

    def __getattr__(self, name):
        return getattr(self._proj, name)


class _LabelBrokenGraph:
    """A real graph whose ONLY failing reads are the per-LABEL traversals.

    The traversal loop runs once per attachment label (``Object``/``Subject``), and
    each iteration can fail independently. A flat ``report["error"] = …`` inside
    that loop keeps the LAST failure and evicts the first, so a capture whose two
    labels both failed reports one of them — the same measured-absence inversion the
    sibling compose exists to stop, one layer down.

    The injection is scoped to the TRAVERSAL statement (the correlated ``CALL``
    subquery) rather than to an attachment spelling, because the enrichment read
    carries both spellings and must keep answering: the arm needs the point-side
    seeds to exist, and only the traversal to fail. The message is per-label so the
    assertion can name which half was evicted instead of counting occurrences.
    """

    def __init__(self, graph):
        self._graph = graph
        # Delegate through the PRIVATE verb spelling, as this file's own seeding does
        # (`_Graph.entity` calls `proj.g._query`): the sweep counts an untyped
        # `graph.query`/`.update`/`.delete` receiver as residue and its ratchet forbids
        # a rise, so a test double must not add one.
        self._write = graph._query
        self._read = graph._query

    def _fails(self, cypher):
        text = str(cypher)
        if "CALL { WITH e MATCH (p:Point)" not in text:
            return None
        if "aboutObject" in text:
            return "object-label blip"
        if "aboutSubject" in text:
            return "subject-label blip"
        return None

    def query(self, cypher, *args, **kwargs):
        blip = self._fails(cypher)
        if blip:
            raise RuntimeError(blip)
        return self._write(cypher, *args, **kwargs)

    def ro_query(self, cypher, *args, **kwargs):
        blip = self._fails(cypher)
        if blip:
            raise RuntimeError(blip)
        return self._read(cypher, *args, **kwargs)

    def _query(self, *args, **kwargs):
        return self._graph._query(*args, **kwargs)


class _LabelBrokenProjection:
    def __init__(self, proj):
        self._proj = proj
        self.g = _LabelBrokenGraph(proj.g)

    def __getattr__(self, name):
        return getattr(self._proj, name)


@pytest.fixture()
def live_backend(monkeypatch):
    """Make `search_graph` believe a real, searchable backend is live."""
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda mode, sdk=None: True)
    monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")


def _install_fts(monkeypatch, *, entities=None, points=None):
    """Stub the FTS legs: they answer exactly the rows the test supplies.

    A leg that returns nothing is the condition under test — it stands for "this
    wording did not rank inside the window".
    """
    by_leg = {"object": list(entities or []), "point": list(points or [])}

    def _fts(_sdk, entity_type, query, limit=3, *, session_id=None):
        return list(by_leg.get(entity_type, []))

    monkeypatch.setattr(v2, "_fts_rows", _fts)


class _Graph:
    """Seeds nodes on the session's projection and takes them away again.

    Ids and names are UUID-suffixed so a shared (server-mode) graph cannot leak
    into another test's search, and teardown is DETACH DELETE rather than a wipe
    for the same reason — the projection is session-scoped and shared.
    """

    def __init__(self, proj):
        self.proj = proj
        self.point_ids: list[str] = []
        self.entity_ids: list[str] = []
        self.tag = f"15456-{uuid.uuid4().hex[:10]}"

    def entity(self, label: str, name: str, kind: str) -> str:
        eid = f"{self.tag}-{label.lower()}-{name}"
        kind_prop = "objectKind" if label == "Object" else "subjectKind"
        # `_query`, not `query`: the private spelling is already the post-sweep
        # name, so it is not an untyped residue receiver and the privatisation
        # ratchet does not red on it (`tests/test_14592_read_parity.py` and
        # `test_13826_write_gate.py` seed the same way). A WRITE keeps the
        # GRAPH.QUERY verb — this is a node creation, not a read.
        self.proj.g._query(
            f"CREATE (e:{label} {{id:$id, name:$name, {kind_prop}:$kind}})",
            params={"id": eid, "name": name, "kind": kind})
        self.entity_ids.append(eid)
        return eid

    def claim(self, content: str, *, status: str = "live", attached_to: str | None = None,
              rel: str = "aboutObject", point_id: str | None = None,
              kind: str = "statement") -> str:
        # `point_id` lets a caller mint a row in the SESSION TURN NAMESPACE
        # (`{session}_t{n}`), which is the only way to exercise the turn-echo drop
        # (#2552/#4509); `kind` lets it carry the production turn kind.
        pid = point_id or f"{self.tag}-p{len(self.point_ids)}"
        # ⛔ A distinct, MONOTONIC ISO timestamp per claim — the leg orders
        # newest-first on ``coalesce(p.createdAt, '')``, so this is the value the
        # ordering reads. An earlier cut KEPT the caller's date prefix and
        # appended a second one to it, producing ``2026-01-012026-01-02T…``, which
        # is not a timestamp at all — it sorted only because the malformed prefix
        # was constant. Built whole, so a future ISO-parsing consumer is not
        # handed a fixture that lies about its own type.
        created = f"2026-01-{len(self.point_ids) + 1:02d}T00:00:00Z"
        self.proj.g._query(
            "CREATE (p:Point {id:$id, content:$content, pointKind:$kind, "
            "status:$status, createdAt:$created})",
            params={"id": pid, "content": content, "kind": kind,
                    "status": status, "created": created})
        self.point_ids.append(pid)
        if attached_to:
            # The canonical attachment door, not a hand-rolled MERGE: it
            # validates the rel name against the declared about* set, so a
            # misspelt `_STRUCTURAL_REL_BY_LABEL` entry fails here instead of
            # seeding an edge the leg could never traverse.
            assert self.proj.create_about_edge(pid, attached_to, rel), (
                f"could not wire {pid} -[:{rel}]-> {attached_to}")
        return pid

    def cleanup(self) -> None:
        for label, ids in (("Point", self.point_ids), ("Object", self.entity_ids),
                           ("Subject", self.entity_ids)):
            if not ids:
                continue
            self.proj.g._query(
                f"MATCH (n:{label}) WHERE n.id IN $ids DETACH DELETE n",
                params={"ids": ids})


@pytest.fixture()
def graph(shared_proj):
    assert shared_proj is not None, "no graph backend available for this lane"
    g = _Graph(shared_proj)
    try:
        yield g
    finally:
        g.cleanup()


def _point_ids(search: dict) -> set[str]:
    return {str(p.get("id")) for p in search.get("points") or []}


# ── 1. the indicator: attached priors are in the set, terminal ones are not ──


def test_a_claim_attached_to_the_resolved_entity_reaches_the_verdict(
        monkeypatch, live_backend, graph):
    acme = graph.entity("Object", "Acme", "company")
    timing = graph.claim("Acme deploy takes 10 minutes.", attached_to=acme)
    cost = graph.claim("Acme is expensive.", attached_to=acme)
    retired = graph.claim("Acme deploy takes 99 minutes.", status="superseded",
                          attached_to=acme)
    # The FTS legs are BLIND to every claim: this is the measured failure — the
    # new sentence's wording does not rank the prior inside the 40-row window.
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[])

    search = v2.search_graph(_SDK(graph.proj), {"entities": [{"name": "Acme"}]}, "")

    ids = _point_ids(search)
    assert timing in ids, (
        "the claim attached to the resolved entity must be a prior even though "
        "no full-text query returned it — that is the whole point of #15456")
    assert cost in ids, "EVERY live claim attached to the entity is a prior"
    assert retired not in ids, (
        "a superseded claim is not a contradiction target — the leg reads the "
        "canonical terminal predicate, not 'any attached row'")
    # The VALUES of the contract, not its exact key set: the report is a diagnostic
    # record that gains keys as the leg learns to say more (it gained `ran` and
    # `seeds_capped` in review), and equality here reddened a behaviour test for an
    # additive change.
    _sp = search["structural_prior"]
    assert (_sp["entities"], _sp["rows"], _sp["error"], _sp["ran"]) == (
        1, 2, None, True), _sp

    # The payoff, at the product grain: the classifier now REACHES the changed
    # value through the traversed prior and names the id it supersedes. A
    # `number`-difference pair is used deliberately — `substituted_content` is a
    # RIVAL (`supersede_allowed` refuses it) and its closure is the declared-
    # contradiction arm owned by #14198, not by this leg.
    decision = v2.classify_consolidation(
        {"content": "Acme deploy takes 20 minutes."},
        search["points"],
        entity_mentions=["Acme"],
        current_date="2026-02-01")
    assert decision.decision == "UPDATE", (
        f"expected the attached prior to ground an UPDATE, got {decision.decision} "
        f"({decision.evidence})")
    assert decision.prior_id == timing, (
        "the superseded prior must be the ATTACHED one, not whatever the FTS "
        f"window happened to rank — got {decision.prior_id!r}")

    # #15428's target: identical input, identical prior set. Five runs, one answer.
    runs = [_point_ids(v2.search_graph(
        _SDK(graph.proj), {"entities": [{"name": "Acme"}]}, "")) for _ in range(5)]
    assert all(run == runs[0] for run in runs), (
        f"the prior set must not vary run to run: {runs}")


# ── 2. both attachment spellings are traversed ─────────────────────────────


def test_a_subject_attachment_is_traversed_through_a_candidate_point(
        monkeypatch, live_backend, graph):
    team = graph.entity("Subject", "the team", "team")
    sibling = graph.claim("the team ships weekly.", attached_to=team, rel="aboutSubject")
    candidate = graph.claim("the team debugs daily.", attached_to=team, rel="aboutSubject")
    # Only the candidate is retrieved by text; the SIBLING would stay invisible
    # without the traversal. The Subject seed comes from the candidate's own
    # `aboutSubject` edge — the entity legs derive `object` queries only, so a
    # Subject never arrives through them.
    _install_fts(monkeypatch,
                 points=[{"id": candidate, "content": "the team debugs daily.",
                          "kind": "statement"}])

    search = v2.search_graph(_SDK(graph.proj), {"points": [{"content": "the team debugs daily."}]}, "")

    ids = _point_ids(search)
    assert candidate in ids, "the text leg's own row is still a prior"
    assert sibling in ids, (
        "the sibling claim attached to the SAME Subject must be traversed — "
        "`aboutSubject` is written by the §5 subject binder, and a leg reading "
        "`aboutObject` alone misses every Subject-kind attachment")
    assert search["structural_prior"]["entities"] >= 1


# ── 3. fail open, and report that the traversal did not run ────────────────


def test_a_failed_traversal_keeps_the_other_legs_priors(monkeypatch, live_backend):
    sdk = _SDK(_BrokenProjection())
    _install_fts(monkeypatch,
                 entities=[{"id": "e1", "name": "Acme", "kind": "company"}],
                 points=[{"id": "p-text", "content": "Acme is expensive.",
                          "kind": "statement"}])

    search = v2.search_graph(
        sdk, {"entities": [{"name": "Acme"}],
              "points": [{"content": "Acme is expensive."}]}, "")

    assert search["degraded"] is False, "a failed traversal leg must not block a capture"
    assert "p-text" in _point_ids(search), "the legs that DID answer keep their priors"
    assert search["structural_prior"]["rows"] == 0
    assert search["structural_prior"]["error"], (
        "the failure must be REPORTED — silently returning zero rows would read "
        "downstream as 'nothing is attached to this entity'")
    assert "graph blip" in search["structural_prior"]["error"], (
        "the failure must come from the READ verb the leg calls — `query` is "
        "GRAPH.QUERY, the minting verb, and it answers here instead of raising")


# ── 4. a client with no projection issues no traversal ────────────────────


def test_a_client_without_a_projection_is_inert(monkeypatch, live_backend):
    _install_fts(monkeypatch,
                 entities=[{"id": "e1", "name": "Acme", "kind": "company"}],
                 points=[{"id": "p-text", "content": "Acme is expensive.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _NoProjectionSDK(),
        {"entities": [{"name": "Acme"}],
         "points": [{"content": "Acme is expensive."}]}, "")

    assert search["degraded"] is False
    assert "p-text" in _point_ids(search)
    # ⛔ The inert client must NOT report `error: None`: the documented contract
    # reads `rows: 0` + `error: None` as "the leg ran and found nothing", and this
    # client holds no graph, so nothing was measured. The shape that says "did not
    # run" is `error` set — the same signal the fail-open arm relies on.
    assert search["structural_prior"]["rows"] == 0
    assert search["structural_prior"]["error"], (
        "a client with no graph did not traverse anything, so the report must say "
        "so — `rows: 0` with no error is the 'ran and found nothing' shape")


def test_a_projection_without_a_graph_also_reports_that_it_did_not_run(
        monkeypatch, live_backend):
    """The OTHER inert arm: a projection is present but holds no graph.

    `_structural_prior_rows` has two arms that cannot traverse — no
    `sdk._get_proj`, and `_get_proj().g` falsy — and only the first was covered.
    The second is the easier one to lose to a refactor (it is a bare `if graph is
    None: return`), and losing it would restore the "ran and found nothing" report
    silently.

    FALSIFIER — value: whether `error` is set. Delete the
    `report["error"] = "the projection holds no graph …"` line and this reds while
    the no-projection arm above stays green.
    """
    class _BareProjection:
        g = None

    class _SDKWithEmptyProjection:
        def _get_proj(self):
            return _BareProjection()

    _install_fts(monkeypatch,
                 entities=[{"id": "e1", "name": "Acme", "kind": "company"}],
                 points=[])

    search = v2.search_graph(
        _SDKWithEmptyProjection(), {"entities": [{"name": "Acme"}]}, "")

    assert search["structural_prior"]["rows"] == 0
    assert search["structural_prior"]["error"], (
        "a projection holding no graph traversed nothing — `rows: 0` with no "
        "error would report a measured absence where there was no measurement")


# ── 5b. and the failure reaches the prompt the gap reviewer reads ──────────


def test_a_failed_traversal_is_stated_in_the_s4_prompt(monkeypatch, live_backend, graph):
    """#15456 / #5095 I1 — a failure nobody reads is a swallowed failure.

    `structural_prior["error"]` is the leg's report, but the S4 gap reviewer never
    sees the dict: it sees `_render_search_results`. `failure_policy.lookup_state`
    grades the object/event/point legs and the traversal is deliberately not one
    of them, so without a clause here the prompt is byte-identical between "the
    traversal ran and nothing is attached" and "the traversal did not run" — the
    reviewer is then invited to conclude an absence from a check that never
    happened, which is the I1 shape this whole PR is about.

    FALSIFIER — value: whether the rendered text names the traversal's failure.
    Delete the `_sp_note` block and the prompt says nothing about it, while
    `error` stays set on the report — so every other arm stays green.
    """
    _install_fts(monkeypatch,
                 entities=[{"id": "e1", "name": "Acme", "kind": "company"}],
                 points=[])

    search = v2.search_graph(
        _SDK(_BrokenProjection()), {"entities": [{"name": "Acme"}]}, "")

    assert search["structural_prior"]["error"], "the report carries the failure"
    rendered = v2._render_search_results(search)
    assert "ATTACHMENT TRAVERSAL did not run" in rendered, (
        "the S4 prompt must say the traversal did not run, or it reads as a "
        "measured absence.\n" + rendered)
    assert "UNRESOLVED" in rendered, "and it must name what may not be inferred"
    # A CLEAN run must stay clean: no note about a traversal that did run.
    healthy_entity = graph.entity("Object", "Healthy Acme", "company")
    _install_fts(monkeypatch,
                 entities=[{"id": healthy_entity, "name": "Healthy Acme",
                            "kind": "company"}],
                 points=[])
    healthy = v2.search_graph(
        _SDK(graph.proj), {"entities": [{"name": "Healthy Acme"}]}, "")
    assert healthy["structural_prior"]["error"] is None, healthy["structural_prior"]
    assert "ATTACHMENT TRAVERSAL did not run" not in v2._render_search_results(healthy), (
        "the clause must not appear when the traversal succeeded")


def test_a_partial_traversal_says_partial_not_did_not_run():
    """The leg has TWO failure shapes interior to `_structural_prior_rows`, and the
    absolute wording was wrong for one of them.

    A per-LABEL failure sets ``error`` and CONTINUES, so the other label's rows are
    real — and they are rendered in the SAME prompt. Saying "did not run" directly
    above rows the leg did return is a claim the prompt itself falsifies, and it
    tells the gap reviewer to distrust attachment evidence it holds. The split is
    the report's own ``ran`` — NOT ``rows``: an ANSWERED label with no live
    attachment is ``rows: 0, ran: True``, and keyed on ``rows`` the note told a
    reader "did not run" right beside the ``entities`` it had just traversed.

    Asserted on `_render_search_results` directly because the partial shape needs a
    graph that raises on one label only, which the suite's fixtures do not build —
    the render is where the wrong wording would reach a consumer.

    FALSIFIER — value: whether the prompt says "did not COMPLETE" (partial, rows
    real) or "did not run". Force the ``ran`` branch to the absolute wording and
    this reds; the all-raising arm of the test above stays green.
    """
    partial = {
        "mode": "real", "degraded": False, "reason": None,
        "entities": [{"id": "e1", "name": "Acme", "kind": "company"}],
        "entities_unresolved": [],
        "points": [{"id": "p1", "content": "Acme deploy takes 10 minutes.",
                    "kind": "statement"}],
        "point_query_groups": [["p1"]],
        "events": [], "queries_run": 1,
        "query_coverage": {"derived": {"object": 1, "point": 1},
                           "ran": {"object": 1, "point": 1},
                           "failed": {}},
        "query_results": {"ran": ["object:Acme", "point:Acme"], "failed": []},
        "structural_prior": {"entities": 2, "rows": 1,
                             "error": "RuntimeError: subject label timeout",
                             "ran": True, "seeds_capped": False},
    }
    rendered = v2._render_search_results(partial)
    assert "did not COMPLETE" in rendered, (
        "a per-label failure is PARTIAL, not absent — the rows below it are real\n"
        + rendered)
    assert "did not run" not in rendered, (
        "the absolute wording contradicts the rows this same prompt shows\n"
        + rendered)


# ── 5. the documented shape is indexable on EVERY return path ──────────────


def test_the_degraded_exit_reports_that_the_traversal_did_not_run(
        monkeypatch):
    """The THIRD "did not run" path: a degraded lookup.

    `degraded` is reachable only from the FIRST query, so no entity/point row
    survived, so the seed set is empty and the leg returns through its zero-seed
    arm with `error: None` — the clean-run shape. The outer `degraded`/`reason`
    pair says the search did not run; the leg's own report has to say the same
    about the leg, or a consumer infers "traversed, nothing attached" from a run
    whose graph was unreachable.

    FALSIFIER — value: `error` on the degraded exit. Delete the
    `structural["report"]["error"] = degraded` assignment and this reds; every
    other arm stays green, because the other three exits are covered separately.
    """
    monkeypatch.setattr(v2, "_is_searchable_backend", lambda mode, sdk=None: True)
    monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")

    def _boom(_sdk, entity_type, query, limit=3, *, session_id=None):
        raise RuntimeError("connection reset by peer")

    monkeypatch.setattr(v2, "_fts_rows", _boom)

    search = v2.search_graph(
        _SDK(_BrokenProjection()), {"entities": [{"name": "Acme"}]}, "")

    assert search["degraded"] is True, "the first query failing degrades the lookup"
    assert search["structural_prior"]["entities"] == 0, "no seeds survived"
    assert search["structural_prior"]["rows"] == 0
    assert search["structural_prior"]["error"], (
        "nothing was traversed — `rows: 0` with `error: None` is the 'ran and "
        "found nothing' shape, on the path where the graph was unreachable")
    assert search["structural_prior"]["error"] == search["reason"], (
        "one fact, one statement")


@pytest.mark.parametrize("mode,sdk", [
    # path 1: the backend is not searchable (embedded FalkorDBLite, no URI)
    ("unsearchable", _SDK(_BrokenProjection())),
    # path 2: there is no graph client at all
    ("searchable", None),
])
def test_the_early_exits_still_carry_the_structural_prior_record(
        monkeypatch, mode, sdk):
    """#15456 / #5095 review A5 — a documented key must exist on EVERY return path.

    The two EARLY exits (an unsearchable backend, a missing client) return the
    ``empty`` shape before any query runs, and both omit the traversal entirely.
    They are exactly the paths where a consumer reads ``search["structural_prior"]
    ["error"]`` to learn WHY no traversal happened — the fail-open contract exists
    for the unresolved case, so a KeyError there is the one place it must not be.
    The file states the rule 20 lines above ``empty`` for ``query_coverage`` /
    ``query_results``; ``structural_prior`` is the third key under it.

    FALSIFIER — value: whether the key is in the returned dict at all. Delete the
    ``structural_prior`` line from ``empty`` and BOTH params raise
    ``KeyError: 'structural_prior'``.
    """
    if mode == "unsearchable":
        monkeypatch.setattr(v2, "_is_searchable_backend", lambda m, s=None: False)
        monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "embedded")
    else:
        monkeypatch.setattr(v2, "_is_searchable_backend", lambda m, s=None: True)
        monkeypatch.setattr(v2, "resolve_backend_mode", lambda: "real")

    search = v2.search_graph(sdk, {"entities": [{"name": "Acme"}]}, "")

    assert search["degraded"] is True, "both of these are early exits"
    assert search["reason"], "the early exit states why it did not search"
    # ⛔ `error` is SET here too: these two paths skipped the whole lookup, which
    # is the most complete "did not run" case in the function. `rows: 0` with
    # `error: None` is the documented "the leg RAN and found nothing" shape, and
    # a consumer reading `error` on the path where nothing was even attempted
    # must not learn "nothing is attached".
    assert search["structural_prior"]["entities"] == 0
    assert search["structural_prior"]["rows"] == 0
    assert search["structural_prior"]["error"], (
        "the early exit says why the SEARCH did not run; the traversal's own "
        "report must say the same, not report a clean run")
    assert search["structural_prior"]["error"] == search["reason"], (
        "one fact, one statement — the mirror keeps them from diverging")
    # and the render must not choke on the shape either.
    assert v2._render_search_results(search)


# ── 6. the traversal's rows reach the S4 prompt, not just the classifier ───


def test_a_traversed_prior_is_rendered_even_when_the_point_groups_fill_the_cap(
        monkeypatch, live_backend, graph):
    """#15456 / #14691 — a row the run CONSIDERED must not vanish from the prompt.

    The traversal's rows land in ``points`` but in no ``point_query_groups``
    entry, and the render walks those groups round-robin. It has a remainder
    sweep for ungrouped rows, but that sweep runs only ``if len(out) < cap`` —
    and the point leg now offers a FULL ``_POINT_PRIOR_WINDOW`` (40) per query,
    so two queries fill the 40-row cap on their own. In the ordinary capture the
    sweep is therefore never reached and an attached prior is adjudicated by the
    classifier while being absent from the gap reviewer's prompt, with no note
    saying so. Giving the traversal its own group makes it a SHARE of the render.

    FALSIFIER — value: whether the attached claim's id appears in the rendered
    text. Drop the ``point_groups.append(_structural_ids)`` and the row is
    present in ``search["points"]`` (the classifier's set) but missing from
    ``_render_search_results`` — the subset becomes silent.
    """
    acme = graph.entity("Object", "Acme", "company")
    attached = graph.claim("Acme deploy takes 10 minutes.", attached_to=acme)

    # Two point queries' worth of BLIND FTS rows (40 each, ids distinct from the
    # attached claim), so the round-robin groups alone fill the 40-row cap.
    filler = [{"id": f"{graph.tag}-f{i}", "content": f"filler claim {i}",
               "kind": "statement"} for i in range(v2._POINT_PRIOR_WINDOW)]
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=filler)

    search = v2.search_graph(
        _SDK(graph.proj),
        {"entities": [{"name": "Acme"}],
         "points": [{"content": "alpha claim"}, {"content": "beta claim"}]}, "")

    assert attached in _point_ids(search), "the attached prior is in the classifier's set"
    rendered = v2._render_search_results(search)
    assert f"- {attached} |" in rendered, (
        "a traversed prior must be VISIBLE to the S4 gap reviewer, not only to "
        "the classifier — otherwise the prompt omits a row the run considered "
        "and nothing says so.\n" + rendered)
    # ⛔ NOT asserted here: which `point_query_groups` entry carries the row. That is
    # the MECHANISM this fix happens to use, and pinning it made any equally-valid
    # render (a traversal group placed first, one group per label, or the remainder
    # sweep reaching an ungrouped row) red a test whose behaviour was unchanged — the
    # shape-pin `AGENTS.md` says to delete rather than keep ("would a better
    # implementation of the same behaviour redden this test?"). The visibility
    # assertion above is the behaviour, and it is the one the mutant reds: with the
    # traversal's `point_groups.append` dropped, a full-cap render's remainder sweep
    # is never reached and the row leaves the prompt, so the line above still
    # discriminates.


# ── 7. an echo-filled entity does not evict its genuine attached priors ────


def test_a_newer_swarm_of_turn_echoes_does_not_evict_the_attached_prior(
        monkeypatch, live_backend, graph):
    """#15456 review P2 — the per-entity window must not be spent on TRANSCRIPT.

    The graph-side window (a correlated `CALL { … ORDER BY … LIMIT $fetch }`)
    runs BEFORE the caller-side turn-echo drop, and this capture's own turn
    Points are attached to the SAME
    Objects a capture resolves (`sdk.session_link` wires
    `(turn Point)-[:aboutObject]->(Object)`, #3664) while carrying `createdAt` —
    so they sort NEWEST-first and, at a 1x fetch, eight of them fill every slot.
    The drop then discards all eight and the report reads
    `{"rows": 0, "error": None}`, which this leg's own contract defines as "the
    leg RAN and found nothing" — a measured absence where the measurement was
    starved, on exactly the entities a capture talks about most.

    FALSIFIER — value: whether the genuine claim is in the prior set at all.
    Set `_STRUCTURAL_ECHO_OVERFETCH = 1` (fetch == keep) and this reds while every
    other arm in this file stays green: the echoes take the whole window and the
    genuine prior is evicted before the drop can spare it.
    """
    session = f"{graph.tag}-sess"
    acme = graph.entity("Object", "Acme", "company")
    genuine = graph.claim("Acme deploy takes 10 minutes.", attached_to=acme)
    # MORE echoes than the leg keeps per entity, all NEWER, all in the session's
    # turn namespace and stamped with the production turn kind — i.e. the exact
    # shape `retrieval.is_turn_echo_row` drops, seeded through the same edge the
    # capture writes.
    echoes = [
        graph.claim(f"[user] Acme deploy takes {i} minutes.", attached_to=acme,
                    point_id=f"{session}_t{i}", kind="event")
        for i in range(v2._STRUCTURAL_PRIOR_PER_ENTITY + 2)
    ]
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[])

    search = v2.search_graph(
        _SDK(graph.proj), {"entities": [{"name": "Acme"}]}, "",
        session_id=session)

    ids = _point_ids(search)
    assert genuine in ids, (
        "the attached GENUINE claim must survive a swarm of the session's own "
        "turn echoes — they are transcript, not memory, and they sort newer, so "
        "a window spent on them is a window the prior never gets")
    assert not (set(echoes) & ids), (
        "no turn echo may enter the S3 prior set — the claim being extracted "
        "would NOOP-fold onto the wording it was extracted from (#2552/#4509)")
    assert search["structural_prior"]["rows"] >= 1, (
        "`rows: 0` beside `error: None` would report 'ran and found nothing' "
        "over a prior the drop had just been starved of")
# ── 8. a failed point-side enrichment is reported, not swallowed ───────────


def test_a_failed_enrichment_read_is_reported_as_a_partial_set(
        monkeypatch, live_backend, graph):
    """#15456 gave the enrichment query a SECOND role: it supplies the point-side
    seeds. Its failure therefore shrinks the prior set, and it must be REPORTED.

    FALSIFIER — value: `search["structural_prior"]["error"]` when the enrichment
    read raises while the entity legs answer. Before, the failure was swallowed by
    `_enrich_point_priors`' ``except: return``, so a run whose point-side attachments
    were never read reported the clean `rows: k, error: None` shape and a reader
    inferred "nothing is attached there" — the measured-absence inversion §4.4 I1
    is about, on the path this change adds.
    """
    acme = graph.entity("Object", "Acme", "company")
    candidate = graph.claim("Acme debugs daily.", attached_to=acme)
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[{"id": candidate, "content": "Acme debugs daily.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _SDK(_EnrichBrokenProjection(graph.proj)),
        {"entities": [{"name": "Acme"}],
         "points": [{"content": "Acme debugs daily."}]}, "")

    report = search["structural_prior"]
    assert "point-seed enrichment did not run" in (report["error"] or ""), (
        "a failed enrichment read must be REPORTED — it supplies the point-side "
        f"seeds, so omitting them silently is a measured absence; got {report!r}")
    assert candidate in _point_ids(search), (
        "the entity-leg seed still traverses, so this is a PARTIAL report "
        "(`rows > 0` + `error`), not a whole-search failure")
    rendered = v2._render_search_results(search)
    assert "did not COMPLETE" in rendered, (
        "the partial shape must reach the prompt the reviewer reads, not only the "
        "run's report — otherwise the note still reads as a complete traversal"
    )


def test_a_failed_post_pass_enrichment_is_reported_and_no_set_is_faked(
        monkeypatch, live_backend, graph):
    """The LEG's own enrichment is a SECOND read, and its failure is a second case.

    MEASURED DEFECT (review P1): `_enrich_point_priors(sdk, rows)` was called for its
    side effect and its returned message was DISCARDED. A failure here left every
    traversed row with NO `about_entities` key — which `_attachments_preserved` reads as
    UNKNOWN and fails OPEN on, letting a fold silently drop the candidate's attachment
    (the duplicate-mint defect the comment above that call records as measured) — and
    the run still reported a clean shape.

    The two halves are ALTERNATIVES, not a sequence, which is why they are split: a read
    that RAN gives each row a known-empty set; a read that FAILED gives no row one (a
    fabricated `[]` would state a measured absence) and says so in `error`.

    FALSIFIER — value: with NO point-side seeds, the leg's post-pass is the ONLY
    enrichment call, so a run that traverses a prior must report
    `prior enrichment did not run` AND leave that row without the key.
    """
    acme = graph.entity("Object", "Acme", "company")
    attached = graph.claim("Acme deploys on Fridays.", attached_to=acme)
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[])

    search = v2.search_graph(
        _SDK(_EnrichBrokenProjection(graph.proj)),
        {"entities": [{"name": "Acme"}]}, "")

    report = search["structural_prior"]
    assert attached in _point_ids(search), (
        f"this arm needs the traversal to have contributed a row; report {report!r}")
    assert "prior enrichment did not run" in (report["error"] or ""), (
        "a failed post-pass enrichment must be REPORTED, not swallowed — otherwise "
        f"the rows read as complete with their attachment sets unknown; got {report!r}")
    row = next(p for p in search["points"] if str(p.get("id")) == str(attached))
    assert "about_entities" not in row, (
        "a FAILED read must not fabricate a known-empty set — `[]` here states a "
        f"measured absence the run does not have; row {row!r}")


def test_both_enrichment_failures_are_reported_not_just_one(
        monkeypatch, live_backend, graph):
    """The report's `error` is COMPOSED, so neither failure may evict the other.

    The two reads that feed this leg are the point-SEED enrichment (search_graph's
    own) and the leg's post-pass. When BOTH fail, `report["error"]` has to name both:
    a compose written as `report["error"] = report["error"] or _rows_msg` keeps the
    first and silently drops the second, and an assignment keeps the second and loses
    the one that says the point-side seeds were never read. Each message is the only
    evidence for a different unmeasured set, so evicting either is a measured absence.

    FALSIFIER — value: with a point-side candidate seeded (so the seed read fires) and
    every enrichment read failing, both messages must be present.
    """
    acme = graph.entity("Object", "Acme", "company")
    attached = graph.claim("Acme debugs daily.", attached_to=acme)
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[{"id": attached, "content": "Acme debugs daily.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _SDK(_EnrichBrokenProjection(graph.proj)),
        {"entities": [{"name": "Acme"}],
         "points": [{"content": "Acme debugs daily."}]}, "")

    error = search["structural_prior"]["error"] or ""
    assert "point-seed enrichment did not run" in error, (
        f"the point-seed read's message must survive the compose; got {error!r}")
    assert "prior enrichment did not run" in error, (
        "the leg's own post-pass failure must NOT be evicted by the point-seed one — "
        f"`error or _rows_msg` loses it silently; got {error!r}")


def test_a_zero_seed_run_composes_with_the_already_set_enrichment_failure(
        monkeypatch, live_backend, graph):
    """The zero-seed message must not EVICT an already-set enrichment failure.

    Sibling of the arm above, one branch further out. When NO entity seed is
    traversed at all, `search_graph` still has to say the seed legs FAILED — and
    at that point `error` can already carry the point-seed enrichment failure,
    which names the OTHER unmeasured half. The two are different gaps of the same
    starved traversal, so a flat assignment at the zero-seed branch reports one
    and silently drops the other.

    FALSIFIER — value: both messages in `error` on a run that traversed 0 seeds.
    Restore the flat assignment at the zero-seed branch (the `=` instead of the
    compose) and the enrichment message disappears; every other arm stays green,
    which is why this branch needed its own falsifier.
    """
    graph.claim("Acme deploys on Fridays.")
    candidate = graph.claim("Acme deploys on Fridays.")

    _install_fts(monkeypatch,
                 entities=[],
                 points=[{"id": candidate, "content": "Acme deploys on Fridays.",
                          "kind": "statement"}])
    _stub = v2._fts_rows

    def _fts(sdk, entity_type, query, limit=3, *, session_id=None):
        # The FIRST leg must answer (a first-query failure degrades the whole
        # search); a LATER entity leg fails — which is how a capture whose entity
        # queries all failed arrives here with empty seeds.
        if entity_type == "object" and "zeta" in str(query).lower():
            raise RuntimeError("object leg timeout")
        return _stub(sdk, entity_type, query, limit=limit, session_id=session_id)

    monkeypatch.setattr(v2, "_fts_rows", _fts)

    search = v2.search_graph(
        _SDK(_EnrichBrokenProjection(graph.proj)),
        {"entities": [{"name": "Acme"}, {"name": "Zeta"}],
         "points": [{"content": "Acme deploys on Fridays."}]}, "")

    report = search["structural_prior"]
    error = report["error"] or ""
    assert report["entities"] == 0, (
        f"this arm needs a zero-seed run; got {report!r}")
    assert "point-seed enrichment did not run" in error, (
        "the enrichment failure is set BEFORE the zero-seed branch and must "
        f"survive it; got {error!r}")
    assert "the legs that supply seed entities FAILED" in error, (
        f"the zero-seed gap must still be reported; got {error!r}")


def test_both_label_failures_are_reported_not_just_the_last(
        monkeypatch, live_backend, graph):
    """One compose rule, a THIRD site: the per-LABEL traversal loop.

    Not a granular re-pin of the arm above: that one covers the pair of reads that
    feed the leg, and neither of them is inside this loop. The loop iterates one
    attachment label at a time, so it can fail twice in one run, and the site was
    written as a flat `report[\"error\"] = …` — which keeps the second failure and
    silently drops the first. Reverting that line leaves every other arm green, so
    the site needs its own falsifier.

    FALSIFIER — value: with seeds on BOTH labels and both traversal queries raising,
    each failure's own message must be present. A flat assignment yields exactly one.
    """
    acme = graph.entity("Object", "Acme", "company")
    datadog = graph.entity("Subject", "Datadog", "vendor")
    in_object = graph.claim("Acme debugs daily.", attached_to=acme)
    # A candidate point the point leg retrieves and the enrichment read attaches to a
    # SUBJECT — which is the only way the Subject bucket gets a seed at all, since the
    # entity legs derive `object` queries only.
    on_subject = graph.claim("Datadog is reliable.", attached_to=datadog,
                            rel="aboutSubject")
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[{"id": on_subject, "content": "Datadog is reliable.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _SDK(_LabelBrokenProjection(graph.proj)),
        {"entities": [{"name": "Acme"}],
         "points": [{"content": "Acme debugs daily."}]}, "")

    error = search["structural_prior"]["error"] or ""
    assert "object-label blip" in error, (
        "the Object label's failure must survive a later label's failure — a flat "
        f"`report['error'] = …` evicts it; got {error!r}")
    assert "subject-label blip" in error, (
        "the Subject label's failure must be reported too, not only the last one; "
        f"got {error!r}")
    assert in_object not in _point_ids(search), (
        "this arm needs BOTH traversals to have failed — otherwise the Object half "
        "did not fail and the assertion above proves nothing; "
        f"got {_point_ids(search)!r}")


# ── 8b. the per-ENTITY budget is charged per entity, not per label ──────────


def test_a_row_reachable_from_two_labels_is_charged_to_both(monkeypatch, live_backend, graph):
    """A prior attached to an Object AND a Subject must not spend only the Object's
    budget.

    MEASURED DEFECT (review P2): the traversal dedupes a row ACROSS labels — the
    row is one prior, which is right — but it did so BEFORE charging the
    per-entity budget, so a row reachable from both spellings was charged to the
    first label's seed only. With that Object seed saturated, the row was evicted
    even though the Subject seed it was ALSO reached by had every slot free, and
    the report still read ``rows: 8, error: None`` — a slot-bookkeeping limit
    presented as "not attached", which is the exact class this leg exists to
    remove (#15456).

    FALSIFIER — value: the shared claim is the OLDEST attached row, so it cannot
    survive on the Object's newest-8 window; it survives only if the Subject seed
    is charged for it. Drop the cross-label charge and this reds on that id alone.
    """
    per = v2._STRUCTURAL_PRIOR_PER_ENTITY
    acme = graph.entity("Object", "Acme", "company")
    team = graph.entity("Subject", "the Acme team", "team")
    # Created FIRST => oldest, so it loses the Object's newest-`per` window.
    shared = graph.claim("Acme deploy takes 12 minutes.", attached_to=acme)
    assert graph.proj.create_about_edge(shared, team, "aboutSubject"), (
        "the fixture must attach the SAME claim to the Subject as well")
    for i in range(per):
        graph.claim(f"Acme newer claim {i}.", attached_to=acme)
    # The Subject seed reaches the leg through a candidate point's own
    # `aboutSubject` edge (the entity legs derive `object` queries only).
    candidate = graph.claim("the Acme team debugs daily.", attached_to=team,
                            rel="aboutSubject")
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[{"id": candidate, "content": "the Acme team debugs daily.",
                          "kind": "statement"}])

    # A POINT in the input, not only an entity: the point leg's row is what carries
    # the `aboutSubject` id that seeds the Subject bucket (`_structural_prior_seeds`
    # reads it off the enriched point, and the entity legs derive `object` queries
    # only) — with an entity-only input there is no Subject seed and the arm would
    # pass for the wrong reason.
    search = v2.search_graph(
        _SDK(graph.proj),
        {"entities": [{"name": "Acme"}],
         "points": [{"content": "the Acme team debugs daily."}]}, "")

    assert shared in _point_ids(search), (
        "a claim attached to BOTH an Object and a Subject was charged only to the "
        f"saturated Object seed and evicted; report {search['structural_prior']!r}")


# ── 8c. a CAPPED seed set is reported as narrowed, not as the whole set ─────


def test_a_capped_seed_set_is_reported_as_narrowed(monkeypatch, live_backend, graph):
    """``entities`` is what the caller OFFERED; the traversal may bind fewer.

    MEASURED DEFECT (review P2, hit by two lanes independently): ``entities`` was
    summed BEFORE the ``_STRUCTURAL_PRIOR_MAX_SEEDS`` slice, so a run that traversed
    60 of 70 seeds reported 70 — and a consumer reading ``entities`` for coverage is
    told the wider number than the one measured. Both halves are pinned here because
    each alone is insufficient: ``entities`` is the count actually TRAVERSED (60),
    and ``seeds_capped`` says a WIDER set was handed in — ``entities: 60`` on its own
    reads identically whether 60 existed or 70 did and 10 were dropped.
    """
    cap = v2._STRUCTURAL_PRIOR_MAX_SEEDS
    offered = cap + 10
    entities = [{"id": f"cap-seed-{i}", "name": f"CapSeed{i}", "kind": "company"}
                for i in range(offered)]
    _install_fts(monkeypatch, entities=entities, points=[])

    search = v2.search_graph(_SDK(graph.proj), {"entities": [{"name": "CapSeed0"}]}, "")
    prior = search["structural_prior"]

    assert prior["entities"] == cap, (
        f"`entities` must count what the traversal ACTUALLY bound ({cap}), not the "
        f"{offered} seeds it was handed; got {prior!r}")
    assert prior["seeds_capped"] is True, (
        "a narrowed traversal must SAY it was narrowed, or `entities` reads as "
        f"coverage it did not have; got {prior!r}")


def test_the_enrichment_read_uses_the_read_verb(monkeypatch, live_backend, graph):
    """The point-side enrichment must READ, never mint.

    `query` is GRAPH.QUERY — the verb that CREATES the named graph — so a minting verb
    on this path is a graph-minting defect waiting for an empty projection, which is
    why the commit that moved it onto `ro_query` exists. No test pinned it: with the
    verb regressed the whole suite stayed green, because the failure a wrong verb causes
    is invisible on a graph that already exists.
    """
    acme = graph.entity("Object", "Acme", "company")
    attached = graph.claim("Acme deploys on Fridays.", attached_to=acme)
    candidate = graph.claim("Acme debugs daily.", attached_to=acme)
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[{"id": candidate, "content": "Acme debugs daily.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _SDK(_MintingRefusedProjection(graph.proj)),
        {"entities": [{"name": "Acme"}],
         "points": [{"content": "Acme debugs daily."}]}, "")

    report = search["structural_prior"]
    assert report["error"] is None, (
        "the enrichment read must succeed through `ro_query`; got "
        f"{report!r} — a minting-verb regression turns this into a recorded failure")
    assert attached in _point_ids(search), (
        "the attached prior must still be traversed after the enrichment read")


# ── 9. the leg's BOUNDS are the bounds it claims ───────────────────────────


def test_the_leg_is_bounded_per_entity(monkeypatch, live_backend, graph):
    """An entity's contribution is capped, and the cap keeps its NEWEST rows.

    The leg quotes this bound in its own docstring ("capped rows **per entity**")
    and nothing asserted what the window SELECTS. That matters twice over: the
    graph-side slice this leg USED to use (`collect(p)[0..$fetch]`) could not
    rank — `ORDER BY` did not survive the aggregation (measured on FalkorDB
    6.0.1: arrival order kept p4, p5 and p9..p14 of 16 and lost the newest) —
    and the correlated `CALL { … ORDER BY … LIMIT $fetch }` that replaced it
    ranks, but only the CALLER-side re-cut keeps that true once the echo drop
    has removed rows. A dropped rank, or one read off arrival order, ships green
    otherwise. See #15495, which the raw-window half of this arm was filed from
    and which the correlated form closed.

    FALSIFIER — value, not shape: seed MORE than the cap on one entity and read
    the ids back. The fixture timestamps ascend with creation order, so the tail
    is the newest set; a slice that never runs keeps also the oldest.
    """
    per = v2._STRUCTURAL_PRIOR_PER_ENTITY
    acme = graph.entity("Object", "Acme", "company")
    claims = [graph.claim(f"Acme claim {i}.", attached_to=acme)
              for i in range(per * 2)]
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[])

    search = v2.search_graph(_SDK(graph.proj), {"entities": [{"name": "Acme"}]}, "")
    found = set(_point_ids(search)) & set(claims)

    assert found == set(claims[-per:]), (
        f"the per-entity bound is {per} and it must keep the NEWEST of the "
        f"{len(claims)} attached claims; kept {sorted(found)}, expected "
        f"{sorted(claims[-per:])}")


def test_the_leg_is_bounded_per_run(monkeypatch, live_backend, graph):
    """The rows ONE capture's prior set may gain are capped, newest-first.

    `_STRUCTURAL_PRIOR_MAX_ROWS` is a COST bound ("the set `classify_consolidation`
    scans per candidate claim") and the half that keeps a heavily-attached corpus
    from turning a capture into an unbounded read.

    FALSIFIER — value: more entities than the cap can cover, each saturated, so
    the union overflows by construction; exactly the cap must survive, and it must
    be the newest rows.
    """
    per, cap = v2._STRUCTURAL_PRIOR_PER_ENTITY, v2._STRUCTURAL_PRIOR_MAX_ROWS
    entities, seeded = [], []
    for i in range(cap // per + 1):
        eid = graph.entity("Object", f"Bulk{i}", "company")
        entities.append({"id": eid, "name": f"Bulk{i}", "kind": "company"})
        seeded.extend(graph.claim(f"Bulk{i} claim {j}.", attached_to=eid)
                      for j in range(per))
    assert len(seeded) > cap, "the fixture must overflow the cap to prove it applies"
    _install_fts(monkeypatch, entities=entities, points=[])

    search = v2.search_graph(_SDK(graph.proj), {"entities": [{"name": "Bulk0"}]}, "")
    found = set(_point_ids(search)) & set(seeded)

    assert len(found) == cap, (
        f"the per-run cap must retain exactly {cap} traversed rows, kept "
        f"{len(found)} of {len(seeded)} seeded")
    # ⛔ AND IT MUST SAY IT CUT. `rows: 60` reads identically whether 60 were retained
    # or 100 were and 40 were dropped — the same doctrine the SEED cap follows
    # (`seeds_capped`, review P2). Measured: the flag was absent on a truncated run.
    assert search["structural_prior"]["rows_capped"] is True, (
        "a run whose row cap truncated the retained set must report `rows_capped`, "
        f"or `rows` reads as complete coverage; got {search['structural_prior']!r}")


# ── 10. a STARVED run says partial, not "did not run" ──────────────────────


def test_a_starved_run_with_zero_rows_says_partial_not_did_not_run(
        monkeypatch, live_backend, graph):
    """`rows: 0` is not the discriminator for "did the traversal run".

    The pass/fail split in the S4 note keyed on `rows`, so a run where the entity
    legs DID traverse and answered, but the enrichment read failed and nothing
    survived, rendered "the ATTACHMENT TRAVERSAL did not run" directly beside
    `entities: 1` — the note contradicting the report it prints (measured, #15470
    review). `ran` is the signal; this arm covers the `rows: 0` half of the split,
    which the `rows > 0` arm above cannot.

    FALSIFIER — value: the wording in the rendered prompt for a run whose report is
    `{entities: 1, rows: 0, error: <enrichment>, ran: True}`.
    """
    acme = graph.entity("Object", "Acme", "company")
    # A text-leg candidate that is attached to NOTHING: the enrichment read runs
    # (so its failure is reachable) but no attachment is ever traversed.
    orphan = graph.claim("An unrelated claim about the weather.")
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[{"id": orphan, "content": "An unrelated claim about the weather.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _SDK(_EnrichBrokenProjection(graph.proj)),
        {"entities": [{"name": "Acme"}], "points": [{"content": "weather"}]}, "")

    report = search["structural_prior"]
    assert report["rows"] == 0 and report["entities"] >= 1, (
        f"this arm needs a run with seeds and zero surviving rows; got {report!r}")
    assert report["ran"] is True, (
        "the leg answered a label, so `ran` must be True even with zero rows — "
        f"got {report!r}")
    rendered = v2._render_search_results(search)
    assert "did not COMPLETE" in rendered, (
        "a run that traversed but kept nothing is PARTIAL, not absent:\n" + rendered)
    assert "ATTACHMENT TRAVERSAL did not run" not in rendered, (
        "the absolute wording contradicts `entities >= 1` in the same report:\n"
        + rendered)


def test_the_seed_bound_is_what_the_report_counts():
    """`entities` must count the seeds TRAVERSED, not the buckets handed in.

    The binder applies `_STRUCTURAL_PRIOR_MAX_SEEDS` per label, so a capture with
    more attached ids than the bound reads only the bound — and a report that
    counted the raw buckets would claim coverage the run did not have, with the
    untraversed remainder reading as "traversed, nothing attached" (the inversion
    this leg's `error`/`ran` keys exist to close).

    FALSIFIER — value: `report["entities"]` and the ids actually bound into the
    statement, on a seeds dict larger than the caps. Count the raw buckets and the
    first reds; drop the cap and the second does.
    """
    seen: list[int] = []

    class _NoRows:
        def ro_query(self, _cypher, params=None, **_kw):
            seen.append(len((params or {}).get("ids") or []))

            class _R:
                def __init__(self):
                    self.result_set: list = []
            return _R()

    class _Sdk:
        @staticmethod
        def _get_proj():
            from types import SimpleNamespace
            return SimpleNamespace(g=_NoRows())

    seeds = {"Object": [f"o{i}" for i in range(75)],
             "Subject": [f"s{i}" for i in range(75)]}
    out = v2._structural_prior_rows(_Sdk(), seeds)

    assert out["report"]["entities"] == 2 * v2._STRUCTURAL_PRIOR_MAX_SEEDS, (
        "the report counts what the binder will traverse, not the raw buckets "
        f"({out['report']!r} over {len(seen)} reads)")
    assert seen and max(seen) == v2._STRUCTURAL_PRIOR_MAX_SEEDS, (
        f"the read is bounded too — got per-label id counts {seen}")
    assert out["report"]["ran"] is True, (
        "a bound that answered IS a run: `rows: 0` here is a measured absence")


def test_a_traversed_prior_carries_its_complete_attachment_set(monkeypatch, live_backend, graph):
    """A prior reached through ONE seed must report EVERY entity it is attached to.

    `about_entities` has one meaning across producers: the point's `aboutObject`
    names. The traversal used to fill it from the SEED it arrived through, so a
    prior attached to Acme AND Globex carried `['Acme']` — and
    `_attachments_preserved` (#5006's fold guard) then refused a fold the prior
    fully supports, re-minting an IDENTICAL claim as a duplicate point (#15470
    review, measured).

    FALSIFIER — value: the traversed row's `about_entities` and the classifier's
    NOOP on an identical candidate. Fill it from the seed and the subset test
    refuses the fold, so the decision becomes ADD.
    """
    acme = graph.entity("Object", "Acme", "company")
    globex = graph.entity("Object", "Globex", "company")
    prior = graph.claim("Acme deploy takes 10 minutes.", attached_to=acme)
    graph.proj.g._query(
        "MATCH (p:Point {id:$pid}), (o:Object {id:$oid}) "
        "CREATE (p)-[:aboutObject]->(o)",
        params={"pid": prior, "oid": globex})
    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[])

    search = v2.search_graph(_SDK(graph.proj), {"entities": [{"name": "Acme"}]}, "")
    row = next(p for p in search["points"] if p["id"] == prior)
    assert set(row.get("about_entities") or []) == {"Acme", "Globex"}, (
        "the attachment set is the point's OWN, not the seed's: "
        f"{row.get('about_entities')!r}")

    decision = v2.classify_consolidation(
        {"content": "Acme deploy takes 10 minutes."}, search["points"],
        entity_mentions=["Acme", "Globex"])
    assert decision.decision == "NOOP", (
        "the fold loses nothing — the prior carries every entity the candidate "
        f"names — so a duplicate must not be minted; got {decision.decision}")


def test_a_subject_only_prior_reads_as_known_not_unknown(monkeypatch, live_backend, graph):
    """A prior with NO Object attachment reports `[]`, not "unknown".

    `_attachments_preserved` is fail-OPEN on an absent set, so a row whose
    attachment set we just READ must not be left absent: a prior reached only
    through `aboutSubject` would then permit a fold that silently drops the
    candidate's attachments (#15470 review). Known-empty is the safe, honest
    shape — and it is a fact the leg measured, not an inference.
    """
    subject = graph.entity("Subject", "the team", "core:team")
    prior = graph.claim("Release train ships on Fridays.",
                        attached_to=subject, rel="aboutSubject")
    candidate = graph.claim("Release train ships on Mondays.",
                            attached_to=subject, rel="aboutSubject")
    # The Subject seed arrives through the candidate's own `aboutSubject` edge (the
    # entity legs derive `object` queries only), and the CANDIDATE must not be the
    # prior being asserted on here — it is retrieved by text and carries its own set.
    _install_fts(monkeypatch,
                 points=[{"id": candidate,
                          "content": "Release train ships on Mondays.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _SDK(graph.proj),
        {"points": [{"content": "Release train ships on Mondays."}]}, "")
    row = next(p for p in search["points"] if p["id"] == prior)
    assert row.get("about_entities") == [], (
        "a read attachment set is KNOWN (empty), never absent: "
        f"{row.get('about_entities')!r}")


def test_a_subject_only_prior_retrieved_by_text_reads_as_known(monkeypatch, live_backend, graph):
    """The `[]` convention must survive the leg that KEEPS the dict.

    `search_graph` keeps the FTS leg's dict when both legs hold the same point
    (`_present_point_ids`), so a Subject-only prior retrieved by TEXT takes the
    point leg's `about_entities` and never the traversal's stamp. While the shared
    read guarded its write with `if names:`, that row carried NO key — UNKNOWN to
    `_attachments_preserved`, which fails OPEN — and a fold silently dropped the
    candidate's attachments (#15470 review, measured).

    FALSIFIER — value: the key's presence on a text-retrieved, subject-only prior.
    Restore `if names:` in `_enrich_point_priors` and this reds; the
    traversal-only arm above stays green, which is why that one does not cover it.
    """
    team = graph.entity("Subject", "the team", "core:team")
    prior = graph.claim("Release train ships on Fridays.",
                        attached_to=team, rel="aboutSubject")
    candidate = graph.claim("Release train ships on Fridays.",
                            attached_to=team, rel="aboutSubject")
    # BOTH rows come back from the TEXT leg, so its dict is the one that survives.
    _install_fts(monkeypatch,
                 points=[{"id": prior, "content": "Release train ships on Fridays.",
                          "kind": "statement"},
                         {"id": candidate, "content": "Release train ships on Fridays.",
                          "kind": "statement"}])

    search = v2.search_graph(
        _SDK(graph.proj),
        {"points": [{"content": "Release train ships on Fridays."}]}, "")
    row = next(p for p in search["points"] if p["id"] == prior)
    assert "about_entities" in row, (
        "a read attachment set is KNOWN, never absent — absent fails the fold guard "
        "OPEN and the candidate's attachments are dropped")
    assert row["about_entities"] == [], row["about_entities"]


def test_a_failed_label_does_not_count_its_seeds_as_traversed(monkeypatch, live_backend, graph):
    """`entities` counts what was TRAVERSED, so a failed label's seeds must not count.

    A per-label failure is non-fatal: the other label answers and the run proceeds.
    Counting the failed label's seeds made the report claim coverage while the same
    dict's `error` said otherwise — the "record and read disagree" class this report
    exists to prevent (#15470 review).

    FALSIFIER — value: `entities` on a two-label run where one label raises. Delete
    the subtraction in the `except` and it counts both buckets.
    """
    acme = graph.entity("Object", "Acme", "company")
    team = graph.entity("Subject", "the team", "core:team")
    attached = graph.claim("Acme ships on Fridays.", attached_to=acme)
    graph.claim("Acme ships on Fridays.", attached_to=team, rel="aboutSubject")
    candidate = graph.claim("Acme ships on Fridays.", attached_to=team, rel="aboutSubject")

    class _SubjectFails(type(graph.proj.g)):
        pass  # placeholder, kept out of the way of the wrapper below

    class _Wrap:
        def __init__(self, inner):
            self._inner = inner

        def ro_query(self, cypher, *args, **kwargs):
            if "aboutSubject" in str(cypher) and "CALL" in str(cypher):
                raise RuntimeError("subject label timeout")
            return self._inner.ro_query(cypher, *args, **kwargs)

        def query(self, *args, **kwargs):
            # `_query`, the post-sweep private spelling: an untyped `.query(` receiver
            # is NEW residue to `tools/sdk_privatise.py`, which reds the required
            # `surface-guard` leg (same reason the other doubles pass through this way).
            return self._inner._query(*args, **kwargs)

        def _query(self, *args, **kwargs):
            return self._inner._query(*args, **kwargs)

    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[{"id": candidate, "content": "Acme ships on Fridays.",
                          "kind": "statement"}])
    sdk = _SDK(graph.proj)
    sdk._get_proj = lambda: type("P", (), {"g": _Wrap(graph.proj.g)})()

    search = v2.search_graph(
        sdk, {"entities": [{"name": "Acme"}],
              "points": [{"content": "Acme ships on Fridays."}]}, "")

    report = search["structural_prior"]
    assert report["error"], "the failed label is reported"
    assert report["ran"] is True, "the label that answered IS a run"
    assert report["entities"] == 1, (
        "only the Object bucket was traversed (2 buckets offered); a failed label's "
        f"seeds are not coverage — got {report!r}")
    assert attached in _point_ids(search), "the answered label's prior still arrives"


def test_a_shading_failure_does_not_un_count_the_seeds_it_read(
        monkeypatch, live_backend, graph):
    """A raise AFTER the graph answered does not un-read the label's seeds.

    The sibling arm above covers a label whose QUERY failed. This one covers the
    other half, which has the opposite answer: the shading loop lives inside the
    same `try` (so one malformed row cannot abort a capture), so a raise there
    arrives at the same `except` — after the graph ANSWERED. Subtracting the
    label's whole seed count there reports `entities: 0` beside the rows that label
    had already contributed: the record reading as narrower than what it shipped.

    FALSIFIER — value: `entities` after a shading raise on the only label that ran.
    Delete the `answered` guard and it reads 0 with `ran: True` beside it.
    """
    acme = graph.entity("Object", "Acme", "company")
    graph.claim("Acme debugs daily.", attached_to=acme)

    class _ShortRow:
        """Answers the traversal with a zero-length row: `r[0]` raises IndexError."""

        def __init__(self, inner):
            self._inner = inner

        def ro_query(self, cypher, *args, **kwargs):
            if "CALL" in str(cypher) and "(e:Object)" in str(cypher):
                return type("R", (), {"result_set": [()]})()
            return self._inner.ro_query(*args, **kwargs)

        def query(self, *args, **kwargs):
            # `_query`, the post-sweep private spelling: an untyped `.query(` receiver
            # is NEW residue to `tools/sdk_privatise.py`, which reds the required
            # `surface-guard` leg (same reason the other doubles pass through this way).
            return self._inner._query(*args, **kwargs)

        def _query(self, *args, **kwargs):
            return self._inner._query(*args, **kwargs)

    _install_fts(monkeypatch,
                 entities=[{"id": acme, "name": "Acme", "kind": "company"}],
                 points=[])
    sdk = _SDK(graph.proj)
    sdk._get_proj = lambda: type("P", (), {"g": _ShortRow(graph.proj.g)})()

    search = v2.search_graph(sdk, {"entities": [{"name": "Acme"}]}, "")

    report = search["structural_prior"]
    assert "IndexError" in (report["error"] or ""), (
        f"this arm needs the shading raise to be the reported failure; got {report!r}")
    assert report["ran"] is True, f"the graph answered; got {report!r}"
    assert report["entities"] == 1, (
        "the label's seed WAS traversed — the graph answered — so a raise while "
        f"shading its rows must not subtract it; got {report!r}")
