"""#5011 — divergence detection must be by CONTENT, not by size.

The invariant this file guards (docs/architecture/STORAGE-ARCHITECTURE.md §3):

    derived tables = replay(the journal)

A count check (`log_points == db_points`) cannot see a projection that is WRONG
in content but RIGHT in size — a stale ``status``, a tampered ``content``, a
dropped field. Before this change the tree contained no projection digest at
all (a search for ``projection_hash`` over ``tortoise/`` returned 0 matches);
the field introduced here, ``projection_hash_sha256``, is the recorded graph
baseline.

Doctrine (TEST-DOCTRINE.md, Class B) — every test below answers both questions
in its docstring:

  (1) what value makes this test fail?
  (2) does the fixture contain a row where that value is reachable?

The load-bearing one is ``test_content_wrong_size_right_is_caught_where_count_is_not``:
its own ``delta == 0`` assertion proves the OLD check passes the very fixture
the new one must catch, so the test cannot pass vacuously.
"""
from __future__ import annotations

import os
from uuid import uuid4

import pytest

from tortoise.consistency import (
    _GRAPH_DEFAULTED_PROPS,
    _PROJECTION_STATE_FORMAT,
    _PROJECTION_STATE_SUPERSEDED_FORMATS,
    _WRITER_DEFAULTS,
    _compare_views,
    _digest,
    _fold_journal,
    _graph_fingerprint,
    _values_equal,
    baseline_warning,
    check_consistency,
    read_projection_state,
    recover_from_log,
)
from tortoise.log import EventLog
from tortoise.projection import FalkorProjection


def _proj(tmp_path, tag: str) -> FalkorProjection:
    # graph_name starts with `test_` so the bulk-wipe guard passes on the
    # docker lane; unique so parallel workers never share a graph.
    #
    # The DB FILE is tag-scoped too: the embedded lane ignores `graph_name`
    # (one store per file), so a second projection sharing `5011.db` would see
    # the first one's points and the count assertions would fail there only.
    name = f"test_5011_{tag}_{uuid4().hex[:8]}"
    return FalkorProjection(os.path.join(str(tmp_path), f"5011_{tag}.db"),
                            graph_name=name)


def _pt(pid: str, content: str, **extra) -> dict:
    p = {"id": pid, "content": content, "kind": "statement",
         "status": "live", "createdAt": "2026-01-01T00:00:00Z"}
    p.update(extra)
    return {"type": "PointAdded", "point": p}


def _seed(proj, log_path: str, events: list[dict]) -> EventLog:
    """Write the journal AND apply it — a faithful (non-diverged) projection."""
    log = EventLog(log_path)
    for ev in events:
        log.append(ev)
        proj.apply(ev)
    return log


def _state_json(*, seq: str = "0", digest: str = "0" * 64,
                fmt: int | None = None) -> str:
    """A projection-state sidecar for the tamper tests.

    ``fmt`` defaults to the CURRENT ``_PROJECTION_STATE_FORMAT``, so a test whose
    subject is a FIFO, a planted symlink or a boolean watermark keeps THAT
    subject instead of silently becoming a format-mismatch test on the next
    format bump. ``seq`` is a raw JSON token (``0``, ``true``, …).
    """
    return (f'{{"format_version": {fmt or _PROJECTION_STATE_FORMAT}, '
            f'"last_applied_seq": {seq}, '
            f'"projection_hash_sha256": "{digest}"}}')


@pytest.fixture
def proj(tmp_path):
    p = _proj(tmp_path, "x")
    try:
        yield p
    finally:
        p.close()


# ── the trap: content-wrong, size-right ───────────────────────────────────


def test_content_wrong_size_right_is_caught_where_count_is_not(proj, tmp_path):
    """(1) The value that makes this fail is the tampered ``content`` of ``p2``.
    Under the pre-#5011 count-only check it is INVISIBLE — which is why this
    test asserts ``delta == 0`` on the same fixture: the count check passes
    here, so only the content check can fail.
    (2) Reachable: ``p2`` is mutated in place via raw Cypher (the graph write
    path, no journal record), so a row carrying the bad value exists.
    """
    log_path = str(tmp_path / "trap.jsonl")
    _seed(proj, log_path, [_pt("p1", "first"), _pt("p2", "second")])

    first = check_consistency(log_path, proj)
    assert first["ok"], first
    assert first["adopted"], "pre-existing graph must be adopted on run 1"

    # Mutate ONE point in place: same ids, same node count, wrong content.
    proj.g.query("MATCH (n:Point {id:'p2'}) SET n.content='tampered'")

    result = check_consistency(log_path, proj)
    # The count-only verdict is STILL GREEN on this fixture:
    assert result["delta"] == 0
    assert result["log_points"] == result["db_points"] == 2
    # ...and the content verdict is the only thing that can catch it. The
    # cause is named precisely: the journal did NOT move, the graph did.
    assert result["ok"] is False
    assert result["hash_match"] is False
    assert result["divergence"] == "unrecorded-mutation"
    named = {d["id"]: d["fields"] for d in result["divergent_points"]}
    assert "p2" in named, result["divergent_points"]
    assert "content" in named["p2"], result["divergent_points"]
    assert "p1" not in named, "an untouched point must not be reported"


def test_stale_status_is_caught_by_content(proj, tmp_path):
    """A stale ``status`` (the issue's own example) — same trap, different field.
    (1) The value is ``status='retracted'`` on a live point. (2) The fixture
    holds that row after the in-place write."""
    log_path = str(tmp_path / "status.jsonl")
    _seed(proj, log_path, [_pt("p1", "kept")])
    check_consistency(log_path, proj)  # adopt

    proj.g.query("MATCH (n:Point {id:'p1'}) SET n.status='retracted'")
    result = check_consistency(log_path, proj)
    assert result["delta"] == 0, "size is unchanged — the count check is green"
    assert result["ok"] is False
    assert result["hash_match"] is False
    assert "status" in {f for d in result["divergent_points"] for f in d["fields"]}


def test_divergence_is_content_when_the_projection_folds_a_wrong_value(proj, tmp_path):
    """BOTH sides moved but disagree — a wrong fold, not a stall or a stray write.
    (1) Fails if the cause is misreported as 'lag' or 'unrecorded-mutation'.
    (2) Reachable: the journal advances one revision while the graph folds a
    different value for it."""
    log_path = str(tmp_path / "wrongfold.jsonl")
    _seed(proj, log_path, [_pt("p1", "v1")])
    check_consistency(log_path, proj)  # adopt at seq 1

    EventLog(log_path).append(
        {"type": "PointRevised", "id": "p1", "new_content": "v2"})
    proj.g.query("MATCH (n:Point {id:'p1'}) SET n.content='v2-WRONG'")

    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert r["divergence"] == "content", r
    assert "replay" in (r["action"] or "")


def test_missing_point_is_caught_even_when_a_ghost_replaces_it(proj, tmp_path):
    """Content catches a substitution the count cannot: same size, different id.
    (1) Delete ``p2`` and create a ghost in one turn — the count is 2 again.
    (2) Both the deletion and the ghost are reachable graph states."""
    log_path = str(tmp_path / "swap.jsonl")
    _seed(proj, log_path, [_pt("p1", "one"), _pt("p2", "two")])
    check_consistency(log_path, proj)  # adopt

    proj.g.query("MATCH (n:Point {id:'p2'}) DETACH DELETE n")
    proj.g.query("CREATE (:Point {id:'ghost', content:'not in journal'})")

    result = check_consistency(log_path, proj)
    assert result["delta"] == 0, "2 in, 2 out — a count check sees nothing"
    assert result["ok"] is False
    named = {d["id"] for d in result["divergent_points"]}
    assert {"p2", "ghost"} <= named, result["divergent_points"]


# ── adoption: an existing graph is adopted, never accused ─────────────────


def test_existing_graph_is_adopted_not_reported_diverged(proj, tmp_path):
    """(1) Fails if the first run against a pre-existing graph reports
    ``divergence`` or fails to record a baseline (``adopted`` False).
    (2) Reachable by construction: the fixture has NO projection-state SIDECAR
    next to its journal — exactly the state of every graph in production
    today."""
    log_path = str(tmp_path / "adopt.jsonl")
    _seed(proj, log_path, [_pt("p1", "a"), _pt("p2", "b")])

    assert read_projection_state(log_path) == (None, None), \
        "pre-existing: no baseline yet"

    r1 = check_consistency(log_path, proj)
    assert r1["ok"] is True
    assert r1["divergence"] is None
    assert r1["adopted"] is True, "first healthy run must ADOPT, not accuse"
    assert r1["watermark"] == 2
    assert r1["state_recorded"] is True
    assert r1["state_error"] is None

    stored, err = read_projection_state(log_path)
    assert err is None, err
    assert stored is not None and stored["last_applied_seq"] == 2
    assert stored["content_hash"] == r1["db_hash"]

    r2 = check_consistency(log_path, proj)
    assert r2["adopted"] is False, "adoption is one-time"
    assert r2["ok"] is True and r2["watermark"] == 2


def test_an_inconsistent_graph_is_never_adopted(proj, tmp_path):
    """Adoption must not bless a graph that is already wrong.
    (1) Fails if ``adopted``/state-write happen despite a size mismatch.
    (2) Reachable: the fixture injects a ghost before the first check."""
    log_path = str(tmp_path / "badfirst.jsonl")
    _seed(proj, log_path, [_pt("p1", "only one")])
    proj.g.query("CREATE (:Point {id:'ghost', content:'extra'})")

    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert r["adopted"] is False
    assert r["state_recorded"] is False
    assert read_projection_state(log_path)[0] is None, "no baseline for a bad graph"


# ── the watermark ─────────────────────────────────────────────────────────


def test_watermark_advances_with_the_journal(proj, tmp_path):
    """(1) Fails if the watermark is not re-recorded (it would stay at 2) or if
    the lag is miscomputed. (2) Reachable: a third event is appended+applied."""
    log_path = str(tmp_path / "wm.jsonl")
    _seed(proj, log_path, [_pt("p1", "a"), _pt("p2", "b")])
    assert check_consistency(log_path, proj)["watermark"] == 2

    log = EventLog(log_path)
    ev = _pt("p3", "c")
    log.append(ev)
    proj.apply(ev)

    r = check_consistency(log_path, proj)
    assert r["ok"] is True
    assert r["journal_events"] == 3
    assert r["watermark"] == 3, "the watermark must move with the journal"
    assert r["watermark_lag"] == 0


def test_projection_behind_the_journal_is_named_lag(proj, tmp_path):
    """journal moved, graph did NOT — a dropped projection write, not a wipe.
    (1) Fails if the cause collapses to a generic 'content'. (2) Reachable:
    append to the log without applying it."""
    log_path = str(tmp_path / "lag.jsonl")
    _seed(proj, log_path, [_pt("p1", "a")])
    check_consistency(log_path, proj)  # adopt at seq 1

    EventLog(log_path).append(_pt("p2", "never applied"))

    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert r["hash_match"] is False
    assert r["divergence"] == "lag", r
    assert r["watermark_lag"] == 1
    assert "re-apply" in (r["action"] or "")


def test_unrecorded_graph_write_is_named_unrecorded_mutation(proj, tmp_path):
    """graph moved, journal did NOT — the #4240 class (a write that bypassed
    the journal). (1) Fails if the cause is reported as a generic 'content'.
    (2) Reachable: an in-place write with no journal record."""
    log_path = str(tmp_path / "unrec.jsonl")
    _seed(proj, log_path, [_pt("p1", "a")])
    check_consistency(log_path, proj)  # adopt at seq 1

    proj.g.query("MATCH (n:Point {id:'p1'}) SET n.content='written raw'")

    r = check_consistency(log_path, proj)
    assert r["delta"] == 0, "size unchanged — only content moved"
    assert r["divergence"] == "unrecorded-mutation", r
    assert "#4240" in (r["action"] or "")


# ── coverage gaps are named, never silently hashed away ───────────────────


def test_uncarried_journal_content_is_named_not_hidden(proj, tmp_path):
    """An undeclared list prop is journal content the projection writer drops,
    and the loss is NAMED — never silently hidden.
    (1) Fails if the loss is reported as an empty list — i.e. hidden.
    (2) Reachable: the fixture's point carries ``custom_list``.

    ``tags`` was this test's exemplar until #2897 replayed it; the mechanism is
    unchanged and is now pinned on a prop that is still uncarried."""
    log_path = str(tmp_path / "listy.jsonl")
    _seed(proj, log_path, [_pt("p1", "listy", custom_list=["a", "b"])])

    r = check_consistency(log_path, proj)
    assert "custom_list" in r["uncarried_journal_fields"], r
    # The gap is reported as a COVERAGE GAP; it does not masquerade as a
    # content divergence (which would make the check unusable until #2795).
    assert r["ok"] is True
    assert r["divergence"] is None


def test_tags_are_compared_not_exempted(proj, tmp_path):
    """#2897: ``tags`` is replay-carried now, so the #5011 check must COMPARE it.

    An exemption (an ``_uncarried``/exclusion entry) is the blind spot that
    would let the old loss return unseen — the reason the field moved out of
    ``_UNCARRIED_CONTENT_PROPS`` and into ``_POINT_HANDLED``.
    (1) Fails if ``tags`` is put back into a skip list (the tampered graph then
        reads healthy), or if the replay writer stops carrying it (the faithful
        ``ok`` assertion fails).
    (2) Reachable: the fixture's point carries ``tags`` and the graph's copy is
        then tampered.
    """
    log_path = str(tmp_path / "tags.jsonl")
    _seed(proj, log_path, [_pt("p1", "tagged", tags=["alpha", "beta"])])
    assert "tags" not in check_consistency(
        log_path, proj)["uncarried_journal_fields"]
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'p1'}) SET n.tags=['beta']")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False, r
    assert "tags" in {f for d in r["divergent_points"] for f in d["fields"]}, r


def test_a_tag_edit_does_not_read_as_a_false_divergence(proj, tmp_path):
    """#2897: the CHECKER's reference fold must mirror the writer's tag fold.

    ``check_consistency`` builds its journal view through ``_apply_one`` — the
    same function the pure fold loops over, and the base its own docstring calls
    ground truth — so emptying ``_UNCARRIED_CONTENT_PROPS`` made ``tags``
    COMPARED while the reference fold still ignored every ``PointRevised``
    carrying one. The journal side kept the CREATION list, the faithfully
    replayed graph held the EDITED one, and the run reported
    ``divergence="content"`` on ``tags`` — with an ``action`` (*reconcile by
    replaying the journal*) that could never clear it, because replay produces
    exactly the graph that was already there. That is the false-divergence class
    ``_canonical_point_fields``'s own docstring calls a defect (#8317 review P1,
    reproduced).
    (1) Fails if ``_apply_one`` stops folding the edit or the clear, or if the
        writer stops carrying them — either way the two views disagree and the
        run goes red on a graph that is byte-faithful.
    (2) Reachable: the journal holds a create carrying two tags, then an edit
        carrying one, then an explicit ``None`` clear.
    """
    log_path = str(tmp_path / "tagedit.jsonl")
    _seed(proj, log_path, [_pt("p1", "tag churn", tags=["alpha", "beta"])])
    assert check_consistency(log_path, proj)["ok"] is True

    for revision in ({"tags": ["alpha"]}, {"tags": None}):
        EventLog(log_path).append(
            {"type": "PointRevised", "id": "p1", **revision})
        proj.apply({"type": "PointRevised", "id": "p1", **revision})
        r = check_consistency(log_path, proj)
        assert r["ok"] is True, (
            f"the tag revision {revision!r} read as a divergence — the "
            f"reference fold is not mirroring the writer: "
            f"{r['divergent_points']}")
        assert "tags" not in {
            f for d in r["divergent_points"] for f in d["fields"]
        }, r


def test_an_identifier_alias_is_not_a_search_keys_divergence(proj, tmp_path):
    """#10203 review round 6 (measured P0): the DERIVED alias is not compared.

    The shared Point writer (``_upsert_point_props``) appends a derived alias to
    ``search_keys`` (``inv20240091`` for content carrying ``INV-2024-0091``).
    That value is a PURE function of the point's own ``content``/``search_keys``
    and is never journalled, so it is not independent evidence: the checker
    strips it from BOTH views (``strip_identifier_aliases``).

    The first shape of this change derived it on the JOURNAL side only, which is
    a false red the moment a revision is involved: ``update_point`` /
    ``_revise_point`` write ``n.content`` and do NOT touch ``search_keys`` (the
    ruling writes the alias AT CAPTURE), so the reference view minted an alias
    of the NEW content that the node could never hold. Measured before the fix:
    ``ok=False``, ``divergence="content"``, ``fields=['search_keys']``, action
    "reconcile by replaying the journal" — which reproduced the same red.

    (1) Fails if the derivation reappears on either side (the create, or the
        content revision below, goes red) and fails if the alias stops reaching
        the node (the first assertion is a live-node check, not a self-check).
    (2) Reachable: an identifier-shaped create, then a content edit that
        INTRODUCES an identifier, then one that REMOVES it.
    """
    log_path = str(tmp_path / "ident.jsonl")
    _seed(proj, log_path, [_pt("p1", "deploy INV-2024-0091 failed")])

    # The alias is really on the node — otherwise the assertions below would pass
    # on a graph that never carried it, and the pin would be vacuous.
    rows = proj.g.query("MATCH (n:Point {id:'p1'}) RETURN n.search_keys")
    stored = rows.result_set[0][0] if rows.result_set else None
    assert stored and "inv20240091" in str(stored), stored

    r = check_consistency(log_path, proj)
    assert r["ok"] is True, (
        "a faithfully replayed identifier Point read as a divergence — an alias "
        f"is being compared: {r['divergent_points']}")
    assert r["divergence"] is None, r

    for revision in ({"new_content": "error ERR-4032 on deploy"},
                     {"new_content": "deploy is clean again"}):
        EventLog(log_path).append(
            {"type": "PointRevised", "id": "p1", **revision})
        proj.apply({"type": "PointRevised", "id": "p1", **revision})
        after = check_consistency(log_path, proj)
        assert after["ok"] is True, (
            f"the content revision {revision!r} read as a divergence — the "
            f"derived alias is being compared on one side only "
            f"(#10203 P0): {after['divergent_points']}")
        assert after["divergence"] is None, after


def test_a_missing_alias_is_not_a_divergence_but_a_replay_restores_it(proj, tmp_path):
    """The FALSE-PASS question, answered honestly: the alias is derived, so its
    ABSENCE is not evidence of an unfaithful graph.

    It cannot be: every independent fact about the point (``content``, the
    payload's own keys) is compared on its own, and the alias is a pure function
    of those. What USED to be reported here was a ``search_keys`` divergence
    whose action ("replay the journal") was the documented backfill — but the
    same reasoning that made it clearable made it WRONG: it reds on any graph
    whose content was edited after capture (see the sibling test), which is not
    a divergence at all. So the pin is now the outcome that matters: a
    pre-#8933 node compares CLEAN, and the existing rebuild/backfill path still
    re-derives the alias onto it.

    (1) Fails if a missing alias starts reporting a divergence again, or if the
        replay stops re-deriving the alias onto the node.
    (2) Reachable: a node written before #8933 carries no alias; the journal is
        the same create.
    """
    log_path = str(tmp_path / "legacy.jsonl")
    _seed(proj, log_path, [_pt("p1", "deploy INV-2024-0091 failed")])
    # A pre-#8933 graph: the journalled payload only, no derived alias.
    proj.g.query("MATCH (n:Point {id:'p1'}) REMOVE n.search_keys")

    r = check_consistency(log_path, proj)
    assert r["ok"] is True, (
        "a node missing a DERIVED alias read as a divergence — the alias is a "
        f"pure function of the compared content: {r['divergent_points']}")

    # ...and the documented backfill still works: a replay re-derives the alias.
    fresh = _proj(tmp_path, "replayed")
    try:
        for event in EventLog(log_path).read_all():
            fresh.apply(event)
        rows = fresh.g.query("MATCH (n:Point {id:'p1'}) RETURN n.search_keys")
        rederived = rows.result_set[0][0] if rows.result_set else None
        assert rederived and "inv20240091" in str(rederived), rederived
        after = check_consistency(log_path, fresh)
        assert after["ok"] is True, after
    finally:
        fresh.close()


def test_the_graph_fingerprint_is_alias_invariant(proj, tmp_path):
    """The BASELINE direction: ``db_hash`` must not depend on the derived alias.

    ``_graph_fingerprint`` feeds ``db_hash``, so a digest that DIFFERED between a
    pre-#8933 graph (no alias) and a backfilled one would move every stored
    baseline whose graph carries an identifier-shaped span: the first
    post-upgrade run would read a healthy graph as ``unrecorded-mutation`` and
    send the operator hunting an unjournalled writer that does not exist — the
    class ``_PROJECTION_STATE_FORMAT_HISTORY`` exists to prevent. Because the
    alias is stripped from the canonical view, the two states share ONE digest
    and the backfill owes no format bump.

    (1) Fails if the digest starts depending on the derived alias (the two
        digests diverge again).
    (2) Reachable: both graphs are legitimate states (aliased vs pre-#8933).
    """
    def dg(search_keys=None):
        props = {"id": "p1", "content": "deploy INV-2024-0091 failed",
                 "kind": "statement", "status": "live"}
        if search_keys is not None:
            props["search_keys"] = search_keys
        return _digest(_graph_fingerprint({("Point", "p1"): props}))

    assert dg("inv20240091") == dg(), (
        "the fingerprint depends on the derived alias, so adding it during a "
        "rebuild moves every stored baseline into `unrecorded-mutation`")
    # A NON-derived key still moves the digest: the strip is targeted, not a hole.
    assert dg("release") != dg(), (
        "stripping the alias also stripped a payload-owned key, so a real "
        "search_keys divergence would be invisible")


def test_the_checkers_verdict_does_not_depend_on_the_checkers_env(
        proj, tmp_path, monkeypatch):
    """#10203 review round 7 (F2, blocking): the alias strip must be
    UNCONDITIONAL — a verifier whose verdict is a function of the verifier's own
    environment is not a verifier.

    The strip derived through ``point_identifier_aliases``, which returns ``[]``
    whenever ``TORTOISE_IDENTIFIER_TOKENS`` is off (its WRITE-side gate). So a
    graph written with the shipped default ON, read by a checker whose process
    had the switch OFF, compared the node's ``"deploy inv20240091 failed"``
    against a journal reference that canonicalised to ``"deploy failed"``:
    ``divergence="content"`` on a FAITHFUL graph. ``_graph_fingerprint`` reads
    the same canonical view, so ``db_hash`` moved with the env too — a stored
    baseline then read back as ``unrecorded-mutation``, and moved back when the
    operator flipped the switch again.

    That matters because the switch exists to be flipped DURING A BISECT: an
    operator measuring a bad batch would get a checker that changes its answer
    about an unchanged journal+graph pair.

    (1) Fails on the pre-fix strip: under the OFF env the check reports
        ``ok=False`` / ``divergence="content"`` and a ``db_hash`` that differs
        from the ON run — both on an unmodified fixture.
    (2) Reachable: the point really carries the alias (asserted on the node
        first), and the env is the ONLY thing that differs between the runs.
    """
    from tortoise.env_truthy import env_flag

    log_path = str(tmp_path / "ident-env.jsonl")
    monkeypatch.setenv("TORTOISE_IDENTIFIER_TOKENS", "1")
    _seed(proj, log_path, [_pt("p1", "deploy INV-2024-0091 failed")])

    rows = proj.g.query("MATCH (n:Point {id:'p1'}) RETURN n.search_keys")
    stored = rows.result_set[0][0] if rows.result_set else None
    assert stored and "inv20240091" in str(stored), (
        f"the fixture must carry the derived alias, or this pin is vacuous: "
        f"{stored!r}")

    while_on = check_consistency(log_path, proj)
    assert while_on["ok"] is True, while_on

    monkeypatch.setenv("TORTOISE_IDENTIFIER_TOKENS", "0")
    assert env_flag("TORTOISE_IDENTIFIER_TOKENS", True) is False, (
        "the kill switch did not take effect, so the second read is not the "
        "OFF case this test is about")
    while_off = check_consistency(log_path, proj)
    assert while_off["ok"] is True, (
        "``check_consistency`` answered differently about an UNCHANGED "
        "journal+graph pair because the CHECKER's env changed — the derived "
        f"alias is being compared: {while_off['divergent_points']}")
    assert while_off["divergence"] is None, while_off
    assert while_off["db_hash"] == while_on["db_hash"], (
        "``db_hash`` moved with the checker's env, so a stored baseline reads "
        "back as `unrecorded-mutation` after an operator flips the bisect "
        f"switch: on={while_on['db_hash']} off={while_off['db_hash']}")


def test_a_CALLER_supplied_alias_is_not_a_divergence_after_a_content_edit(
        tmp_path, monkeypatch):
    """#10203 review (P1, blocking) — a token the CALLER supplied that happens to
    equal the alias its own content derives must not turn a faithful graph red
    when a content edit retracts it.

    The retraction itself is the write path's own rule and stays: a content edit
    recomputes ``search_keys``, and its base is the node's value MINUS the
    aliases its PREVIOUS content derived (an edit that drops an identifier must
    stop matching the old code — ``revise_identifier_aliases``). The journal
    records no derived value, so the RECORD keeps the create payload's keys. When
    the caller supplied the alias ITSELF the two halves then disagreed on a token
    that was invisible to the comparison while it was derivable and DECISIVE the
    moment it went stale.

    Measured before the fix on exactly this shape: node ``release``, record view
    ``err4032 release``, ``ok=False``, ``fields=['search_keys']``, action
    "reconcile by replaying the journal" — an action that reproduces the same
    graph, because a replay runs the same retraction. That is the unclearable
    false red of #5048/#8006/#8317 on the one edge the current-content strip did
    not cover: ``strip_identifier_aliases`` canonicalised the alias of the
    view's CURRENT content, and nothing canonicalised the alias of the content it
    PREVIOUSLY held.

    (1) Fails on the pre-fix strip: the live check reports the divergence above
        (and the replay, checked below, reproduces it).
    (2) Reachable: the ordinary SDK create + content edit, with a real journal —
        and the node's post-edit value, the record's ownership of the caller's
        key and the absence of a journalled ``search_keys`` are all asserted
        FIRST, so the pin cannot pass on a graph that never carried the token.
    """
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_IDENTIFIER_TOKENS", "1")
    log_path = str(tmp_path / "caller-alias.jsonl")
    sdk = TortoiseSDK(os.path.join(str(tmp_path), "caller_alias.db"),
                      namespace=f"test_10203_p1_{uuid4().hex[:8]}",
                      event_log_path=log_path)
    try:
        pid = sdk._create_point(
            content="error ERR-4032 on deploy", kind="statement",
            search_keys="err4032 release")["id"]
        sdk._update_point(pid, content="deploy failed")
        graph = sdk._get_proj().g

        rows = graph.query(
            f"MATCH (n:Point {{id:'{pid}'}}) RETURN n.search_keys")
        node = rows.result_set[0][0] if rows.result_set else None
        assert node == "release", (
            "precondition: the edit no longer retracts the stale alias, so the "
            f"shape this pin is about is unreachable: {node!r}")

        events = EventLog(log_path).read_all()
        created = [e for e in events if e.get("type") == "PointAdded"]
        assert created and "err4032" in str(
            (created[0].get("point") or {}).get("search_keys") or ""), (
            "precondition: the RECORD must own the caller's key, or the two "
            f"halves cannot disagree about it: {created}")
        assert not any(e.get("search_keys") is not None
                       for e in events if e.get("type") == "PointRevised"), (
            "precondition: a derived value reached the record, which would "
            f"change what this pin is measuring: {events}")

        live = check_consistency(log_path, sdk._get_proj())
        assert live["ok"] is True, (
            "a FAITHFUL graph diverged on the caller-supplied alias its own "
            "content edit retracted (the alias of the PREVIOUS content is "
            f"being compared): {live['divergent_points']} "
            f"action={live.get('action')!r}")
        assert live["divergence"] is None, live

        # The verdict's OWN advice is "replay the journal" — so the repair must
        # clear it. It did not before the fix: the replay retracts the same
        # token, i.e. the advice reproduced the red for ever.
        replayed = FalkorProjection(
            os.path.join(str(tmp_path), "caller_alias_rp.db"),
            graph_name=f"test_10203_p1_rp_{uuid4().hex[:8]}")
        try:
            for event in events:
                replayed.apply(event)
            again = check_consistency(log_path, replayed)
            assert again["ok"] is True, (
                "the advised repair does not clear the divergence either — a "
                "replay reproduces exactly the graph that was reported: "
                f"{again['divergent_points']}")
        finally:
            replayed.close()
    finally:
        sdk.close()


def test_the_stale_alias_is_not_a_divergence_nor_a_rehash_across_a_gate_flip(
        tmp_path, monkeypatch):
    """#10203 review (P1), the OTHER half: whether the retracted alias is still
    on the node is a fact about the WRITER's gate, so it must move neither the
    verdict nor ``db_hash``.

    ``TORTOISE_IDENTIFIER_TOKENS`` is a process-level bisect lever, so an
    operator can flip it BETWEEN two writes of one point: with it ON the content
    edit retracts the stale alias, with it OFF the edit does not touch
    ``search_keys`` at all and the create's alias survives. Those two graphs come
    from ONE journal and both are faithful to it. A canonical form that kept the
    stale token reported the OFF graph as ``divergence="content"`` on
    ``search_keys`` against a reference that never held it, and a ``db_hash``
    that kept it would re-baseline (``unrecorded-mutation``) on the flip.

    (1) Fails before the fix on the OFF graph (the field divergence) and on the
        ``db_hash`` equality (the two graphs canonicalise differently).
    (2) Reachable: the SAME journal, replayed into two graphs — the token is
        really on one of them and really absent from the other, both asserted.
    """
    from tortoise.sdk import TortoiseSDK

    log_path = str(tmp_path / "gate-flip.jsonl")
    monkeypatch.setenv("TORTOISE_IDENTIFIER_TOKENS", "1")
    sdk = TortoiseSDK(os.path.join(str(tmp_path), "gate_flip.db"),
                      namespace=f"test_10203_flip_{uuid4().hex[:8]}",
                      event_log_path=log_path)
    try:
        pid = sdk._create_point(
            content="error ERR-4032 on deploy", kind="statement")["id"]
        # The edit runs with the lever OFF: the create's alias survives.
        monkeypatch.setenv("TORTOISE_IDENTIFIER_TOKENS", "0")
        sdk._update_point(pid, content="deploy failed")

        def keys(graph):
            rows = graph.query(
                f"MATCH (n:Point {{id:'{pid}'}}) RETURN n.search_keys")
            return rows.result_set[0][0] if rows.result_set else None

        kept = keys(sdk._get_proj().g)
        assert kept == "err4032", (
            "precondition: the OFF write must LEAVE the stale alias on the "
            f"node, or this pin is not about the gate at all: {kept!r}")

        off_run = check_consistency(log_path, sdk._get_proj())
        assert off_run["ok"] is True, (
            "a graph written with the bisect lever OFF diverged on the alias "
            f"the ON writer would have retracted: {off_run['divergent_points']}")

        # The SAME journal, replayed with the lever ON: the edit retracts it.
        monkeypatch.setenv("TORTOISE_IDENTIFIER_TOKENS", "1")
        events = EventLog(log_path).read_all()
        replayed = FalkorProjection(
            os.path.join(str(tmp_path), "gate_flip_rp.db"),
            graph_name=f"test_10203_flip_rp_{uuid4().hex[:8]}")
        try:
            for event in events:
                replayed.apply(event)
            retracted = keys(replayed.g)
            assert not retracted or "err4032" not in str(retracted).split(), (
                "precondition: the ON writer must RETRACT the stale alias, or "
                f"both graphs are the same state: {retracted!r}")
            on_run = check_consistency(log_path, replayed)
            assert on_run["ok"] is True, on_run["divergent_points"]
            assert on_run["db_hash"] == off_run["db_hash"], (
                "the stale alias moved ``db_hash``, so a stored baseline reads "
                "back as `unrecorded-mutation` when the operator flips the "
                f"bisect lever: on={on_run['db_hash']} off={off_run['db_hash']}")
        finally:
            replayed.close()
    finally:
        sdk.close()


def test_a_RECREATED_point_does_not_inherit_the_dead_incarnations_retraction(
        proj, tmp_path):
    """#10203 review round 2 (P2, measured) — the stale-alias set must not cross a
    hard delete.

    The retracted set is per point and the fold accumulates it across the whole
    ordered pass, so without a re-creation boundary a DEAD incarnation's
    retractions were applied to the live one — and since the strip removes the
    token from BOTH views, a real unjournalled write became invisible. That is
    the one direction this checker exists to catch, so the reset is load-bearing
    rather than tidiness.

    (1) Fails if the reset is dropped: the unjournalled `SET` below reads
        `ok=True` with no `search_keys` in the divergence, i.e. a genuine
        mutation is canonically erased. It does NOT fail for the earlier
        false-red reason (a pre-fix tree has no strip at all), so it is a
        REGRESSION guard on this fix's own mechanism, stated rather than
        implied.
    (2) Reachable: the re-creation is a journal fact (`EntityMutated op=delete`
        then a same-id `PointAdded`, the shape `journal_recreate_seqs` names),
        and the token is really on the node — asserted before the check.
    """
    log_path = str(tmp_path / "recreate.jsonl")
    log = _seed(proj, log_path, [
        _pt("p1", "error ERR-4032 on deploy",
            search_keys=["err4032", "release"]),
    ])
    revised = {"type": "PointRevised", "id": "p1",
               "new_content": "deploy failed"}
    log.append(revised)
    proj.apply(revised)
    for event in ({"type": "EntityMutated", "op": "delete", "id": "p1",
                   "label": "Point"},
                  _pt("p1", "deploy failed", search_keys=["release"])):
        log.append(event)
        proj.apply(event)

    rows = proj.g.query("MATCH (n:Point {id:'p1'}) RETURN n.search_keys")
    recreated = rows.result_set[0][0] if rows.result_set else None
    assert recreated == "release", (
        "precondition: the re-created incarnations starts from its own "
        f"record: {recreated!r}")

    # An UNJOURNALLED write re-adds the token the DEAD incarnation retracted.
    proj.g.query(
        "MATCH (n:Point {id:'p1'}) SET n.search_keys = 'release err4032'")
    after = check_consistency(log_path, proj)
    assert after["ok"] is False, (
        "a write that bypassed the journal was canonicalised away by a HARD "
        "DELETED incarnation's retracted-alias set")
    assert "search_keys" in {f for d in after["divergent_points"]
                             for f in d["fields"]}, after["divergent_points"]



def test_uncarried_list_is_empty_when_the_journal_has_no_such_field(proj, tmp_path):
    """The negative control for the test above: without the field, the report
    must be empty — otherwise ``uncarried_journal_fields`` is a constant.
    (1) Fails if it is non-empty. (2) The fixture has no such field row."""
    log_path = str(tmp_path / "notags.jsonl")
    _seed(proj, log_path, [_pt("p1", "plain")])
    r = check_consistency(log_path, proj)
    assert r["uncarried_journal_fields"] == []


# ── the embedding: compared when journalled, so an embedder swap is caught ─


def test_journalled_embedding_is_compared_and_a_changed_one_is_caught(proj, tmp_path):
    """The issue's *"catch the embedding divergence for free"* case.
    (1) The value is the mutated vector; the hash must notice it. (2)
    Reachable: the journal carries a store-width vector, and it is then
    rewritten in the graph with a different one of the same width."""
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "vec.jsonl")
    zero = [0.0] * width
    _seed(proj, log_path, [_pt("p1", "vec", embedding=zero)])

    clean = check_consistency(log_path, proj)
    assert clean["embedding_compared"] == 1, "a journalled vector must be compared"
    assert clean["ok"] is True

    proj.g.query(
        "MATCH (n:Point {id:'p1'}) SET n.embedding=vecf32($v)",
        {"v": [1.0] * width},
    )
    r = check_consistency(log_path, proj)
    assert r["ok"] is False and r["hash_match"] is False
    assert "embedding" in {f for d in r["divergent_points"] for f in d["fields"]}


# ── the baseline is a sidecar, not a graph node ───────────────────────────


def test_projection_state_is_a_sidecar_and_never_makes_a_graph_non_empty(
        proj, tmp_path):
    """The watermark/baseline must not be GRAPH data, or every node-counting
    surface (the DR dump's data-node count, ``migrate_db``, the recovery
    emptiness test) would need an exclusion the export skip-set
    (``hosted_api.py``) does not provide.
    (1) Fails if the state is a graph node (the emptied graph reads non-empty
    and recovery is refused), or if the sidecar is picked up as a second
    journal by ``recover_from_log`` (recovery refused as ambiguous).
    (2) Reachable: adopt (writes the sidecar), then delete every Point.
    """
    events_dir = tmp_path / "dr"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    _seed(proj, log_path, [_pt("p1", "a"), _pt("p2", "b")])
    check_consistency(log_path, proj)  # adopts -> writes the sidecar

    # The state is a file NEXT TO the journal, and it is not a `.jsonl`.
    assert os.path.exists(log_path + ".projection-state.json")
    assert read_projection_state(log_path)[0] is not None

    # Wipe every node: the graph is empty, and the sidecar does not change that.
    proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    rows = proj.g.query("MATCH (n) RETURN count(n)").result_set
    assert rows[0][0] == 0

    result = recover_from_log(str(events_dir), proj)
    assert result["recovered"] is True, result
    assert result["db_points"] == 2, result


# ── writer defaults: the fail-open that hid the issue's own example ───────


def test_writer_default_is_not_a_divergence_but_a_non_default_is(proj, tmp_path):
    """``content``/``status`` are set UNCONDITIONALLY by the writer, so a
    journal that omits them still expects the DEFAULT — and any other value is
    the graph holding something the journal never authored.
    (1) Fails in both directions: a false positive if the faithful default is
    reported, a false NEGATIVE (fail-open) if the tampered one is not.
    (2) Reachable: ``_pt`` always carries both keys, so drop them from the
    payload, then tamper the graph's ``content`` only.
    """
    assert {"content", "status"} == set(_WRITER_DEFAULTS), _WRITER_DEFAULTS
    log_path = str(tmp_path / "defaults.jsonl")
    bare = _pt("p1", "ignored")
    bare["point"].pop("content")
    bare["point"].pop("status")
    _seed(proj, log_path, [bare])

    # A faithful replay put the writer's defaults there -> NO divergence.
    clean = check_consistency(log_path, proj)
    assert clean["ok"] is True, clean["divergent_points"]
    assert clean["divergence"] is None

    # The graph now holds a value the journal never authored. With the journal
    # still omitting the key, this is exactly the fail-open the count check had.
    proj.g.query("MATCH (n:Point {id:'p1'}) SET n.content='never authored'")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False, "a non-default graph value must never pass"
    assert "content" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_created_at_is_a_declared_undecidable_key(proj, tmp_path):
    """`createdAt` is a writer default whose value is NOT deterministic
    (`coalesce($ca, n.createdAt, $now)`), so a journal that omits it cannot state
    an expectation — the graph's value must be skipped, and the skip REPORTED.
    (1) Fails as a false positive when the journal omits `createdAt` (the graph
    then holds the `$now` fallback); fails as an invisible bound if the skip is
    not reported.
    (2) Reachable: a payload with no `createdAt` key at all.
    """
    assert frozenset({"createdAt", "expiredAt"}) == _GRAPH_DEFAULTED_PROPS
    log_path = str(tmp_path / "ca.jsonl")
    pt = _pt("c1", "a")
    pt["point"].pop("createdAt")
    _seed(proj, log_path, [pt])
    # The graph holds the writer's wall-clock fallback, which the journal cannot
    # state -> healthy, and the declared bound is visible.
    clean = check_consistency(log_path, proj)
    assert clean["ok"] is True, clean["divergent_points"]
    assert "createdAt" in clean["excluded_fields"], clean["excluded_fields"]

    # ...and when the journal DOES carry it, it is compared like anything else.
    # The SAME projection — and therefore a journal that describes the SAME
    # graph: the embedded lane keeps one store per process, so a second
    # projection would still see `c1`, and the count mismatch alone would
    # satisfy `ok is False` without pinning the `createdAt` comparison.
    log_path2 = str(tmp_path / "ca2.jsonl")
    c1_no_ca = _pt("c1", "a")
    c1_no_ca["point"].pop("createdAt")
    _seed(proj, log_path2, [c1_no_ca, _pt("c2", "a")])
    clean2 = check_consistency(log_path2, proj)
    assert clean2["ok"] is True, clean2["divergent_points"]
    proj.g.query("MATCH (n:Point {id:'c2'}) "
                 "SET n.createdAt='1999-01-01T00:00:00Z'")
    r = check_consistency(log_path2, proj)
    assert r["log_points"] == r["db_points"], r
    assert r["ok"] is False
    assert "createdAt" in {f for d in r["divergent_points"]
                           for f in d["fields"]}


# ── the graph-only baseline covers the embedding ──────────────────────────


def test_embedding_only_tamper_moves_the_baseline(proj, tmp_path):
    """A graph whose ONLY change is a rewritten vector must still be caught: the
    recorded baseline (``db_hash``) includes the embedding even though the
    field-aware verdict compares it conditionally.
    (1) The value is the mutated vector; if ``db_hash`` excluded the embedding
    this would be reported as healthy.
    (2) Reachable: a store-width vector written in-graph with no journal record.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "vecbase.jsonl")
    _seed(proj, log_path, [_pt("p1", "a", embedding=[0.0] * width)])
    clean = check_consistency(log_path, proj)
    assert clean["ok"] is True

    proj.g.query(
        "MATCH (n:Point {id:'p1'}) SET n.embedding=vecf32($v)",
        {"v": [0.5] * width},
    )
    r = check_consistency(log_path, proj)
    assert r["delta"] == 0
    assert r["ok"] is False
    assert r["db_hash"] != clean["db_hash"], "the baseline must move"
    assert r["divergence"] == "unrecorded-mutation", r


def test_float32_rounding_makes_a_faithful_replay_compare_equal(proj, tmp_path):
    """The journal carries the encoder's float64 while the node stores
    ``vecf32`` — so an exact comparison of a FAITHFUL replay fails on mantissa
    bits. (1) Fails with a false positive if the two sides are not compared at
    the stored width. (2) Reachable: a value that is not representable in
    float32 (0.1) is what makes the difference.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "f32.jsonl")
    vec = [0.1] * width
    _seed(proj, log_path, [_pt("p1", "a", embedding=vec)])
    r = check_consistency(log_path, proj)
    assert r["embedding_compared"] == 1
    assert r["ok"] is True, r["divergent_points"]


# ── the count itself must not fail open ───────────────────────────────────


def test_duplicate_ids_do_not_collapse_the_node_count(proj, tmp_path):
    """``db_points`` must come from the GRAPH's count, not from
    ``len(by_id)``: two nodes sharing an id collapse in the dict, so a
    dict-derived count would report the same size and pass.
    (1) The values are the duplicate node and the resulting ``delta``; a
    dict-derived count reads 1 and reports ``delta == 0``.
    (2) Reachable: a raw Cypher duplicate of an existing id.
    """
    log_path = str(tmp_path / "dup.jsonl")
    _seed(proj, log_path, [_pt("p1", "a")])
    check_consistency(log_path, proj)

    proj.g.query("CREATE (:Point {id:'p1', content:'duplicate id'})")
    r = check_consistency(log_path, proj)
    assert r["log_points"] == 1
    assert r["db_points"] == 2, "a collapsed dict read would say 1"
    assert r["delta"] == -1
    assert r["ok"] is False


# ── the state file is untrusted input ─────────────────────────────────────


def test_unreadable_baseline_is_reported_not_treated_as_divergence(
        proj, tmp_path):
    """A baseline that exists but cannot be parsed is neither 'never baselined'
    nor a divergence — and it must NOT be silently overwritten (that would
    destroy the only record of the prior graph and adopt on the next run).
    (1) The values are a non-JSON sidecar and a wrong ``format_version``.
    (2) Reachable: the file is written directly, as a corrupt disk would.
    """
    log_path = str(tmp_path / "corrupt.jsonl")
    _seed(proj, log_path, [_pt("p1", "a")])
    check_consistency(log_path, proj)
    sidecar = log_path + ".projection-state.json"

    with open(sidecar, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, "an unreadable baseline is not a divergence"
    assert r["state_error"], r
    assert r["state_recorded"] is False, "never overwrite what we cannot read"

    with open(sidecar, "w", encoding="utf-8") as fh:
        fh.write('{"format_version": 99, "last_applied_seq": 1, '
                 '"projection_hash_sha256": "' + "0" * 64 + '"}')
    r2 = check_consistency(log_path, proj)
    assert r2["state_error"] and "format" in r2["state_error"], r2
    assert r2["state_recorded"] is False

    # #8268/#7936 review: a BOOLEAN or FLOAT `format_version` is MALFORMED, not
    # a known predecessor. `_PROJECTION_STATE_SUPERSEDED_FORMATS` is a frozenset
    # of ints and `in` binds by `==`/`hash`, so `True in frozenset({1})` and
    # `1.0 in frozenset({1})` are both True: without a strict-int gate the
    # sidecar is read as a predecessor and MIGRATED (re-baselined and
    # OVERWRITTEN), the exact opposite of "never overwrite what we cannot read".
    # Written as RAW JSON, not via `_state_json`: `fmt=True` would render the
    # capital `True`, which `json.load` refuses for an unrelated reason (the
    # case would then pass vacuously).
    for raw in (
        '{"format_version": true, "last_applied_seq": 1, '
        '"projection_hash_sha256": "' + "0" * 64 + '"}',
        '{"format_version": 1.0, "last_applied_seq": 1, '
        '"projection_hash_sha256": "' + "0" * 64 + '"}',
    ):
        with open(sidecar, "w", encoding="utf-8") as fh:
            fh.write(raw)
        r3 = check_consistency(log_path, proj)
        assert r3["state_error"], (raw, r3)
        assert r3["state_recorded"] is False, (raw, r3)
        assert r3["state_superseded_format"] is None, (raw, r3)
        with open(sidecar, encoding="utf-8") as fh:
            assert fh.read() == raw, (
                "a malformed sidecar was overwritten instead of refused: "
                + raw)


def test_record_state_false_is_read_only(proj, tmp_path):
    """``record_state=False`` must not write a baseline — a caller running the
    check against a store it must not touch (a read replica, a probe) depends
    on it. (1) Fails if the sidecar appears. (2) Reachable: the flag.
    """
    log_path = str(tmp_path / "readonly.jsonl")
    _seed(proj, log_path, [_pt("p1", "a")])
    r = check_consistency(log_path, proj, record_state=False)
    assert r["ok"] is True
    assert r["state_recorded"] is False
    assert not os.path.exists(log_path + ".projection-state.json")


# ── a real producer's shape must not be a false positive ──────────────────


def test_real_producer_payload_shape_is_healthy(proj, tmp_path):
    """The exclusions must be narrow enough that a point with a REAL nested
    payload (``provenance``, an ``operator``, a journalled vector) replays
    clean — a check that fires on every faithful write is a false-positive
    generator, and every exclusion that prevents that is a blind spot. Both
    producer shapes are exercised, because they take different writer branches.
    (1) Fails if any declared translation is wrong (nested
    ``provenance.source_id``/``operator.op_type``/``is_operator``) or if a
    declared writer carve-out is misread as a divergence.
    (2) Reachable: the two payload shapes the SDK/live path actually emits.
    """
    width = proj.required_embedding_dim
    log_path = str(tmp_path / "real.jsonl")

    plain = _pt("plain", "a plain point")
    plain["point"]["provenance"] = {"speaker": "daniel", "source_id": "src-1"}
    # A falsy write-form flag leaves the node property ABSENT while the journal
    # carries an explicit `false` (#5004 round-3) — a declared asymmetry that
    # must not read as a dropped field.
    plain["point"]["embedding_verbatim"] = False
    op_pt = _pt("op", "an operator point")
    op_pt["point"].update({
        "provenance": {"speaker": "daniel", "source_id": "src-2"},
        "operator": {"op_type": "IMPL"},
    })
    if width:
        plain["point"]["embedding"] = [0.25] * width
        # The writer's operator branch refuses the journalled vector outright
        # (`if not op and journalled is not None`): an operator point carries no
        # content, so a stored vector would be unqueryable. That is why the
        # embedding is compared presence-conditionally — a journal-only vector
        # is a declared carve-out, NOT a dropped field.
        op_pt["point"]["embedding"] = [0.25] * width
    _seed(proj, log_path, [plain, op_pt])

    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert r["divergence"] is None
    assert "embedding" not in r["uncarried_journal_fields"]
    if width:
        assert r["embedding_compared"] == 1, "only the plain point stores one"


def test_speaker_is_compared_when_both_sides_carry_it(proj, tmp_path):
    """``speaker`` is representation-dependent: ``fold`` mirrors
    ``provenance.speaker`` while the writer carries it only when the payload
    did. So it is skipped when only ONE side has it — but a value difference
    between two sides that BOTH carry it is a real divergence and must be
    caught. (1) Fails in both directions (a false positive on the mirror-only
    shape, a false negative when both sides carry it). (2) Reachable: the
    payload carries a top-level ``speaker`` and the graph is then tampered.
    """
    log_path = str(tmp_path / "speaker.jsonl")
    pt = _pt("p1", "a")
    pt["point"]["provenance"] = {"speaker": "daniel", "source_id": "s1"}
    _seed(proj, log_path, [pt])
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'p1'}) SET n.speaker='someone else'")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert "speaker" in {f for d in r["divergent_points"] for f in d["fields"]}


# ── the reference must be the WRITER's replay, not a narrower model of it ──


def test_promotion_events_are_folded_like_the_writer(proj, tmp_path):
    """`fold` (the in-memory point index) has no arm for PointPromoted /
    OperatorPromoted — a documented scope gap — while the GRAPH writer applies
    both. Using `fold` alone reports a healthy graph as diverged on the
    product's core draft→live path.
    (1) Fails if the promotion is not applied to the journal side: with plain
    `fold` this fixture reports `promotedAt`/`reviewed`/`status`.
    (2) Reachable: the two-event shape `sdk.promote_point` emits.
    """
    log_path = str(tmp_path / "promo.jsonl")
    _seed(proj, log_path, [
        _pt("p1", "draft body", status="draft"),
        {"type": "PointPromoted",
         "point": {"id": "p1", "content": "draft body", "status": "live",
                   "reviewed": True, "promotedAt": "2026-02-02T00:00:00Z"}},
    ])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert r["divergence"] is None


def test_operator_promotion_only_journal_is_healthy(proj, tmp_path):
    """The capture path where `OperatorPromoted` is the operator's ONLY durable
    record — the graph is built by that same event, so the journal side must be
    too. (1) Fails if the promotion snapshot is not folded (the id then reads as
    a graph-only ghost). (2) Reachable: an OperatorPromoted with no PointAdded.
    """
    log_path = str(tmp_path / "oppromo.jsonl")
    _seed(proj, log_path, [
        {"type": "OperatorPromoted",
         "point": {"id": "op1", "is_operator": True, "op_type": "IMPL",
                   "status": "live", "createdAt": "2026-01-01T00:00:00Z"}},
    ])
    r = check_consistency(log_path, proj)
    assert r["log_points"] == r["db_points"] == 1, r
    assert r["ok"] is True, r["divergent_points"]


def test_operator_content_is_journal_only_by_design(proj, tmp_path):
    """#548: an operator node stores NO `content`/`pointKind`; the journal SEAM
    synthesizes both because the replay writer sets them unconditionally. So on
    an operator they are journal-only BY DESIGN and must not read as a dropped
    field — on any journal, live-built or replay-built.
    (1) Fails (false positive) if the operator carve-out is removed.
    (2) Reachable: the payload the seam emits, on a node with the keys removed.
    """
    log_path = str(tmp_path / "oppt.jsonl")
    pt = _pt("op1", "IMPL(a, b)")
    # Exercise the nested producer shape. The flat form is covered below.
    pt["point"]["operator"] = {"op_type": "IMPL"}
    _seed(proj, log_path, [pt])
    assert check_consistency(log_path, proj)["ok"] is True

    # The LIVE shape: the node never had content/pointKind (#548).
    proj.g.query("MATCH (n:Point {id:'op1'}) REMOVE n.content, n.pointKind")
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert r["divergence"] is None


def test_flat_operator_snapshot_detects_conversion_to_claim(proj, tmp_path):
    """#17200 preserves flat operator identity. Reproduce #2256 explicitly.
    (1) Fails if replay loses identity or the checker misses a later conversion.
    (2) Keep the journal intact and corrupt only the projected operator flag.
    """
    log_path = str(tmp_path / "flatop.jsonl")
    pt = _pt("op1", "IMPL(a, b)")
    pt["point"]["is_operator"] = True
    pt["point"]["op_type"] = "IMPL"
    _seed(proj, log_path, [pt])
    assert proj.g.ro_query(
        "MATCH (n:Point {id:'op1'}) RETURN n.is_operator, n.op_type"
    ).result_set == [[True, "IMPL"]]
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'op1'}) SET n.is_operator=false")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    named = {d["id"]: d["fields"] for d in r["divergent_points"]}
    assert "is_operator" in named["op1"], r["divergent_points"]


def test_journal_side_null_is_absence_not_a_value(proj, tmp_path):
    """The writer cannot persist a null property (`coalesce(...)` for the fixed
    clauses, an explicit `v is None` skip in `_persist_extra_props`), so a
    journal-side `None` means ABSENT — not "the graph is missing a value".
    (1) Fails if a null is compared as a value (`authoredBy`/`validTo`/
    `confidence` all become false-positive fields).
    (2) Reachable: the raw-payload producer (`EventAPI.add_point(**fields)`),
    which journals the caller's dict verbatim.
    """
    log_path = str(tmp_path / "nulls.jsonl")
    pt = _pt("n1", "a")
    pt["point"].update({"confidence": None, "validTo": None, "authoredBy": None})
    _seed(proj, log_path, [pt])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]


def test_float_round_trip_is_not_a_divergence(proj, tmp_path):
    """The store does not round-trip a float bit-exactly (measured on the docker
    lane: 0.8214927174495666 reads back ...567), so a bit-equal comparison makes
    every float prop a false positive.
    (1) The value is `0.8214927174495666` — chosen because it is NOT one the
    store returns unchanged; with exact comparison this fixture diverges.
    (2) Reachable: `confidence`, which every producer writes.
    """
    log_path = str(tmp_path / "float.jsonl")
    value = 0.8214927174495666
    _seed(proj, log_path, [_pt("f1", "a", confidence=value)])
    read_back = proj.g.query(
        "MATCH (n:Point {id:'f1'}) RETURN n.confidence").result_set[0][0]
    assert read_back != value, "fixture must exercise a lossy round-trip"
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]


def test_ep_owned_props_are_excluded_and_reported(proj, tmp_path):
    """EP-owned runtime state (`ep_dirty`, `ep_alpha`, …) is written live by
    ep.py/dream.py with NO journal record, so the journal can never state its
    value. It must be excluded — and NAMED, so the un-modelled surface is
    visible on a green run.
    (1) Fails as a false positive if they are compared; fails as an invisible
    blind spot if `excluded_fields` does not list them.
    (2) Reachable: the two Cypher writes the EP paths perform.
    """
    log_path = str(tmp_path / "ep.jsonl")
    _seed(proj, log_path, [_pt("e1", "a")])
    check_consistency(log_path, proj)

    proj.g.query("MATCH (n:Point {id:'e1'}) SET n.ep_dirty=true, "
                 "n.ep_dirty_at='2026-03-03T00:00:00Z', n.ep_alpha=1.5")
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert {"ep_dirty", "ep_dirty_at", "ep_alpha"} <= set(r["excluded_fields"]), r


def test_a_journalled_vector_the_graph_lost_is_a_divergence(proj, tmp_path):
    """The embedding comparison is DIRECTION-SENSITIVE: a graph-only vector is
    faithful (the pre-#5004 recompute path for a strip-era journal), but a
    JOURNAL-only vector is a refusals-only case. This is the exact hole the
    presence-conditional comparison left: the graph loses a vector the journal
    recorded, at the store's own width, on a plain point — a divergence.
    (1) Fails if a one-sided vector is skipped in both directions.
    (2) Reachable: `REMOVE n.embedding` on a journalled vector.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "embgone.jsonl")
    _seed(proj, log_path, [_pt("v1", "a", embedding=[0.25] * width)])
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'v1'}) REMOVE n.embedding")
    r = check_consistency(log_path, proj)
    assert r["delta"] == 0, "the size check cannot see this"
    assert r["ok"] is False
    assert "embedding" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_a_declared_vector_refusal_is_not_a_divergence(proj, tmp_path):
    """The other direction of the same rule: the writer DECLARES a refusal for
    an operator point (#5004, no content to rank), so a journal-only vector there
    is reported as a declared bound, not a divergence.
    (1) Fails if the refusal is treated as a lost field.
    (2) Reachable: an operator whose payload carries a vector.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "opvec.jsonl")
    pt = _pt("op1", "IMPL(a)")
    pt["point"]["operator"] = {"op_type": "IMPL"}
    pt["point"]["embedding"] = [0.25] * width
    _seed(proj, log_path, [pt])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert "embedding" in r["one_sided_fields"], r


def test_the_baseline_catches_a_skipped_field_the_comparison_tolerates(
        proj, tmp_path):
    """The baseline's load-bearing case: a field the comparison DECLARES it
    cannot decide. A journal with no `embedding` key is the pre-#5004
    strip-era shape, for which the writer RECOMPUTES a vector — so the graph
    legitimately holds one, and the comparison tolerates a graph-only vector.
    A later rewrite of that vector with no journal advance is therefore visible
    ONLY to the graph-only fingerprint.
    (1) Fails if `graph_moved and not journal_moved` is not part of `ok`
    (`hash_match` stays True here by design).
    (2) Reachable: a payload with no `embedding` key, then an in-place rewrite.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "baseline.jsonl")
    pt = _pt("b1", "a")
    assert "embedding" not in pt["point"]
    _seed(proj, log_path, [pt])
    clean = check_consistency(log_path, proj)
    assert clean["ok"] is True, clean["divergent_points"]
    assert clean["state_recorded"] is True
    assert clean["embedding_compared"] == 0, "the journal states no vector"

    proj.g.query("MATCH (n:Point {id:'b1'}) SET n.embedding=vecf32($v)",
                 {"v": [0.5] * width})
    r = check_consistency(log_path, proj)
    assert r["hash_match"] is True, "the comparison tolerates a graph-only vector"
    assert r["ok"] is False, "the graph moved and the journal did not"
    assert r["divergence"] == "unrecorded-mutation", r
    assert r["state_recorded"] is False, "a bad graph is never re-baselined"


def test_uncarried_is_per_point_not_per_key(proj, tmp_path):
    """A list-valued key on ONE point must not suppress the comparison of a
    same-named scalar on ANOTHER — the first draft reduced the skip to a global
    key set, which made one point's list a fleet-wide blind spot.
    (1) Fails if the scalar's tamper is not reported.
    (2) Reachable: two points sharing a key name with different value shapes.
    """
    log_path = str(tmp_path / "perpoint.jsonl")
    _seed(proj, log_path, [
        _pt("a", "one", custom_extra=["x"]),
        _pt("b", "two", custom_extra="scalar"),
    ])
    proj.g.query("MATCH (n:Point {id:'b'}) SET n.custom_extra='TAMPERED'")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    named = {d["id"]: d["fields"] for d in r["divergent_points"]}
    assert "custom_extra" in named.get("b", []), r["divergent_points"]


def test_a_flattened_list_search_keys_is_compared_not_uncarried(proj, tmp_path):
    """#8006: `search_keys` is journalled as E3's `list[str]` and STORED as the
    graph's space-joined string. So it is not an uncarried loss — the pre-#8006
    classification said "the projection cannot hold this" because the list
    policy dropped it, which after the fix is false on both halves.

    (1) Fails if the faithful replay is reported diverged, or if the key is
    still listed as an uncarried coverage gap (the check must not claim a value
    is unheld when the writer carries it).
    (2) Reachable: a `PointAdded` whose payload carries the E3 list spelling.
    """
    log_path = str(tmp_path / "flat_sk.jsonl")
    _seed(proj, log_path, [_pt("p1", "a", search_keys=["alpha", "beta"])])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert "search_keys" not in r["uncarried_journal_fields"], r
    assert "search_keys" not in r.get("one_sided_fields", {})


def test_a_journalled_list_search_keys_the_graph_lost_is_a_divergence(
        proj, tmp_path):
    """#8006: the coverage the stale `uncarried` classification did NOT have.
    While a list-valued `search_keys` was excluded from the comparison, a graph
    that lost the value entirely was invisible to this check — exactly the
    regression class the issue reports on the EventAPI door.

    (1) The value that makes this fail is the cleared `n.search_keys`.
    (2) Reachable: raw Cypher (nothing else writes the node without the
    journal), which is the same shape as the pre-fix live drop.
    """
    log_path = str(tmp_path / "lost_sk.jsonl")
    _seed(proj, log_path, [_pt("p1", "a", search_keys=["alpha", "beta"])])
    proj.g.query("MATCH (n:Point {id:'p1'}) REMOVE n.search_keys")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    named = {d["id"]: d["fields"] for d in r["divergent_points"]}
    assert "search_keys" in named.get("p1", []), r["divergent_points"]


def test_a_legacy_array_search_keys_is_not_a_divergence(proj, tmp_path):
    """#8006: the comparison is over the writer's CANONICAL form, on both
    sides. A graph that still holds the legacy ARRAY (#5444's fixup-owed state)
    carries the same content as the flattened string, so it must not be
    reported as a content divergence — the array state has its own detector
    (`_array_valued_fts_prop_exists`), and a repair of it must not read as an
    unrecorded mutation of this check's baseline.

    (1) Fails if the legacy array is reported diverged.
    (2) Reachable: the pre-R2 shape, written here with raw Cypher.
    """
    log_path = str(tmp_path / "legacy_sk.jsonl")
    _seed(proj, log_path, [_pt("p1", "a", search_keys=["alpha", "beta"])])
    proj.g.query("MATCH (n:Point {id:'p1'}) SET n.search_keys = $v",
                 params={"v": ["alpha", "beta"]})
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]


def test_map_valued_prop_is_reported_as_uncarried_not_diverged(proj, tmp_path):
    """FalkorDB rejects a map as a node property (`_is_persistable_prop_value`),
    so the writer filters it — the projection PROVABLY cannot hold it, and a
    divergence there could never be repaired by a replay. Report the loss.
    (1) Fails if it is reported as a divergence (unrepairable red) or hidden.
    (2) Reachable: `EventAPI.add_point(..., meta={...})`.
    """
    log_path = str(tmp_path / "map.jsonl")
    _seed(proj, log_path, [_pt("m1", "a", meta={"nested": {"a": 1}})])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert "meta" in r["uncarried_journal_fields"], r


def test_one_sided_parity_field_is_reported_not_flagged(proj, tmp_path):
    """`fold` mirrors `provenance.speaker` while the writer carries it only when
    the payload did — so a one-sided `speaker` is an asymmetry, not content the
    journal authored. It must be REPORTED (not silently dropped) and must not
    fail the run. (1) Fails if it is flagged (false positive) or invisible.
    (2) Reachable: the ordinary nested-provenance payload.
    """
    log_path = str(tmp_path / "onesided.jsonl")
    pt = _pt("p1", "a")
    pt["point"]["provenance"] = {"speaker": "daniel", "source_id": "s1"}
    _seed(proj, log_path, [pt])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert "speaker" in r["one_sided_fields"], r
    # Reported, and NOT flagged on the point: a one-sided presence is an
    # asymmetry, so it must not appear among any point's divergent fields.
    assert not r["divergent_points"], r["divergent_points"]
    assert r["one_sided_fields"]["speaker"], r["one_sided_fields"]


def test_adopted_is_true_for_a_read_only_first_run(proj, tmp_path):
    """Adoption is a property of the RUN, not of the permission to write the
    baseline: a read-only probe of a pre-existing graph is still its first
    healthy sighting. (1) Fails if `adopted` is computed inside the
    `record_state` guard. (2) Reachable: `record_state=False`.
    """
    log_path = str(tmp_path / "adoptro.jsonl")
    _seed(proj, log_path, [_pt("p1", "a")])
    r = check_consistency(log_path, proj, record_state=False)
    assert r["ok"] is True
    assert r["adopted"] is True
    assert r["state_recorded"] is False
    assert not os.path.exists(log_path + ".projection-state.json")


# ── the terminalizing lifecycle events (the writer's repair path folds them) ──


@pytest.mark.parametrize("terminal", [
    {"type": "PointRetracted", "id": "x"},
    {"type": "PointSuperseded", "id": "x", "new_id": "y",
     "valid_to": "2026-02-01T00:00:00Z", "expired_at": "2026-02-01T00:00:00Z"},
    {"type": "PointInvalidated", "id": "x",
     "valid_to": "2026-02-01T00:00:00Z", "expired_at": "2026-02-01T00:00:00Z"},
])
def test_terminalizing_events_are_folded_like_the_writer(proj, tmp_path, terminal):
    """`fold` folds `PointRetracted` as a STATUS-ONLY write (no belief decay)
    and has no arm at all for the other four lifecycle types, while the
    writer's full-fidelity replay (`rebuild_all`) folds all four: status/validity
    stamps AND the `decay_clause` belief decay
    (`confidence=0.5`, `posterior_alpha/beta=1.0`). A reference built on `fold`
    alone reports the writer's OWN graph as diverged.
    (1) Fails if the terminalizer is not folded on the journal side: with plain
    `fold` this fixture reports `confidence` (retract) or
    `confidence`/`status`/`validTo` (supersede) / `validTo` (invalidate).
    (2) Reachable: the graph is produced by `rebuild_all` over the same events —
    it provably IS `replay(journal)`.
    """
    events_dir = tmp_path / terminal["type"]
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    _seed(proj, log_path, [_pt("x", "a", confidence=0.9), terminal])

    # Rebuild from the journal with the writer's own repair path: the graph is
    # then `replay(journal)` by construction, so a red verdict is the check's bug.
    proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj.rebuild_all(str(events_dir), confirm_destructive=True)

    r = check_consistency(log_path, proj)
    assert r["ok"] is True, (terminal["type"], r["divergent_points"])


def test_a_tamper_of_the_restored_validity_fields_is_caught(proj, tmp_path):
    """`outdated`/`expiredAt` ARE restored from the journal by the
    PointInvalidated fold, so they must be COMPARED — excluding them on the
    strength of `_POINT_DENY` (whose question is about the passthrough, not about
    journal-derivability) would be a blind spot with a false reason.
    (1) Fails if the tamper is invisible. (2) Reachable: replay + in-place SET.
    """
    events_dir = tmp_path / "inv"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    _seed(proj, log_path, [
        _pt("x", "a"),
        {"type": "PointInvalidated", "id": "x",
         "valid_to": "2026-02-01T00:00:00Z",
         "expired_at": "2026-02-01T00:00:00Z"},
    ])
    proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj.rebuild_all(str(events_dir), confirm_destructive=True)
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'x'}) SET n.outdated=false, "
                 "n.expiredAt='1999-01-01T00:00:00Z'")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    named = {f for d in r["divergent_points"] for f in d["fields"]}
    assert {"outdated", "expiredAt"} <= named, r["divergent_points"]


def test_a_changed_confidence_record_is_compared(proj, tmp_path):
    """The belief half of a terminalizing write is folded from
    `ConfidenceChanged` (BELIEF_PROPS), so the belief props that record states
    are journal-derivable and must be compared — unlike the EP-only runtime keys
    (`ep_alpha`, `c_cal`) that no record states.
    (1) Fails if the whole `_POINT_DENY` list is excluded wholesale.
    (2) Reachable: the ConfidenceChanged payload the SDK emits.
    """
    log_path = str(tmp_path / "belief.jsonl")
    _seed(proj, log_path, [
        _pt("x", "a", confidence=0.5),
        {"type": "ConfidenceChanged", "id": "x", "confidence": 0.8,
         "posterior_alpha": 2.0, "posterior_beta": 1.0},
    ])
    assert check_consistency(log_path, proj)["ok"] is True, "faithful write"

    proj.g.query("MATCH (n:Point {id:'x'}) SET n.posterior_alpha=99.0")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert "posterior_alpha" in {f for d in r["divergent_points"]
                                for f in d["fields"]}


def test_envelope_and_edge_carrier_keys_are_not_phantom_fields(proj, tmp_path):
    """A real producer (`EventAPI.add_point(**fields)`) puts `_META_KEYS` on the
    payload — envelope metadata (`created_at`, `version`) and edge carriers
    (`aboutSubject`, `contains_session`, `ownedBy`). `_persist_extra_props` drops
    them, so comparing them would report a missing graph property on every such
    write. (1) Fails if they are compared. (2) Reachable: the producer's own
    payload shape.
    """
    log_path = str(tmp_path / "meta.jsonl")
    events = []
    for k, v in [("created_at", "2026-01-01T00:00:00Z"),
                 ("aboutSubject", "s1"),
                 ("contains_session", "cs1"),
                 ("ownedBy", "o1")]:
        events.append(_pt(f"m_{k}", "a", **{k: v}))
    _seed(proj, log_path, events)
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]


def test_a_verbatim_vector_is_compared_raw(proj, tmp_path):
    """A caller-owned vector is stored RAW (`embedding_verbatim`), everything
    else narrowed to `vecf32`. Comparing both at f32 width would hide a verbatim
    vector that was narrowed — so the storage FORM the flag declares must be
    honoured. (1) Fails if the flag is ignored. (2) Reachable: a 0.1 component,
    which is not exactly representable in float32.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "verbatim.jsonl")
    vec = [0.1] * width
    _seed(proj, log_path, [_pt("v1", "a", embedding=vec, embedding_verbatim=True)])
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'v1'}) SET n.embedding=vecf32($v)",
                 {"v": vec})
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert "embedding" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_divergent_points_is_capped_but_counted(proj, tmp_path):
    """A wide divergence must not put one dict per id in the result (the failure
    the check exists to report is also its largest output), and the cap must not
    hide HOW MANY ids diverged.
    (1) Fails if the list is unbounded or the count is the capped length.
    (2) Reachable: 120 tampered points.
    """
    n = 120
    log_path = str(tmp_path / "many.jsonl")
    _seed(proj, log_path, [_pt(f"p{i}", f"c{i}") for i in range(n)])
    proj.g.query("MATCH (n:Point) SET n.content='TAMPERED'")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert len(r["divergent_points"]) <= 50, len(r["divergent_points"])
    assert r["divergent_point_count"] == n, r["divergent_point_count"]


# ── the writer's ORDERING rules for the lifecycle arms ────────────────────


@pytest.mark.parametrize("terminal", [
    {"type": "PointRetracted", "id": "x"},
    {"type": "PointSuperseded", "id": "x", "new_id": "y",
     "valid_to": "2026-02-01T00:00:00Z", "expired_at": "2026-02-01T00:00:00Z"},
    {"type": "PointInvalidated", "id": "x",
     "valid_to": "2026-02-01T00:00:00Z", "expired_at": "2026-02-01T00:00:00Z"},
])
def test_a_belief_write_after_a_terminalizer_wins(proj, tmp_path, terminal):
    """A terminalizer's decay applies AT ITS OWN JOURNAL POSITION (#2884 A3) —
    the writer moved it out of the trailing sweep precisely because a post-hoc
    application clobbered every later belief writer. So a `PointRevised` after a
    retract/supersede/invalidate must WIN on the journal side too.
    (1) Fails if the lifecycle arms are applied after the whole fold: the
    journal side then reads `confidence=0.5` while the graph (and both guarded
    repairs) hold the later revision's value.
    (2) Reachable: the two-event shape `retract_point` + `update_point`.
    """
    events_dir = tmp_path / terminal["type"]
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    _seed(proj, log_path, [
        _pt("x", "a", confidence=0.9),
        terminal,
        {"type": "PointRevised", "id": "x", "new_content": "a2",
         "confidence": 0.8},
    ])
    proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj.rebuild_all(str(events_dir), confirm_destructive=True)

    r = check_consistency(log_path, proj)
    assert r["ok"] is True, (terminal["type"], r["divergent_points"])


def test_a_later_creation_replaces_a_terminalized_incarnation(proj, tmp_path):
    """The ordered pass: a `PointAdded` for an id that a terminalizer already
    tombstoned IS the writer's recreate — the new incarnation is live, and the
    old terminalizer must not be stamped onto it.
    (1) Fails if the lifecycle arms are applied post-hoc over the whole list (the
    entry is then `status='retracted'` with the decayed confidence).
    (2) Reachable by construction: the two-event shape `retract_point` then
    `create_point` on the same id.
    """
    from tortoise.consistency import _fold_journal
    events = [
        _pt("x", "old", confidence=0.9),
        {"type": "PointRetracted", "id": "x"},
        _pt("x", "new", confidence=0.7),
    ]
    entry = _fold_journal(events)["x"]
    assert entry["content"] == "new", entry
    assert entry["status"] == "live", entry
    assert entry["confidence"] == 0.7, entry


@pytest.mark.parametrize("bad_id", [["x"], {"a": 1}], ids=["list", "dict"])
@pytest.mark.parametrize("shape", ["flat", "spliced"], ids=["flat", "spliced"])
def test_a_non_string_id_degrades_instead_of_raising(bad_id, shape):
    """#5238 P3: a JSON-legal non-string `id` must degrade, not crash the fold.

    `_apply_one` guards every id lookup with `_writable_id` (#331 review r4),
    because `dict.get(unhashable)` raises `TypeError`. The #4208 vector-drop
    added a lookup OUTSIDE that guard, so a corrupt journal line took the
    whole durability diagnostic down: `tortoise check-consistency` printed
    `Error: unhashable type: 'list'` (exit 1) instead of a verdict — exactly
    when the journal is suspect and the check matters most. The pop's lookup
    now uses the same `_writable_id` guard.

    (1) Fails at the #5238 head: `TypeError` escapes for every parametrised
    shape. (2) Reachable by construction: a `PointRevised` carrying a list/dict
    `id`, both flat and spliced through a nested `point` dict (`_norm`).
    """
    from tortoise.consistency import _fold_journal
    ev = {"type": "PointRevised", "new_content": "y"}
    if shape == "flat":
        ev["id"] = bad_id
    else:
        ev["point"] = {"id": bad_id}
    assert _fold_journal([ev]) == {}


def test_a_supersede_without_new_id_is_a_no_op_like_the_writer(proj, tmp_path):
    """`_fold_point_superseded` starts `if not oid or not new_id: return 0`, so a
    PointSuperseded without `new_id` changes nothing on the graph. The journal
    side must not decay the point for it.
    (1) Fails if the arm is applied unconditionally (7 false-positive fields).
    (2) Reachable: a supersede event with no `new_id`.
    """
    events_dir = tmp_path / "noid"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    _seed(proj, log_path, [
        _pt("x", "a", confidence=0.9),
        {"type": "PointSuperseded", "id": "x",
         "valid_to": "2026-02-01T00:00:00Z"},
    ])
    proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj.rebuild_all(str(events_dir), confirm_destructive=True)
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]


def test_a_wrong_width_graph_vector_is_a_divergence(proj, tmp_path):
    """Both sides carrying a vector of DIFFERENT width is not a near-miss: the
    writer stores the journal's width, so the graph holds a vector the journal
    does not describe. Without this branch the case fell through every arm and
    was adopted green.
    (1) Fails if only the equal-width case is compared.
    (2) Reachable: a 384-wide journal vector against an 8-wide graph one.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "width.jsonl")
    _seed(proj, log_path, [_pt("v1", "a", embedding=[0.25] * width)])
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'v1'}) SET n.embedding=vecf32($v)",
                 {"v": [0.25] * 8})
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert "embedding" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_a_narrowed_verbatim_vector_is_caught_by_the_journal_flag(proj, tmp_path):
    """The storage FORM comes from the journal (`embedding_verbatim` rides the
    payload): a graph that narrows a caller-owned vector AND drops its own
    `embedding_verbatim` flag must still be caught, so the flag cannot be read
    from the side being judged.
    (1) Fails if the flag is read from the graph (the narrowing then compares
    f32-vs-f32 and reads equal). (2) Reachable: a 0.1 component + a nulled flag.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    log_path = str(tmp_path / "narrow.jsonl")
    vec = [0.1] * width
    _seed(proj, log_path, [_pt("v1", "a", embedding=vec, embedding_verbatim=True)])
    assert check_consistency(log_path, proj)["ok"] is True

    proj.g.query("MATCH (n:Point {id:'v1'}) "
                 "SET n.embedding=vecf32($v), n.embedding_verbatim=null",
                 {"v": vec})
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert "embedding" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_a_promotion_snapshot_without_the_operator_key_resets_operator_ness(
        proj, tmp_path):
    """`_upsert_point_props` sets `n.is_operator=$isop`/`n.op_type=$opt`
    from the current snapshot. Omitting both nested and flat operator identity
    converts the node to a claim. `content`/`is_operator`/`op_type` are
    the three non-`coalesce` SETs the merge must therefore PIN, not preserve.
    (1) Fails if the merge preserves the prior nested operator.
    (2) Reachable: an OperatorPromoted snapshot without `operator`.
    """
    log_path = str(tmp_path / "noop.jsonl")
    events = [
        {**_pt("op1", "IMPL(a)"), "point": dict(_pt("op1", "IMPL(a)")["point"],
                                                operator={"op_type": "IMPL"})},
        {"type": "OperatorPromoted",
         "point": {"id": "op1", "status": "live",
                   "createdAt": "2026-01-01T00:00:00Z"}},
    ]
    _seed(proj, log_path, events)
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]


def test_a_repair_that_drops_an_uncarried_key_is_not_an_unrecorded_mutation(
        proj, tmp_path):
    """A DECLARED live/replay asymmetry must not move the baseline: the live
    writer stores an undeclared list prop, the replayed writer drops it
    (#2795), so a repair over the same journal leaves a graph the baseline no
    longer matches. Excluding the per-point `uncarried` keys from the
    fingerprint is what keeps a repair from reading as an unrecorded mutation
    for ever.
    (1) Fails if the fingerprint includes comparison-skipped keys.
    (2) Reachable: `custom_list` on a live write, then `rebuild_all`.
    (``tags`` was this test's exemplar until #2897 replayed it.)
    """
    events_dir = tmp_path / "listy"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    _seed(proj, log_path, [_pt("p1", "a", custom_list=["alpha", "beta"])])
    first = check_consistency(log_path, proj)
    assert first["ok"] is True and first["state_recorded"] is True
    assert "custom_list" in first["uncarried_journal_fields"]

    proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj.rebuild_all(str(events_dir), confirm_destructive=True)
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert r["divergence"] is None


def test_the_present_path_is_also_capped(proj, tmp_path):
    """The cap covers the `__present__` path too (a mass deletion/addition), not
    only the field path — and `divergent_point_count` stays exact.
    (1) Fails if the ghost path appends one dict per id. (2) Reachable: 60 ghost
    nodes against a 1-point journal.
    """
    log_path = str(tmp_path / "ghosts.jsonl")
    _seed(proj, log_path, [_pt("real", "a")])
    for i in range(60):
        proj.g.query("CREATE (:Point {id:$id, content:'ghost'})", {"id": f"g{i}"})
    r = check_consistency(log_path, proj)
    assert r["ok"] is False
    assert len(r["divergent_points"]) <= 50
    # 60 ghosts; `real` is present on both sides, so it diverges on the COUNT
    # (`delta`) rather than per-point.
    assert r["divergent_point_count"] == 60, r["divergent_point_count"]
    assert r["delta"] == 1 - 61


# ── cycle-2 review findings: total comparisons, shapes, and the delete gate ──


def test_a_bool_valued_prop_is_not_its_int_equivalent(proj, tmp_path):
    """STRICT booleans. `isinstance(True, int)` is exactly why a flag must not go
    through the numeric branch: `True == 1`, so a graph holding `1` where the
    journal holds `True` was reported FAITHFUL — a fail-open on the check's own
    job (the writer's `_belief_bool_value_ok` documents the same boundary).
    (1) Fails if `_values_equal` short-circuits on `==` before the bool check.
    (2) Reachable: a payload bool prop, tampered in the graph to an int.
    """
    assert _values_equal(True, 1) is False
    assert _values_equal(1.0, True) is False
    assert _values_equal(True, True) is True
    assert _values_equal(1, 1.0) is True  # a real number is still a number
    # ...at EVERY depth: `[True] == [1]` and `{"k": True} == {"k": 1}` are True
    # in Python, and a list-valued prop is compared verbatim (`_POINT_HANDLED`,
    # so `_uncarried` exempts it) — a top-level-only check left that open.
    assert _values_equal([True], [1]) is False
    assert _values_equal({"k": True}, {"k": 1}) is False
    assert _values_equal([{"k": [True]}], [{"k": [1]}]) is False
    assert _values_equal([True, 2], [True, 2.0]) is True
    assert _values_equal({"k": 1}, {"k": 1.0}) is True
    assert _values_equal({"k": 1}, {"j": 1}) is False
    assert _values_equal([1, 2], [1]) is False

    log_path = str(tmp_path / "bool.jsonl")
    _seed(proj, log_path, [_pt("b1", "a", reviewed=True)])
    assert check_consistency(log_path, proj)["ok"] is True
    proj.g.query("MATCH (n:Point {id:'b1'}) SET n.reviewed=1")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False, r
    assert "reviewed" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_a_bool_inside_a_list_prop_is_not_its_int_equivalent_either(
        proj, tmp_path):
    """The container case, end to end. A list-valued prop on a `_POINT_HANDLED`
    key (here `pointKind`) is compared VERBATIM — `_uncarried` exempts it — so
    `[True]` against `[1]` reaches `_values_equal`, where Python's `==` says they
    are equal. Without the depth-aware rule the FIELD comparison never sees it
    and only the post-baseline digest notices, i.e. the first run against a
    tampered graph adopts it as healthy.
    (1) Fails if the bool rule is top-level only: `ok` stays True on the first
    run. (2) Reachable: a payload list prop, tampered in the graph to its int
    form BEFORE the baseline is recorded.
    """
    log_path = str(tmp_path / "boollist.jsonl")
    _seed(proj, log_path, [_pt("bl", "a", pointKind=[True])])
    proj.g.query("MATCH (n:Point {id:'bl'}) SET n.pointKind=[1]")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False, r
    assert "pointKind" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_an_over_range_int_is_a_divergence_not_a_crash(proj, tmp_path):
    """A journal record is a FILE: a value no double can hold must compare
    UNEQUAL, never raise — a raise here makes the gate un-runnable, durably, on
    every retry (`_belief_prop_value_ok` documents the same class for the
    writer: "a >308-digit journaled posterior raised OverflowError").
    (1) Fails if `float()` is called unguarded: OverflowError instead of a
    verdict. (2) Reachable: `update_point` journals the caller's props verbatim,
    and FalkorDB CLAMPS the stored value, so both sides are present, both
    numeric, and unequal.
    """
    assert _values_equal(10**400, 9223372036854775807) is False
    assert _values_equal(10**400, 10**400) is True
    # Two DISTINCT int64-range integers, where `float()` is lossy: the store
    # holds an int64 exactly, so a float tolerance must not be applied to them
    # at all (`2**53` and `2**53 + 1` are the same double).
    assert _values_equal(2**53, 2**53 + 1) is False
    assert _values_equal(1234567890123456789, 1234567890123456780) is False
    assert _values_equal(2**53, 2**53) is True
    # ...and an int/float PAIR is exact too. The tolerance is a float round-trip
    # rule: a faithful replay of an int prop yields an int, so `1000000000`
    # against `1000000001.0` is a divergence, not precision loss — `isclose`
    # reported it faithful and the ADOPTION path then blessed the tamper.
    assert _values_equal(1000000000, 1000000001.0) is False
    assert _values_equal(1000000000, 1000000000.0) is True
    assert _values_equal(10**19, float(10**19)) is True
    assert not _values_equal(10**400, -10**400)

    log_path = str(tmp_path / "big.jsonl")
    _seed(proj, log_path, [_pt("big1", "a", big=10**400)])
    r = check_consistency(log_path, proj)  # must not raise
    # The store holds the clamped int64 while the journal holds the literal, so
    # the honest verdict is a divergence — not a crash, and not a silent pass.
    assert r["ok"] is False, r
    assert "big" in {f for d in r["divergent_points"] for f in d["fields"]}


def test_two_distinct_large_ints_are_caught_before_the_baseline_exists(
        proj, tmp_path):
    """The ADOPTION path — no baseline yet, so only the field comparison can
    catch it. An int64-range pair that differs by a few units is the same double,
    so a float tolerance made the tampered graph compare faithful AND recorded it
    as the baseline, blessing the tamper permanently.
    (1) Fails if the numeric branch routes two ints through `math.isclose`:
    `2**53` equals `2**53 + 1` as doubles, and the first run reports `ok: True,
    adopted: True`. (2) Reachable: a large int prop tampered by raw Cypher
    BEFORE any baseline is recorded.
    """
    log_path = str(tmp_path / "bignum.jsonl")
    _seed(proj, log_path, [_pt("bn", "a", bignum=1234567890123456789)])
    proj.g.query("MATCH (n:Point {id:'bn'}) SET n.bignum=1234567890123456780")
    r = check_consistency(log_path, proj)
    assert r["ok"] is False, r
    assert r["adopted"] is False, r
    assert "bignum" in {f for d in r["divergent_points"] for f in d["fields"]}

    # ...and an int/FLOAT pair, where the tolerance was the whole reason a
    # 1-unit change read as equal: `isclose(1e9, 1e9 + 1, rel_tol=1e-9)`.
    log_path2 = str(tmp_path / "bigfloat.jsonl")
    _seed(proj, log_path2, [_pt("bf", "a", bignum=1000000000)])
    proj.g.query("MATCH (n:Point {id:'bf'}) SET n.bignum=1000000001.0")
    r2 = check_consistency(log_path2, proj)
    assert r2["ok"] is False, r2
    assert "bignum" in {f for d in r2["divergent_points"] for f in d["fields"]}


def test_a_malformed_verbatim_vector_does_not_crash_the_check():
    """The verbatim branch compared with a bare `float()`, so a non-numeric or
    non-finite element raised ValueError/TypeError and aborted the whole check —
    durably, because the malformed record is a journal LINE. It now goes through
    the writer's own `_writable_journalled_vector` and a total fallback.
    (1) Fails with ValueError before the fix. (2) Reachable: a hand-edited
    journal line, or an older/newer writer — the `#19/#5004` class.
    """
    def verdict(jvec, gvec):
        mism, _, _, _, _ = _compare_views(
            {"p": {"embedding": jvec, "embedding_verbatim": True}},
            {"p": {"embedding": gvec, "embedding_verbatim": True}})
        return [f for d in mism for f in d["fields"]]

    # Neither side storable: raw comparison, no raise. Identical garbage is
    # faithful (and `nan != nan` must not make it a permanent false positive).
    assert verdict(["a", "b"], ["a", "b"]) == []
    assert verdict([float("nan"), 1.0], [float("nan"), 1.0]) == []
    assert verdict([float("inf")], [float("inf")]) == []
    assert verdict([10**400], [10**400]) == []
    # ...and a real difference in that garbage IS reported.
    assert verdict(["a", "b"], ["a", "c"]) == ["embedding"]
    assert verdict([float("nan"), 1.0], [float("nan"), 2.0]) == ["embedding"]
    # A storable journal vector against an unstorable graph one is a difference
    # too — the graph cannot hold what the journal records.
    assert verdict([0.5], ["a"]) == ["embedding"]
    # The fallback is bool-strict too: `True == 1`, so a flag vector must not
    # compare faithful against its int form (same rule as `_values_equal`).
    assert verdict([True, "x"], [True, "x"]) == []
    assert verdict([True, "x"], [1, "x"]) == ["embedding"]
    # ...at depth, where the fallback's own per-element `==` was bool-blind:
    # `[[True]] == [[1]]` and `[{"k": True}] == [{"k": 1}]` in Python.
    assert verdict([[True]], [[True]]) == []
    assert verdict([[True]], [[1]]) == ["embedding"]
    assert verdict([{"k": True}], [{"k": 1}]) == ["embedding"]
    # NOT asserted: a non-finite element nested inside a container. It is
    # reported as a divergence — the SAFE direction, and unreachable, because the
    # store refuses a non-finite vector outright and the nested form is not a
    # vector any writer can produce.
    # NOT asserted: `[False]` against `[0]`. Both are STORABLE, so the comparison
    # goes through the writer's own `_writable_journalled_vector`, which gives a
    # bool its numeric value in a vector exactly as `vecf32` would — the bool
    # rule belongs where the value is not a vector element.


def test_a_journal_only_vector_of_the_wrong_width_is_a_declared_refusal(
        proj, tmp_path):
    """The `#5004` recorded decision: the writer REFUSES a journalled vector
    whose width the store cannot hold rather than rewriting it, so a journal-only
    vector of the wrong width is a declared refusal (reported, not flagged) —
    while a journal-only vector of the RIGHT width is a lost write (a
    divergence). Both arms of the direction-sensitive rule.
    (1) Fails if the wrong-width arm is missing (false positive) or if the
    right-width arm is (false negative). (2) Reachable: vectors at, and below,
    the store's reported width on a journal-only side.
    """
    width = proj.required_embedding_dim
    if not width:
        pytest.skip("store reports no embedding width")
    # The graph holds no vector for either point (a `strip`-era journal).
    mism, _, _, _, one_sided = _compare_views(
        {"right": {"embedding": [0.5] * width},
         "wrong": {"embedding": [0.5] * (width - 1)}},
        {"right": {}, "wrong": {}},
        projection=proj)
    flagged = {d["id"] for d in mism}
    assert "right" in flagged, mism
    assert "wrong" not in flagged, mism
    assert "embedding" in one_sided, one_sided


def test_an_operator_promotion_without_a_snapshot_is_a_status_set(proj, tmp_path):
    """`apply()`'s fallback arm for an `OperatorPromoted` that carries no `point`
    snapshot: a MATCH-SET of `status='live'` on an existing node that no-ops
    when the node is absent. The fold must mirror it (the arm was untested).
    (1) Fails if the fold drops the id-less-without-snapshot promotion (the
    graph then shows `live` where the fold shows `archived`) — and fails the
    other way if the fold invents a node for a missing id.
    (2) Reachable: a `status`-carrying `PointAdded` followed by a snapshot-less
    `OperatorPromoted`, in BOTH id spellings the writer's replay accepts.
    """
    log_path = str(tmp_path / "promo_nosnap.jsonl")
    # Both spellings matter: the writer's replay (`apply()` and `rebuild_all`)
    # reads the id as `id or event_id`, so a promotion carrying only `event_id`
    # sets `status='live'` on the graph. A fold reading `id` alone no-ops there
    # and reports the writer's OWN graph as a `content` divergence.
    _seed(proj, log_path, [_pt("x", "a", status="archived"),
                           {"type": "OperatorPromoted", "id": "x"},
                           _pt("y", "b", status="archived"),
                           {"type": "OperatorPromoted", "event_id": "y"}])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]

    # ...and for an id the graph never saw, the promotion is a no-op on BOTH
    # sides: it must not conjure a point into the journal view. Asserted on the
    # FOLD, not through a second graph — the embedded lane keeps one store per
    # process, so a second projection would still see this test's `x`.
    ghost = _fold_journal([{"type": "OperatorPromoted", "id": "never"}])
    mism, count, _, _, _ = _compare_views(ghost, {})
    assert ghost == {}, ghost
    assert (mism, count) == ([], 0), (mism, count)


def test_a_nested_envelope_terminalizer_is_folded_like_the_writer(proj, tmp_path):
    """Envelope SHAPE is not a difference: both readers normalise (`_norm`), so a
    terminalizer written as `{"type":…, "point":{…}}` must fold. Reading `id` off
    the RAW envelope dropped it, so a healthy graph was reported as a `content`
    divergence whose `action` advises a wipe+replay (#3722).
    (1) Fails if the fold reads the raw envelope: the journal view keeps
    `status='live'` while the graph holds `retracted`.
    (2) Reachable: the script/nested producer shape.
    """
    log_path = str(tmp_path / "nested.jsonl")
    _seed(proj, log_path, [
        {"type": "PointAdded",
         "point": {"id": "n1", "content": "a", "kind": "statement",
                   "status": "live", "createdAt": "2026-01-01T00:00:00Z"}},
        {"type": "PointRetracted", "point": {"id": "n1"}},
    ])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]


def test_a_hard_deleted_id_is_gone_from_both_views(proj, tmp_path):
    """`PointsMerged` removes the merged-away id (the writer replays it through
    `_delete`), so the journal view must drop it too — otherwise the fold reports
    a ghost point for ever. This is also the boundary the terminalizer gate
    mirrors (`journal_hard_delete_seqs`), which is defence in depth rather than
    load bearing, because the ordered pass has already discarded the entry.
    (1) Fails if the fold keeps the merged-away id (a permanent ghost point) or
    if the gate suppresses the wrong id.
    (2) Reachable: the nested `PointsMerged` merge event, which `_apply_one`
    folds (`tests/test_projection.py` pins this same shape, #325).
    """
    log_path = str(tmp_path / "merged.jsonl")
    _seed(proj, log_path, [
        _pt("keep", "a"), _pt("gone", "b"),
        {"type": "PointsMerged",
         "point": {"keep_id": "keep", "merge_ids": ["gone"]}},
    ])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r["divergent_points"]
    assert r["log_points"] == r["db_points"] == 1, r


def test_a_torn_sidecar_is_reported_and_never_re_baselined(proj, tmp_path):
    """A sidecar that is not a REGULAR file must be REFUSED, not opened: a FIFO at
    that path blocks `open()` FOREVER, so the check hangs with no timeout and no
    verdict, and a symlink reads a file the sidecar does not own.
    (1) Fails if `read_projection_state` opens the path blindly — the FIFO case
    HANGS the run (a timeout, not merely a wrong assertion), the symlink case
    returns a foreign baseline as trusted, and a torn state must never be
    recorded over. (2) Reachable: the journal directory is writable by the
    operator.
    """
    log_path = str(tmp_path / "torn.jsonl")
    _seed(proj, log_path, [_pt("t1", "a")])
    state_path = log_path + ".projection-state.json"

    # A FIFO is the case that made the plain `open()` fatal (an unbounded block).
    os.mkfifo(state_path)
    r = check_consistency(log_path, proj)
    assert r["state_error"], r
    assert r["state_recorded"] is False, r
    os.unlink(state_path)

    # A SYMLINK to a valid sidecar elsewhere is not this journal's baseline.
    foreign = str(tmp_path / "foreign.json")
    with open(foreign, "w", encoding="utf-8") as fh:
        fh.write(_state_json(seq="0"))
    os.symlink(foreign, state_path)
    r2 = check_consistency(log_path, proj)
    assert r2["state_error"], r2
    assert r2["state_recorded"] is False, r2
    os.unlink(state_path)

    # A torn/corrupt sidecar, and a directory, are both refused and never
    # replaced.
    with open(state_path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    r3 = check_consistency(log_path, proj)
    assert r3["state_error"], r3
    assert r3["state_recorded"] is False, r3
    os.unlink(state_path)

    os.mkdir(state_path)
    r4 = check_consistency(log_path, proj)
    assert r4["state_error"], r4
    assert r4["state_recorded"] is False, r4
    assert os.path.isdir(state_path), "a mistrusted sidecar must not be replaced"
    os.rmdir(state_path)

    # A BOOLEAN watermark is not an integer one. `isinstance(True, int)` is true,
    # so `true` would be read as a valid baseline; `True == 1` then MATCHES a
    # 1-event journal, so it is trusted rather than refused. Same strict-bool
    # rule `_values_equal` applies, on the path that reads operator-planted
    # sidecars.
    with open(state_path, "w", encoding="utf-8") as fh:
        fh.write(_state_json(seq="true"))
    r5 = check_consistency(log_path, proj)
    assert r5["state_error"], r5
    assert r5["state_recorded"] is False, r5
    os.unlink(state_path)


def test_a_predecessor_format_baseline_is_migrated_not_a_mutation(
        proj, tmp_path):
    """#2897/#8268/#7936: a known-predecessor format baseline is RE-BASELINED —
    never a phantom mutation, and never left inert for ever.

    Emptying ``_UNCARRIED_CONTENT_PROPS`` removed ``tags`` from the graph
    fingerprint's per-point skip set, so ``projection_hash_sha256`` moves for
    every pre-existing baseline whose graph holds a tag. The format bump marks
    the old digest as not-comparable, so without this migration the next run
    would find ``journal_moved=False, graph_moved=True`` and report
    ``divergence="unrecorded-mutation"`` on a healthy graph — an ``action``
    telling the operator to hunt an unjournalled writer that does not exist.
    Reading it as UNTRUSTED avoided that, but ``record_projection_state`` is
    gated on ``state_error is None``, so the baseline half then stayed INERT for
    ever and the migration was unreachable (#8268). Migrating it fixes both
    ends: no phantom mutation AND a live baseline on the next run.
    (1) Fails if a KNOWN predecessor is read as ``state_error`` (the re-record
        is refused, ``state_recorded`` is False, and the second run is still
        inert), or as ``unrecorded-mutation`` (the assertion on ``divergence``
        then fires), or is migrated without naming the format it came from.
    (2) Reachable: the journal and the graph are byte-faithful — only the
        recorded baseline is from the predecessor format.
    """
    log_path = str(tmp_path / "prevfmt.jsonl")
    _seed(proj, log_path, [_pt("p1", "tagged", tags=["alpha"])])
    check_consistency(log_path, proj)  # adopt at the CURRENT format

    predecessor = _PROJECTION_STATE_FORMAT - 1
    # The fixture must be a KNOWN predecessor, not merely "current - 1": if a
    # future bump forgets to append to `_PROJECTION_STATE_FORMAT_HISTORY`, this
    # predecessor is unknown and the migration assertions below fail loudly.
    assert predecessor in _PROJECTION_STATE_SUPERSEDED_FORMATS, (
        f"format {predecessor} is not a known predecessor — append it to "
        f"_PROJECTION_STATE_FORMAT_HISTORY")
    with open(log_path + ".projection-state.json", "w",
              encoding="utf-8") as fh:
        fh.write(_state_json(seq="1", fmt=predecessor))

    r = check_consistency(log_path, proj)
    assert r["divergence"] != "unrecorded-mutation", (
        "a predecessor-format baseline read as a graph mutation — the "
        "operator is sent after a phantom unjournalled writer: " + str(r))
    assert not r["state_error"], (
        "a KNOWN predecessor format is version skew, not corruption — it must "
        "be MIGRATED, not reported as an untrusted state: " + str(r))
    assert r["state_superseded_format"] == predecessor, r
    assert r["state_recorded"] is True, (
        "the migration must re-record the baseline at the current format, or "
        "the baseline half stays inert for ever (#8268): " + str(r))
    assert r["ok"] is True, r
    assert r["adopted"] is False, (
        "a migrated predecessor is a re-baseline of a graph already seen, not "
        "a first-sighting adoption: " + str(r))

    # The SECOND run reads a live, current-format baseline: no error, no
    # migration, nothing inert.
    stored, err = read_projection_state(log_path)
    assert err is None and stored is not None, (stored, err)
    assert stored["format_version"] == _PROJECTION_STATE_FORMAT, stored
    r2 = check_consistency(log_path, proj)
    assert r2["state_error"] is None, r2
    assert r2["state_superseded_format"] is None, r2
    assert r2["adopted"] is False, r2
    assert r2["ok"] is True, r2


def test_a_non_persistable_tag_value_is_reported_not_a_false_divergence(
        proj, tmp_path):
    """#2897 review round 2: a `tags` value the STORE cannot hold is uncarried,
    and that must be a REPORT — never an unclearable `content` divergence.

    The writer's clause is presence+persistable gated, and the driver degrades a
    value it cannot send to null before dispatch (#7369), so for a map-valued
    `tags` the node ends with NO property (measured: `'tags' IN keys(n)` is
    False). The journal still carries the map, so a checker that compared it
    reds a byte-faithful graph — with an `action` (*reconcile by replaying the
    journal*) that can never clear it, because replay produces exactly that
    graph. The fix routes it through the declared `uncarried` channel, so the
    drop is NAMED and the verdict stays green.
    (1) Fails if `_uncarried` stops flagging a non-persistable `tags` (the run
        goes red on a healthy graph); the opposite direction — flagging a
        persistable one — is pinned by `test_tags_are_compared_not_exempted`.
    (2) Reachable: the journal row carries `tags` as a map. No writer can
        produce it, which is precisely why it must neither crash nor red the
        check.
    """
    log_path = str(tmp_path / "maptags.jsonl")
    _seed(proj, log_path, [_pt("p1", "map tags", tags={"a": 1})])
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r
    assert "tags" in r["uncarried_journal_fields"], (
        "a `tags` value the store cannot hold must be NAMED as uncarried, "
        f"not silently dropped or compared: {r['uncarried_journal_fields']}")
    assert "tags" not in {
        f for d in r["divergent_points"] for f in d["fields"]
    }, r


def test_a_stranded_baseline_is_surfaced_on_the_green_path(proj, tmp_path):
    """#2897 review round 2: a green verdict must not hide an INERT baseline.

    An UNTRUSTED sidecar (a torn file, a malformed watermark, a FIFO/symlink)
    makes every run adopt, so the baseline half of the invariant — the only
    thing that catches a graph moving while the journal did not — is silently
    disabled, and `state_recorded` stays False so the state is never replaced.
    `check_consistency` still returns `ok=True`, and the CLI printed only its
    green tick, so an inert guard read as a healthy graph.
    #8268/#7936: a WELL-FORMED predecessor format is no longer in that class —
    it is MIGRATED and re-baselined — so the surface must report the migration
    and must NOT claim an inert guard for it.
    The surface asserted here is `consistency.baseline_warning` — what
    `tortoise check-consistency` prints on its green path — rather than the CLI
    process itself: the CLI's `--db` resolves only `docker`/`redis`/`rediss`
    URIs, so pinning the wording at the seam keeps the assertion on the embedded
    lane while still failing if the surface goes silent.
    (1) Fails if the surface stops naming a stranded baseline (an operator sees
        a green tick over an inert guard) — or if it warns when there is nothing
        wrong (the first assertion), which would make the signal noise.
    (2) Reachable: the journal and graph are byte-faithful; only the recorded
        baseline is malformed / from the predecessor format.
    """
    log_path = str(tmp_path / "stranded.jsonl")
    _seed(proj, log_path, [_pt("p1", "tagged", tags=["alpha"])])
    check_consistency(log_path, proj)  # adopt at the CURRENT format

    assert baseline_warning({"state_error": None}, log_path) is None, (
        "a healthy baseline must not warn, or the signal is noise")

    # A MALFORMED sidecar is evidence, not version skew: still untrusted, still
    # never replaced, and still surfaced with the recovery.
    with open(log_path + ".projection-state.json", "w", encoding="utf-8") as fh:
        fh.write(_state_json(seq="1")[:-1])  # truncated JSON
    r = check_consistency(log_path, proj)
    assert r["ok"] is True, r
    assert r["state_recorded"] is False, r

    warning = baseline_warning(r, log_path)
    assert warning and "UNTRUSTED" in warning, (
        f"a stranded baseline must be surfaced with its reason: {warning!r}")
    assert "projection-state.json" in warning, (
        f"the warning must name the recovery (the sidecar to remove): "
        f"{warning!r}")

    # #8268/#7936: a KNOWN PREDECESSOR is no longer stranded — it is MIGRATED,
    # so the surface reports the migration and must NOT claim an inert guard.
    os.unlink(log_path + ".projection-state.json")
    with open(log_path + ".projection-state.json", "w", encoding="utf-8") as fh:
        fh.write(_state_json(seq="1", fmt=_PROJECTION_STATE_FORMAT - 1))
    r2 = check_consistency(log_path, proj)
    assert r2["ok"] is True and r2["state_recorded"] is True, r2
    migrated = baseline_warning(r2, log_path)
    assert migrated and "MIGRATED" in migrated, (
        f"a migrated predecessor baseline must be reported: {migrated!r}")
    assert "INERT" not in migrated, (
        "a migrated baseline is LIVE again — reporting it as inert is exactly "
        f"the false signal this branch exists to remove: {migrated!r}")
