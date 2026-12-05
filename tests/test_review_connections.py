"""Deterministic tests for review_connections (#913 W6).

review_connections is the hygiene counterpart to connect (design:
product/2026-08-11-tooling-surface-consolidation.md, PR #912):

  - mode=add:    surface related-but-MISSING connections (semantic similarity
                 above threshold, no existing edge). Suggestions only — the
                 agent decides; never creates.
  - mode=prune:  flag ILLOGICAL/stale connections via EP signals:
                   * stale          — edge incident to a retracted/superseded/
                                      outdated/archived/deprecated point
                                      (terminal or legacy outdated flag)
                   * contested      — edge incident to a claim with high
                                      posterior variance (stored EP params)
                                      or a claim with an incoming NAND edge
                   * contradictory  — the same pair is BOTH IMPL- and
                                      NAND-linked
  - mode=both:   runs both, returns {add: [...], prune: [...]}.
  - READ-ONLY:   review_connections never mutates the graph.

Determinism: similarity is injected via similarity_fn (same seam as the
injectable rankers in #898 recall) so tests never depend on embedding-model
availability. EP params are written directly to the graph (stored-prior
read), so no EP run is needed either.

Runs against the embedded FalkorDBLite SDK (sdk_factory, conftest) — no
Docker required.
"""
from __future__ import annotations

import pytest

from tests._legacy_mechanisms import legacy_nand_operator
from tortoise.live import TERMINAL_EXCLUDED_STATUSES

# ── Helpers ──────────────────────────────────────────────────────────


def _sim(pairs: dict[tuple[str, str], float]):
    """Build an injectable similarity_fn from a {sorted_pair: score} map.

    The real signature is similarity_fn(points) -> {(a_id, b_id): score}
    with a_id < b_id; the injected fn ignores contents and returns the
    fixed map (deterministic regardless of embedding-model availability).
    """
    def _fn(points):
        out = {}
        for (a, b), s in pairs.items():
            if s > 0 and any(p["id"] == a for p in points) \
                    and any(p["id"] == b for p in points):
                out[(a, b)] = s
        return out
    return _fn


def _edge_prune(entries, issue=None):
    """Filter prune entries by issue (None = all)."""
    if issue is None:
        return entries
    return [e for e in entries if e["issue"] == issue]


# ── mode=add ─────────────────────────────────────────────────────────

def test_add_surfaces_missing_connection(sdk_factory, tmp_path):
    """Related-but-unconnected pair is suggested; already-connected pair is NOT."""
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "kubernetes rollout plan")
    p2 = sdk._create_point("statement", "kubernetes rollout plan v2")
    p3 = sdk._create_point("statement", "kubernetes deployment guide")
    # p1-p2 are ALREADY connected (shared IMPL operator); p1-p3 are not.
    sdk._create_operator("IMPL", p1["id"], [p2["id"]], label="supports")

    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({(p1["id"], p2["id"]): 0.9, (p1["id"], p3["id"]): 0.8}),
    )
    assert set(result.keys()) == {"add"}
    add = result["add"]
    assert len(add) == 1, f"expected exactly 1 suggestion, got {add}"
    sug = add[0]
    assert {sug["from"], sug["to"]} == {p1["id"], p3["id"]}
    assert sug["suggested_relation"] == "IMPL"
    assert isinstance(sug["reason"], str) and len(sug["reason"]) > 0
    assert abs(sug["similarity"] - 0.8) < 1e-9
    # The connected pair (p1,p2) must NOT be suggested even though it has
    # the HIGHER similarity.
    assert {sug["from"], sug["to"]} != {p1["id"], p2["id"]}


def test_add_does_not_suggest_connected_pairs(sdk_factory, tmp_path):
    """Already-connected pairs are never suggested."""
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "the cat sat on the mat")
    p2 = sdk._create_point("statement", "the cat sat on the mat")
    sdk._create_operator("IMPL", p1["id"], [p2["id"]])
    # Also connect via a direct (operator-less) edge, reification rule
    # (ontology v3.5 §8) — direct edges must count as connected too.
    p3 = sdk._create_point("statement", "the cat sat on the mat")
    sdk._get_proj().g.query(
        "MATCH (a:Point {id:$a}), (b:Point {id:$b}) CREATE (a)-[:IMPL]->(b)",
        params={"a": p1["id"], "b": p3["id"]},
    )
    # p2-p3: connect via a shared operator too so EVERY pair is connected.
    sdk._create_operator("IMPL", p2["id"], [p3["id"]])

    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 0.95,
            (p1["id"], p3["id"]): 0.95,
            (p2["id"], p3["id"]): 0.95,
        }),
    )
    assert result["add"] == []


def test_add_excludes_same_source_pairs(sdk_factory, tmp_path):
    """Same-source pairs are never suggested — shared provenance is not a
    missing connection.

    Consecutive sections of one document are near-duplicates by
    construction (0.89+ cosine — the band embeddings.py reserves for
    near-duplicates) and crowd the add queue on a mined corpus, so they are
    excluded even ABOVE threshold, while cross-source pairs at a lower
    similarity are still suggested.
    """
    sdk = sdk_factory(tmp_path)
    doc = "doc://same-corpus.md"
    p1 = sdk._create_point("statement", "deployment section intro",
                          extractedFrom=doc)
    p2 = sdk._create_point("statement", "deployment section details",
                          extractedFrom=doc)
    p3 = sdk._create_point("statement", "deployment runbook elsewhere",
                          extractedFrom="doc://other-corpus.md")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 1.0,   # same source — the HIGHEST score
            (p1["id"], p3["id"]): 0.8,   # cross-source — lower score
            (p2["id"], p3["id"]): 0.8,
        }),
    )
    add = result["add"]
    assert len(add) == 2, f"expected the 2 cross-source pairs, got {add}"
    # The 1.0-similarity same-source pair must NOT be among them.
    assert all({e["from"], e["to"]} != {p1["id"], p2["id"]} for e in add)


def test_add_keeps_pairs_that_share_only_a_session_source(
        sdk_factory, tmp_path):
    """A shared ``session:`` ref is a capture window, not one document, so
    it does NOT make a pair same-source.

    ``_extract_session_v2`` stamps EVERY point it mines with a single ref —
    ``extractedFrom=f"session:{session_id}"`` — so one capture call puts one
    Source across a whole conversation (200 points mined from 20 different
    documents all share it), and ``create_point`` infers the same ref from
    ``session_id``. An exclusion keyed on "the Source sets intersect" alone
    therefore returns an EMPTY add queue for every capture-built corpus,
    including the cross-document pairs mode=add exists to surface. Session
    provenance is capture identity, not co-authorship of one document.
    """
    sdk = sdk_factory(tmp_path)
    sess = "session:s1"
    p1 = sdk._create_point("statement", "kubernetes rollout plan",
                          extractedFrom=sess)
    p2 = sdk._create_point("statement", "kubernetes deployment guide",
                          extractedFrom=sess)
    p3 = sdk._create_point("statement", "postgres vacuum tuning",
                          extractedFrom="doc://ops.md")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 0.9,  # same session — DIFFERENT documents
            (p1["id"], p3["id"]): 0.8,
            (p2["id"], p3["id"]): 0.8,
        }),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert frozenset((p1["id"], p2["id"])) in pairs, (
        "a pair sharing only a capture session was excluded — mode=add is dead "
        f"on every capture-built graph; got {result['add']}")
    assert len(pairs) == 3, f"expected all 3 pairs, got {result['add']}"


def test_add_document_source_still_excludes_a_session_tagged_pair(
        sdk_factory, tmp_path):
    """Dropping session provenance must not drop the DOCUMENT exclusion: a
    pair whose points share a document source is still skipped even when it
    also carries a ``session:`` ref.

    Points are many-to-many with Sources (ontology §3.3), and capture points
    carry both refs, so the exclusion has to intersect the document sources
    rather than replace the rule with "has a session ref ⇒ ignore".
    """
    sdk = sdk_factory(tmp_path)
    doc = "doc://mined.md"
    p1 = sdk._create_point("statement", "deployment section intro",
                          extractedFrom=["session:s1", doc])
    p2 = sdk._create_point("statement", "deployment section details",
                          extractedFrom=["session:s1", doc])
    p3 = sdk._create_point("statement", "deployment runbook elsewhere",
                          extractedFrom=["session:s1", "doc://other.md"])
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 1.0,  # same document — must be excluded
            (p1["id"], p3["id"]): 0.8,
            (p2["id"], p3["id"]): 0.8,
        }),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert frozenset((p1["id"], p2["id"])) not in pairs, (
        f"same-document pair leaked back in: {result['add']}")
    assert len(pairs) == 2, f"expected the 2 cross-document pairs, got {result['add']}"


def test_add_tolerates_a_list_valued_source_url(sdk_factory, tmp_path):
    """A legacy Source whose `url` is a LIST must not break the read.

    ``_link_source``'s docstring records that pre-#3263 code silently MERGEd
    ONE Source whose ``url`` was an ARRAY, and that fix only stopped NEW ones
    — so such nodes exist in populated graphs. Classifying the session
    prefix in Cypher (``src.url STARTS WITH 'session:'``) made the engine
    TYPE-CHECK every url and the whole pool query raised
    ``ResponseError: Type mismatch: expected String or Null but was List``,
    which is NOT inside a try: one legacy node disabled the hygiene surface
    for every caller. A non-comparable url is not an identity, so it must
    fail OPEN — the pair is still suggested.
    """
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "kubernetes rollout plan")
    p2 = sdk._create_point("statement", "kubernetes deployment guide")
    sdk._get_proj().g.query(
        "MERGE (s:Source {url: $url}) "
        "WITH s MATCH (n:Point) WHERE n.id IN $ids "
        "MERGE (n)-[:extractedFrom]->(s)",
        params={"url": ["doc://a.md", "doc://b.md"],
                "ids": [p1["id"], p2["id"]]})
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({(p1["id"], p2["id"]): 0.9}),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert pairs == {frozenset((p1["id"], p2["id"]))}, (
        f"a list-valued source url was not failed-open; got {result['add']}")


def _link_to_source(sdk, points, url, **props):
    """Wire points to a Source with the given url + props (raw write)."""
    set_clause = " ".join(f"SET s.{k} = ${k}" for k in props)
    sdk._get_proj().g.query(
        "MERGE (s:Source {url: $url}) " + set_clause + " "
        "WITH s MATCH (n:Point) WHERE n.id IN $ids "
        "MERGE (n)-[:extractedFrom]->(s)",
        params={"url": url, "ids": [p["id"] for p in points], **props})


def test_add_excludes_pairs_from_one_corpus_permalink_file(
        sdk_factory, tmp_path):
    """``sourceKind='agentSession'`` is NOT a session marker on its own: the
    indexer stamps it on per-FILE corpus permalinks, which are one document.

    ``_index_process_unit`` mints ``corpus://<corpus>/<path>`` with the
    classifier's kind, and ``session_source_migration``'s docstring names
    that keyed population as explicitly distinct from the session node. Two
    sections of ONE such file are near-duplicates of one document, so the
    exclusion must still fire — keying it on the kind flag would silently
    stop excluding them.
    """
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "deployment section intro")
    p2 = sdk._create_point("statement", "deployment section details")
    p3 = sdk._create_point("statement", "deployment runbook elsewhere")
    permalink = "corpus://ops/docs/transcript-notes.md"
    _link_to_source(sdk, [p1, p2], permalink, sourceKind="agentSession")
    _link_to_source(sdk, [p3], "doc://other.md", sourceKind="document")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 1.0,   # one file — must be excluded
            (p1["id"], p3["id"]): 0.8,
            (p2["id"], p3["id"]): 0.8,
        }),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert frozenset((p1["id"], p2["id"])) not in pairs, (
        "a per-file corpus permalink was treated as a capture session — the "
        f"document exclusion stopped firing; got {result['add']}")
    assert len(pairs) == 2, f"expected the 2 cross-document pairs, got {result['add']}"


def test_add_excludes_pairs_from_one_episodic_transcript_file(
        sdk_factory, tmp_path):
    """``is_episodic=true`` is NOT a session marker on its own: the hosted
    narrative writer stamps it on the transcript DOCUMENT Source, which is
    one document per ``doc_<sha256(session:captured_at)>``.

    Keying the exclusion on the flag would silently stop excluding the
    sections of one transcript from each other.
    """
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "deployment section intro")
    p2 = sdk._create_point("statement", "deployment section details")
    doc = "doc_aa11"
    _link_to_source(sdk, [p1, p2], doc,
                    sourceKind="document", documentKind="transcript",
                    is_episodic=True)
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({(p1["id"], p2["id"]): 1.0}),
    )
    assert result["add"] == [], (
        "an episodic transcript DOCUMENT was treated as a capture session — "
        f"its same-document pair leaked in: {result['add']}")


def test_add_keeps_pairs_that_share_only_a_legacy_basename_session_source(
        sdk_factory, tmp_path):
    """A pre-#4005 session Source (bare-filename url, ``agentSession`` kind)
    is a capture session too, so it does NOT make a pair same-source.

    #4005 replaced the hosted commit's session-Source identity
    (``os.path.basename(ref.path)`` — literally ``session.md``) with the
    canonical ``session:<id>``, and nodes minted before it KEEP the bare
    basename: the session-source migration leaves a node it cannot attribute
    in place (``_LEGACY_CANDIDATES`` is its definition). Classifying on the
    ``session:`` prefix alone turns such a node into a DOCUMENT, so every pair
    of Points from one legacy capture is skipped — the empty-add failure this
    exclusion was corrected for, on the pre-#4005 population.
    """
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "kubernetes rollout plan")
    p2 = sdk._create_point("statement", "kubernetes deployment guide")
    p3 = sdk._create_point("statement", "postgres vacuum tuning")
    _link_to_source(sdk, [p1, p2], "session.md", sourceKind="agentSession")
    _link_to_source(sdk, [p3], "doc://ops.md", sourceKind="document")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 0.9,  # one legacy session — DIFFERENT docs
            (p1["id"], p3["id"]): 0.8,
            (p2["id"], p3["id"]): 0.8,
        }),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert frozenset((p1["id"], p2["id"])) in pairs, (
        "a legacy bare-filename session Source was treated as a document — "
        f"mode=add is dead on the pre-#4005 population; got {result['add']}")
    assert len(pairs) == 3, f"expected all 3 pairs, got {result['add']}"


def test_add_excludes_pairs_from_one_bare_filename_document_source(
        sdk_factory, tmp_path):
    """The legacy-session arm must not swallow DOCUMENTS: a bare-filename
    Source of kind ``document`` is still one document and still excludes.

    ``_LEGACY_CANDIDATES`` requires ``sourceKind='agentSession'`` for exactly
    this reason — a bare basename says nothing about being a session on its
    own (an indexer/caller can name a file ``readme.md``).
    """
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "deployment section intro")
    p2 = sdk._create_point("statement", "deployment section details")
    p3 = sdk._create_point("statement", "deployment runbook elsewhere")
    _link_to_source(sdk, [p1, p2], "readme.md", sourceKind="document")
    _link_to_source(sdk, [p3], "doc://other.md", sourceKind="document")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 1.0,   # one bare-filename document
            (p1["id"], p3["id"]): 0.8,
            (p2["id"], p3["id"]): 0.8,
        }),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert frozenset((p1["id"], p2["id"])) not in pairs, (
        "a bare-filename DOCUMENT source stopped excluding; the legacy-session "
        f"arm is too wide: {result['add']}")
    assert len(pairs) == 2, f"expected the 2 cross-document pairs, got {result['add']}"


def test_add_one_sided_source_is_not_same_source(sdk_factory, tmp_path):
    """The exclusion needs a SHARED source — a pair where only ONE point has
    a Source is still suggested (fail OPEN: a missing provenance never hides
    a suggestion).
    """
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "kubernetes rollout plan",
                          extractedFrom="doc://a.md")
    p2 = sdk._create_point("statement", "kubernetes deployment guide")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({(p1["id"], p2["id"]): 0.9}),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert pairs == {frozenset((p1["id"], p2["id"]))}, (
        f"a one-sided source hid a suggestion; got {result['add']}")


def test_add_scoped_pool_keeps_the_source_exclusion(
        sdk_factory, tmp_path, monkeypatch):
    """The SCOPED pool carries provenance too, so the exclusion is not a
    silent no-op for every scoped call.

    ``_review_pool`` builds the scoped branch by copying the row dict minus
    ``updated_at``; a copy that also dropped ``document_sources`` would make
    every scoped ``mode=add`` skip the exclusion (or raise ``KeyError``)
    while the whole-graph tests stay green.
    """
    sdk = sdk_factory(tmp_path)
    doc = "doc://scoped.md"
    p1 = sdk._create_point("statement", "kubernetes rollout plan",
                          extractedFrom=doc)
    p2 = sdk._create_point("statement", "kubernetes rollout details",
                          extractedFrom=doc)
    p3 = sdk._create_point("statement", "kubernetes runbook elsewhere",
                          extractedFrom="doc://other.md")
    monkeypatch.setattr(
        sdk, "_tortoise_fts_query",
        lambda *a, **k: [{"id": p["id"], "scores": {"rrf": 1.0}}
                         for p in (p1, p2, p3)])
    result = sdk._review_connections(
        mode="add",
        scope="kubernetes deployment",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 1.0,  # same source — the HIGHEST score
            (p1["id"], p3["id"]): 0.8,
            (p2["id"], p3["id"]): 0.8,
        }),
    )
    pairs = {frozenset((e["from"], e["to"])) for e in result["add"]}
    assert frozenset((p1["id"], p2["id"])) not in pairs, (
        f"same-source pair leaked through the scoped pool: {result['add']}")
    assert len(pairs) == 2, f"expected the 2 cross-source pairs, got {result['add']}"


def test_add_below_threshold_excluded(sdk_factory, tmp_path):
    """Pairs below the similarity threshold are not suggested."""
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "alpha")
    p2 = sdk._create_point("statement", "beta")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({(p1["id"], p2["id"]): 0.3}),  # < default 0.72
    )
    assert result["add"] == []


def test_add_default_threshold_boundary(sdk_factory, tmp_path):
    """A pair at 0.78 (inside the bge-small 'semantically related' band
    0.72+) IS suggested under the default threshold 0.72 (#1349 T14 — was
    0.45 inside the MiniLM band 0.35-0.51 under the old 0.40 default)."""
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "alpha")
    p2 = sdk._create_point("statement", "beta")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({(p1["id"], p2["id"]): 0.78}),
    )
    assert len(result["add"]) == 1
    assert result["add"][0]["similarity"] == pytest.approx(0.78)


def test_add_surfaces_iml_only_for_similar_unconnected(sdk_factory, tmp_path):
    """Every suggestion carries suggested_relation IMPL + a reason."""
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "alpha")
    p2 = sdk._create_point("statement", "beta")
    p3 = sdk._create_point("statement", "gamma")
    result = sdk._review_connections(
        mode="add",
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 0.9,
            (p1["id"], p3["id"]): 0.75,  # > default 0.72 (bge-small band, #1349 T14)
        }),
    )
    assert len(result["add"]) == 2
    for sug in result["add"]:
        assert set(sug.keys()) == {"from", "to", "suggested_relation", "reason", "similarity"}
        assert sug["suggested_relation"] == "IMPL"


def test_add_scope_topic_narrows_pool(sdk_factory, tmp_path, monkeypatch):
    """scope=<topic text> restricts the candidate pool via retrieval.

    The prompt is tested at its seam: ``_review_pool`` builds the scoped pool
    from ``sdk.tortoise_fts_query`` (sdk.py), so stubbing THAT makes the
    assertion independent of the embedder state (sparse vs dense) instead of
    opting out of one of them — and still fails if ``scope=`` is ignored
    (whole-graph pool -> the croissant pair becomes a suggestion).

    Note scope= is a POOL-NARROWING mechanism (it bounds the O(n²) pairwise
    pass), not a relevance gate; relevance is ``similarity_threshold`` (0.72)
    per pair — see the review_connections docstring. The stubbed similarity
    below is 0.9 for every pair, so only the pool can exclude the croissant.
    """
    sdk = sdk_factory(tmp_path)
    k1 = sdk._create_point("statement", "kubernetes rollout plan")
    k2 = sdk._create_point("statement", "kubernetes deployment pipeline")
    off = sdk._create_point("statement", "croissant bakery menu")
    # Retrieval seam: only the two in-scope points, in the PRODUCTION result
    # shape (tortoise_fts_query returns scores.rrf via SearchScores). A
    # positive score is required — _review_pool drops results whose score <= 0.
    monkeypatch.setattr(
        sdk, "_tortoise_fts_query",
        lambda *a, **k: [{"id": k1["id"], "scores": {"rrf": 1.0}},
                         {"id": k2["id"], "scores": {"rrf": 1.0}}])
    # Unscoped, similarity says EVERYTHING is related — but scoped to the
    # kubernetes topic, the croissant point is outside the pool and must not
    # appear in any suggestion.
    result = sdk._review_connections(
        mode="add",
        scope="kubernetes deployment rollout",
        similarity_fn=_sim({
            (k1["id"], k2["id"]): 0.9,
            (k1["id"], off["id"]): 0.9,
            (k2["id"], off["id"]): 0.9,
        }),
    )
    pairs = [frozenset((s["from"], s["to"])) for s in result["add"]]
    assert pairs, "expected at least one suggestion in the scoped pool"
    assert all(off["id"] not in p for p in pairs), \
        f"out-of-scope point leaked into suggestions: {result['add']}"
    assert frozenset((k1["id"], k2["id"])) in pairs


def test_add_invalid_mode_and_limits(sdk_factory, tmp_path):
    """Invalid mode raises; add_limit caps suggestions."""
    sdk = sdk_factory(tmp_path)
    with pytest.raises(ValueError, match="mode"):
        sdk._review_connections(mode="bogus")
    p1 = sdk._create_point("statement", "alpha")
    p2 = sdk._create_point("statement", "beta")
    p3 = sdk._create_point("statement", "gamma")
    result = sdk._review_connections(
        mode="add",
        add_limit=1,
        similarity_fn=_sim({
            (p1["id"], p2["id"]): 0.9,
            (p1["id"], p3["id"]): 0.8,
        }),
    )
    assert len(result["add"]) == 1
    # Cap applies after similarity sorting → the HIGHEST-similarity pair wins.
    assert result["add"][0]["similarity"] == pytest.approx(0.9)


# ── mode=prune ───────────────────────────────────────────────────────

def test_prune_flags_stale_retracted(sdk_factory, tmp_path):
    """Edge to a retracted point is stale with suggested_action prune."""
    sdk = sdk_factory(tmp_path)
    src = sdk._create_point("statement", "live source claim")
    victim = sdk._create_point("statement", "soon-to-be-retracted")
    sdk._create_operator("IMPL", src["id"], [victim["id"]])
    sdk._retract_point(victim["id"])

    result = sdk._review_connections(mode="prune")
    stale = _edge_prune(result["prune"], "stale")
    assert len(stale) == 1, f"expected 1 stale entry, got {result['prune']}"
    e = stale[0]
    assert e["from"] == src["id"] and e["to"] == victim["id"]
    assert e["relation"] == "IMPL"
    assert e["suggested_action"] == "prune"  # retracted → no successor → prune
    assert e["detail"]["stale_endpoint"] == victim["id"]
    assert e["detail"]["status"] == "retracted"


def test_prune_flags_stale_superseded_repoint(sdk_factory, tmp_path):
    """Edge to a superseded point is stale with suggested_action re-point
    (successor found via CORRECTS)."""
    sdk = sdk_factory(tmp_path)
    src = sdk._create_point("statement", "live source claim")
    old = sdk._create_point("statement", "superseded claim")
    replacement = sdk._create_point("statement", "replacement claim")
    sdk._create_operator("IMPL", src["id"], [old["id"]])
    sdk._supersede_point(old["id"], replacement["id"])
    # supersede TRANSFERS the operator edge to the replacement — so the old
    # point is clean. A NEW edge to the superseded old point is the stale
    # connection the reviewer must flag.
    sdk._create_operator("IMPL", src["id"], [old["id"]])

    result = sdk._review_connections(mode="prune")
    stale = _edge_prune(result["prune"], "stale")
    hits = [e for e in stale if e["to"] == old["id"]]
    assert len(hits) == 1, f"expected 1 stale entry to superseded point, got {stale}"
    assert hits[0]["suggested_action"] == "re-point"
    assert hits[0]["detail"]["successor"] == replacement["id"]
    assert hits[0]["detail"]["status"] == "superseded(outdated)", (
        # #13450: the diagnostic NAMES EVERY AXIS that ended the record, from
        # ONE spelling (`ep._input_status_label`) shared with the EP
        # `skipped_factors` report. `supersede_point` leaves the legacy
        # `outdated` flag set beside the new word, so BOTH markers are reported;
        # the pre-#13450 spelling printed the status word alone and could not
        # express the position axis at all (`live` for a closed endpoint).
        hits[0]["detail"]["status"])


def test_prune_flags_contested_high_variance(sdk_factory, tmp_path):
    """Edge incident to a high-variance claim is contested; low-variance
    claims are NOT flagged."""
    sdk = sdk_factory(tmp_path)
    a = sdk._create_point("statement", "contested claim")
    b = sdk._create_point("statement", "its supported claim")
    sdk._create_operator("IMPL", a["id"], [b["id"]])
    # Deterministic EP params (no EP run): Beta(1,2) → variance 2/36 ≈ 0.0556
    # > default variance_threshold 0.04 → contested.
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.ep_alpha=1.0, n.ep_beta=2.0",
        params={"id": a["id"]},
    )
    # Control pair: Beta(10,1) → variance ≈ 0.0069 < 0.04 → NOT contested.
    c = sdk._create_point("statement", "calm claim")
    d = sdk._create_point("statement", "its supported claim")
    sdk._create_operator("IMPL", c["id"], [d["id"]])
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.ep_alpha=10.0, n.ep_beta=1.0",
        params={"id": c["id"]},
    )

    result = sdk._review_connections(mode="prune")
    contested = _edge_prune(result["prune"], "contested")
    assert len(contested) == 1, f"expected exactly 1 contested entry, got {result['prune']}"
    e = contested[0]
    assert {e["from"], e["to"]} == {a["id"], b["id"]}
    assert e["relation"] == "IMPL"
    assert e["suggested_action"] == "review"
    assert e["detail"]["contested_endpoint"] == a["id"]
    assert e["detail"]["variance"] == pytest.approx(2.0 / 36.0, abs=1e-6)


def test_prune_flags_contested_incoming_nand(sdk_factory, tmp_path):
    """A live claim challenged by an incoming NAND operator edge is
    contested (derived `challenged` condition, ontology §5 — NAND on a LIVE
    point) even at low variance."""
    sdk = sdk_factory(tmp_path)
    x = sdk._create_point("statement", "attacked claim")
    y = sdk._create_point("statement", "attacker claim")
    sdk._update_point(x["id"], status="live")  # challenged requires LIVE
    sdk._create_operator("NAND", y["id"], [x["id"]])
    # Control pair: IMPL-only, uncalibrated → neither contested nor
    # contradictory.
    c = sdk._create_point("statement", "calm claim")
    d = sdk._create_point("statement", "its supported claim")
    sdk._create_operator("IMPL", c["id"], [d["id"]])

    result = sdk._review_connections(mode="prune")
    contested = _edge_prune(result["prune"], "contested")
    # The NAND links attacker→attacked; BOTH endpoints are live and carry
    # the incoming NAND edge (operator node fans out to both) → both are
    # contested, so the single NAND edge yields one entry.
    assert len(contested) == 1, f"expected 1 contested NAND entry, got {result['prune']}"
    e = contested[0]
    assert {e["from"], e["to"]} == {x["id"], y["id"]}
    assert e["relation"] == "NAND"
    assert e["suggested_action"] == "review"
    assert "NAND" in e["detail"]["reason"]
    # The IMPL control pair must not be flagged at all.
    assert not any(
        {c["id"], d["id"]} == {f["from"], f["to"]} for f in result["prune"])


def test_prune_nand_on_draft_not_contested(sdk_factory, tmp_path):
    """NAND into a DRAFT point is not `challenged` (ontology §5 requires
    live) — the draft victim is never the contested endpoint. (The live
    attacker y is challenged by its own NAND fan-out — that IS flagged.)"""
    sdk = sdk_factory(tmp_path)
    x = sdk._create_point("statement", "draft victim")  # stays draft
    y = sdk._create_point("statement", "attacker claim")  # promoted to live
    sdk._create_operator("NAND", y["id"], [x["id"]])
    result = sdk._review_connections(mode="prune")
    contested = _edge_prune(result["prune"], "contested")
    assert len(contested) == 1
    assert contested[0]["detail"]["contested_endpoint"] == y["id"]
    assert all(e["detail"]["contested_endpoint"] != x["id"] for e in contested)


def test_prune_flags_stale_outdated_flag(sdk_factory, tmp_path):
    """Legacy invalidate (outdated=true, status stays 'live') is reported
    stale
    with the status word AND the axis that made it stale — `live(outdated)`"""
    sdk = sdk_factory(tmp_path)
    src = sdk._create_point("statement", "live source claim")
    victim = sdk._create_point("statement", "old claim")
    replacement = sdk._create_point("statement", "new claim")
    sdk._create_operator("IMPL", src["id"], [victim["id"]])
    sdk._invalidate_point(victim["id"], replacement["id"])  # outdated=true, status stays live

    result = sdk._review_connections(mode="prune")
    stale = _edge_prune(result["prune"], "stale")
    assert len(stale) == 1
    e = stale[0]
    assert e["to"] == victim["id"]
    assert e["detail"]["status"] == "live(outdated)", (
        # #13450: the same axis-named display as the superseded pin above —
        # the record's own status word with the ending markers in parentheses,
        # so `live(outdated)` / `live(isClosed)` / `live(pipelineSlot)` all read
        # as one family instead of a bare token per axis.
        e["detail"]["status"])
    assert e["suggested_action"] == "re-point"
    assert e["detail"]["successor"] == replacement["id"]


@pytest.mark.parametrize("status", sorted(TERMINAL_EXCLUDED_STATUSES))
def test_prune_flags_a_stale_edge_for_every_canonical_stale_status(
        sdk_factory, tmp_path, status):
    """#8662: EVERY member of the canonical Point exclusion flags a stale edge.

    The pre-#4058 ``STALE_TERMINAL_STATUSES`` was a by-value copy of
    ``TERMINAL_STATUS_VALUES`` and so omitted the legacy ``deprecated`` — a
    connection to a deprecated Point was NOT flagged stale while every read
    surface excluded that Point. Parametrising over the CANONICAL exclusion
    (not over ``STALE_TERMINAL_STATUSES``) is what makes this test fail on the
    pre-fix code: a test that iterates the set under test cannot see a missing
    member, and a set that merely contains the right strings proves nothing
    (module doctrine). ``status`` is written directly because no SDK write
    path mints ``deprecated`` — it is legacy graph data
    (``live.LEGACY_NON_CURRENT_STATUS_VALUES``).
    """
    sdk = sdk_factory(tmp_path)
    src = sdk._create_point("statement", "live source claim")
    victim = sdk._create_point("statement", f"a {status} claim")
    sdk._create_operator("IMPL", src["id"], [victim["id"]])
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.status=$status",
        params={"id": victim["id"], "status": status},
    )

    result = sdk._review_connections(mode="prune")
    stale = _edge_prune(result["prune"], "stale")
    hits = [e for e in stale if e["to"] == victim["id"]]
    assert len(hits) == 1, (
        f"expected 1 stale entry for status={status}, got {stale}")
    e = hits[0]
    assert e["from"] == src["id"]
    assert e["suggested_action"] == "prune"  # no CORRECTS successor
    assert e["detail"]["stale_endpoint"] == victim["id"]
    assert e["detail"]["status"] == status


def test_prune_legacy_operator_without_idx(sdk_factory, tmp_path):
    """Legacy operators whose edges lack the idx property (pre-idx graphs)
    are still reviewed — all inputs degrade to unordered pairs (#913 review
    round 1: dict-keyed-by-None collapsed them to nothing)."""
    sdk = sdk_factory(tmp_path)
    src = sdk._create_point("statement", "legacy source")
    t1 = sdk._create_point("statement", "legacy target 1")
    t2 = sdk._create_point("statement", "legacy target 2")
    sdk._retract_point(t2["id"])
    # Raw-write a legacy operator node with IMPL edges but NO idx property.
    proj = sdk._get_proj()
    proj.g.query(
        "CREATE (op:Point {id:'legacy-op-1', is_operator:true, op_type:'IMPL'})"
    )
    for pid in (src["id"], t1["id"], t2["id"]):
        proj.g.query(
            "MATCH (op:Point {id:'legacy-op-1'}), (p:Point {id:$pid}) "
            "CREATE (op)-[:IMPL]->(p)",
            params={"pid": pid},
        )

    result = sdk._review_connections(mode="prune")
    stale = _edge_prune(result["prune"], "stale")
    # t2 is retracted → every pair involving t2 is stale (src-t2 and t1-t2).
    hits = [e for e in stale if t2["id"] in (e["from"], e["to"])]
    assert len(hits) == 2, f"expected 2 stale entries for legacy op, got {result['prune']}"
    assert all(e["relation"] == "IMPL" for e in hits)
    assert all(e["detail"]["via"] == "legacy-op-1" for e in hits)


def test_prune_stale_prefers_successor_endpoint(sdk_factory, tmp_path):
    """When BOTH endpoints of an edge are stale, the entry reports the
    endpoint WITH a CORRECTS successor (action re-point), not the first
    stale endpoint (Qwen gate, PR #933)."""
    sdk = sdk_factory(tmp_path)
    old_a = sdk._create_point("statement", "retracted claim")   # no successor
    old_b = sdk._create_point("statement", "superseded claim")  # successor
    repl = sdk._create_point("statement", "replacement claim")
    sdk._retract_point(old_a["id"])
    sdk._supersede_point(old_b["id"], repl["id"])
    sdk._create_operator("IMPL", old_a["id"], [old_b["id"]])

    result = sdk._review_connections(mode="prune")
    stale = _edge_prune(result["prune"], "stale")
    hit = [e for e in stale
           if {e["from"], e["to"]} == {old_a["id"], old_b["id"]}]
    assert len(hit) == 1, f"expected 1 stale entry for the pair, got {stale}"
    assert hit[0]["detail"]["stale_endpoint"] == old_b["id"]
    assert hit[0]["suggested_action"] == "re-point"
    assert hit[0]["detail"]["successor"] == repl["id"]


def test_prune_scope_empty_pool_returns_empty(sdk_factory, tmp_path, monkeypatch):
    """A scoped prune whose retrieval returns NOTHING returns [] — never the
    whole-graph flag list (fail quiet, consistent with mode=add).

    Note the precision (#2854): scope is a focus filter over nearest-match
    retrieval, so a scope merely ABSENT from the graph would normally still
    return its nearest neighbours. The empty pool here comes from retrieval
    itself returning nothing, which is what this test pins.

    Stubbed at the retrieval seam (``sdk.tortoise_fts_query``) rather than
    pinned to the sparse embedder state, so the guard is covered regardless of
    which retrieval legs are active — and still fails if the scope filter is
    removed (the whole-graph flag list would return the stale entry).
    """
    sdk = sdk_factory(tmp_path)
    src = sdk._create_point("statement", "live source claim")
    victim = sdk._create_point("statement", "doomed claim")
    sdk._create_operator("IMPL", src["id"], [victim["id"]])
    sdk._retract_point(victim["id"])
    monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda *a, **k: [])

    result = sdk._review_connections(mode="prune", scope="zzz-no-such-topic-xyz")
    assert result["prune"] == []




def test_prune_flags_contradictory_impl_nand(sdk_factory, tmp_path):
    """A pair linked by BOTH an IMPL and a NAND operator is contradictory."""
    sdk = sdk_factory(tmp_path)
    a = sdk._create_point("statement", "the deployment succeeded")
    b = sdk._create_point("statement", "the deployment failed")
    sdk._create_operator("IMPL", a["id"], [b["id"]], label="supports")
    legacy_nand_operator(sdk, a["id"], b["id"], label="opposes")
    # Control pair: IMPL-only → NOT contradictory.
    c = sdk._create_point("statement", "calm claim")
    d = sdk._create_point("statement", "its supported claim")
    sdk._create_operator("IMPL", c["id"], [d["id"]])

    result = sdk._review_connections(mode="prune")
    contradictory = _edge_prune(result["prune"], "contradictory")
    assert len(contradictory) == 2, \
        f"expected 2 contradictory entries (IMPL + NAND), got {result['prune']}"
    rels = {e["relation"] for e in contradictory}
    assert rels == {"IMPL", "NAND"}
    for e in contradictory:
        assert {e["from"], e["to"]} == {a["id"], b["id"]}
        assert e["suggested_action"] == "review"
    assert not any(
        {c["id"], d["id"]} == {f["from"], f["to"]} and f["issue"] == "contradictory"
        for f in result["prune"])


def test_prune_direct_edges_flagged(sdk_factory, tmp_path):
    """Operator-less direct edges (reification rule) are reviewed too."""
    sdk = sdk_factory(tmp_path)
    a = sdk._create_point("statement", "alpha")
    b = sdk._create_point("statement", "beta")
    sdk._get_proj().g.query(
        "MATCH (a:Point {id:$a}), (b:Point {id:$b}) CREATE (a)-[:NAND]->(b)",
        params={"a": a["id"], "b": b["id"]},
    )
    sdk._get_proj().g.query(
        "MATCH (a:Point {id:$a}), (b:Point {id:$b}) CREATE (a)-[:IMPL]->(b)",
        params={"a": a["id"], "b": b["id"]},
    )
    result = sdk._review_connections(mode="prune")
    contradictory = _edge_prune(result["prune"], "contradictory")
    assert len(contradictory) == 2
    assert {e["relation"] for e in contradictory} == {"IMPL", "NAND"}
    for e in contradictory:
        assert e["detail"]["via"] == "direct"


def test_prune_limit_caps(sdk_factory, tmp_path):
    """prune_limit caps the number of flagged entries."""
    sdk = sdk_factory(tmp_path)
    src = sdk._create_point("statement", "src")
    for i in range(3):
        v = sdk._create_point("statement", f"victim {i}")
        sdk._create_operator("IMPL", src["id"], [v["id"]])
        sdk._retract_point(v["id"])
    result = sdk._review_connections(mode="prune", prune_limit=2)
    assert len(result["prune"]) == 2
    assert all(e["issue"] == "stale" for e in result["prune"])


# ── mode=both + review-only contract ─────────────────────────────────

def test_both_returns_add_and_prune(sdk_factory, tmp_path):
    """mode=both returns non-empty add AND prune sections."""
    sdk = sdk_factory(tmp_path)
    # add-side: related-but-unconnected pair
    p1 = sdk._create_point("statement", "kubernetes rollout plan")
    p2 = sdk._create_point("statement", "kubernetes deployment guide")
    # prune-side: stale edge to a retracted point
    src = sdk._create_point("statement", "live source claim")
    victim = sdk._create_point("statement", "doomed claim")
    sdk._create_operator("IMPL", src["id"], [victim["id"]])
    sdk._retract_point(victim["id"])

    result = sdk._review_connections(
        mode="both",
        similarity_fn=_sim({(p1["id"], p2["id"]): 0.85}),
    )
    assert set(result.keys()) == {"add", "prune"}
    assert len(result["add"]) == 1
    assert {result["add"][0]["from"], result["add"][0]["to"]} == {p1["id"], p2["id"]}
    assert len(result["prune"]) == 1
    assert result["prune"][0]["issue"] == "stale"


def test_review_only_no_mutation(sdk_factory, tmp_path):
    """review_connections is READ-ONLY — the graph is byte-identical after
    both modes run (nodes, edges, properties, event log)."""
    sdk = sdk_factory(tmp_path)
    p1 = sdk._create_point("statement", "kubernetes rollout plan")
    p2 = sdk._create_point("statement", "kubernetes deployment guide")
    src = sdk._create_point("statement", "live source claim")
    victim = sdk._create_point("statement", "doomed claim")
    sdk._create_operator("IMPL", src["id"], [victim["id"]])
    sdk._retract_point(victim["id"])

    def snapshot():
        proj = sdk._get_proj()
        nodes = sorted(
            (str(r[0]), tuple(sorted((str(k), str(v)) for k, v in (r[1] or {}).items())))
            for r in proj.g.query("MATCH (n) RETURN n.id, properties(n)").result_set
        )
        rels = sorted(
            (r[0], str(r[1]), str(r[2]), tuple(sorted((str(k), str(v)) for k, v in (r[3] or {}).items())))
            for r in proj.g.query(
                "MATCH (a)-[r]->(b) RETURN type(r), a.id, b.id, properties(r)"
            ).result_set
        )
        return {"nodes": nodes, "rels": rels}

    before = snapshot()
    result = sdk._review_connections(
        mode="both",
        similarity_fn=_sim({(p1["id"], p2["id"]): 0.85}),
    )
    assert result["add"] and result["prune"]  # exercise both branches
    after = snapshot()
    assert after == before, "review_connections mutated the graph"


# ── MCP / registry surface ───────────────────────────────────────────

def test_registry_entry_readonly_and_sdk_method(sdk_factory, tmp_path):
    """The MCP tool is registered as read-only with the SDK method wired.

    ⛔ #11609 Phase 2 RETIRED `tortoise_review_connections` FORWARD into
    `tortoise_review_link_candidates(kind="connections", ...)`, so the door is in
    `RETIRED_TOOL_REGISTRY` (still resolvable, off the advertised list) and the
    LIVE row is the successor. Both halves are pinned here, because a retirement
    that silently kept the old row live — or dropped the read-only posture on the
    way — is exactly what this test exists to catch.
    """
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
    td = next(t for t in RETIRED_TOOL_REGISTRY if t.name == "tortoise_review_connections")
    # #12901 FINAL batch PRIVATISED the SDK method this door binds to — the body is
    # unchanged under the underscore, so the BINDING moves with it and the read-only
    # posture this case exists for is unchanged. A row still naming the retired public
    # spelling would not resolve at all.
    assert td.sdk_method == "_review_connections"
    assert td.annotations.read_only_hint is True
    assert td.annotations.destructive_hint is False
    assert td.http_policy is True
    assert td.group == "reasoning"

    live = next(t for t in TOOL_REGISTRY if t.name == "tortoise_review_link_candidates")
    assert live.sdk_method == "review_link_candidates"
    assert live.annotations.read_only_hint is True
    assert live.annotations.destructive_hint is False

    from tortoise.mcp_server import tortoise_review_connections
    assert callable(tortoise_review_connections)

    # SDK surface: the method exists and returns the documented shape.
    sdk = sdk_factory(tmp_path)
    assert callable(sdk._review_connections)


def test_mcp_description_states_the_same_document_exclusion():
    """#9923: the surface an MCP client reads must not under-describe add-mode.

    The exclusion is implemented in ``_review_add`` and documented on the SDK
    method, but ``FastMCPAdapter.register_all`` passes ``entry.description``
    from this registry to ``FunctionTool.from_function`` — so the registry
    literal is the ONLY description an MCP client ever sees. Without it a
    shorter/empty ``add`` list is indistinguishable from "this graph has
    nothing left to connect", which is the wrong reading the exclusion
    creates.

    The capture-session half is part of the same fact and is why the clause
    cannot be shortened to "same-source pairs are excluded": every point of
    one capture shares ``session:<id>``, so a reader taking that literally
    would conclude the whole capture door is excluded (see
    ``test_add_keeps_pairs_that_share_only_a_session_source``).
    """
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
    td = next(t for t in RETIRED_TOOL_REGISTRY if t.name == "tortoise_review_connections")
    desc = td.description
    assert "SAME DOCUMENT Source are EXCLUDED" in desc, desc
    assert "shared provenance is not a missing connection" in desc, desc
    assert "capture-session Source is a window, not a document" in desc, desc
    # ⚠️ #11609 Phase 2 moved the DOOR into `tortoise_review_link_candidates`, whose
    # registry description does NOT yet carry these three clauses — so the text an
    # MCP client now reads under-describes add-mode, which is the #9923 defect this
    # test was written against, one surface over. The clauses are asserted here on
    # the record that still holds them; closing the client-facing half means editing
    # the registry literal's `description`, which lands in the surface manifest's
    # `job` cells and therefore needs the owner-gated re-cut. Reported, not silently
    # re-pinned as if the live description were correct.
    live = next(t for t in TOOL_REGISTRY if t.name == "tortoise_review_link_candidates")
    assert "SAME DOCUMENT Source are EXCLUDED" not in live.description, (
        "the successor's description now states the exclusion — delete the ⚠️ note "
        "above and assert it HERE instead")
