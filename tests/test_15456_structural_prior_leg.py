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


class _BrokenGraph:
    def query(self, *_a, **_kw):
        raise RuntimeError("graph blip")


class _BrokenProjection:
    g = _BrokenGraph()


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
        self.proj.g.query(
            f"CREATE (e:{label} {{id:$id, name:$name, {kind_prop}:$kind}})",
            params={"id": eid, "name": name, "kind": kind})
        self.entity_ids.append(eid)
        return eid

    def claim(self, content: str, *, status: str = "live", attached_to: str | None = None,
              rel: str = "aboutObject", created_at: str = "2026-01-01T00:00:00Z") -> str:
        pid = f"{self.tag}-p{len(self.point_ids)}"
        created_at = created_at[:-10] + f"2026-01-{len(self.point_ids) + 1:02d}T00:00:00Z"
        self.proj.g.query(
            "CREATE (p:Point {id:$id, content:$content, pointKind:'statement', "
            "status:$status, createdAt:$created})",
            params={"id": pid, "content": content, "status": status,
                    "created": created_at})
        self.point_ids.append(pid)
        if attached_to:
            self.proj.g.query(
                "MATCH (p:Point {id:$pid}), (e {id:$eid}) "
                f"MERGE (p)-[:{rel}]->(e)",
                params={"pid": pid, "eid": attached_to})
        return pid

    def cleanup(self) -> None:
        for label, ids in (("Point", self.point_ids), ("Object", self.entity_ids),
                           ("Subject", self.entity_ids)):
            if not ids:
                continue
            self.proj.g.query(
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
    assert search["structural_prior"] == {"entities": 1, "rows": 2, "error": None}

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
    assert search["structural_prior"] == {"entities": 1, "rows": 0, "error": None}, (
        "a lightweight client holds no graph to traverse — the leg is inert, not "
        "broken, and says so by contributing no rows and no error")
