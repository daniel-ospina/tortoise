"""#13207 — the record can HOLD an author-set prior, and a rebuild gets it back.

THE DEFECT THIS PINS. `public.point` enforces two paired CHECKs
(`supabase/migrations/20261012000003_record_epistemic.sql`):

* `chk_point_baseline_author_set` — `baseline_source` is NULL or
  `'set-by-author'`; the recomputable tokens `system-default` /
  `inherited-from-source` are refused BY NAME (§17.5's EP carve-out, the #7955
  correction to §3.1);
* `chk_point_baseline_complete` — `baseline_source` is present iff
  `(baseline_alpha, baseline_beta)` are.

The producer satisfied neither: it stamped `system-default` on every decide part
(so EVERY such point was unrecordable — the live production outage measured
2026-12-10) and filed an author's prior under `ep_alpha`/`ep_beta`, the names the
record is forbidden to read. One constraint took the whole batch down
(`record_runner` reports `REFUSED … ROLLED BACK`), so the record lost unrelated
records too.

WHAT IS PROVEN HERE, at the coarsest sensible grain — one behaviour per test,
over the whole producer→record→cache loop, not one assertion per key:

1. an author-set point is produced under the names the record stores, and the
   statement the projection builds binds the COMPLETE triple;
2. a NEWLY-CREATED unsourced point stores NO baseline triple in graph or
   record (v3.47 P1: the universal Beta(1,1) default is the ABSENCE of a
   baseline) — a legacy record row that still carries the
   `baseline_system_default` marker is a different shape and is hydrated;
3. a record-sourced rebuild re-derives the EP pair from the record's truth for
   points the record holds a baseline for (or a legacy
   `baseline_system_default` marker, which hydrates to a calibrated point), so
   such a rebuilt point is calibrated instead of silently EP-inert (#8699's
   class, one lane over); a newly-created unsourced point stays
   absent/uncalibrated (Beta(1,1) is the absence);
4. a caller cannot forge the record's own names through a props bag.

The REAL-POSTGRES proof that these statements satisfy both CHECKs is the PGlite
drill (`supabase/tests/pglite/validate.mjs`); this file is DB-free so it runs in
every Python lane.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tortoise import cache_projection as cp
from tortoise import record_projection as rp
from tortoise.api import EventAPI
from tortoise.consistency import check_consistency
from tortoise.log import EventLog
from tortoise.projection import (
    _hydrate_rebuilt_point_baselines,
    _replay_write_scope,
)
from tortoise.sdk import BASELINE_SOURCE_SET_BY_AUTHOR, TortoiseSDK


@pytest.fixture()
def armed(tmp_path: Path):
    """An SDK with a real journal, so the RECORD half can be read back."""
    log_path = tmp_path / "events" / "sdk.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "tortoise.db"),
                      event_log_path=str(log_path))
    try:
        yield sdk, EventLog(str(log_path))
    finally:
        sdk.close()


def _last_point_snapshot(log: EventLog) -> dict:
    """The most recent `PointAdded` snapshot — what the record is handed."""
    for record in reversed(log.read_all()):
        if record.get("type") == "PointAdded":
            snapshot = record.get("point")
            if isinstance(snapshot, dict):
                return snapshot
    raise AssertionError("the writer journaled no PointAdded record")


def _baseline_columns(props: dict) -> dict:
    """The `public.point` baseline columns the projection would bind."""
    col_values, _tail = rp._split_properties(
        "point", props,
        columns=rp.table_columns(), refused=rp.refused_props_names())
    return {k: v for k, v in col_values.items()
            if k in rp._BASELINE_TRIPLE_COLUMNS}


def test_an_author_set_prior_reaches_the_record_as_the_complete_triple(armed):
    """Producer → journal → the row's three columns, all from ONE prior.

    The graph keeps both spellings: `ep_*` is the EP engine's scalar, and
    `baseline_*` is the record's PRIMARY copy of the same non-reconstructible
    input. They must agree — a `baseline_alpha` that disagreed with `ep_alpha`
    would let a rebuild hand EP a prior the live graph never used.
    """
    sdk, log = armed
    point = sdk._create_point("statement", "we ship the cache fix",
                             credibility="high")
    node = sdk._get_point(point["id"])
    assert node["baseline_source"] == BASELINE_SOURCE_SET_BY_AUTHOR
    assert node["baseline_alpha"] == pytest.approx(node["ep_alpha"])
    assert node["baseline_beta"] == pytest.approx(node["ep_beta"])

    snapshot = _last_point_snapshot(log)
    assert snapshot["baseline_source"] == BASELINE_SOURCE_SET_BY_AUTHOR
    assert snapshot["baseline_alpha"] == pytest.approx(node["ep_alpha"])

    assert _baseline_columns(snapshot) == {
        "baseline_source": BASELINE_SOURCE_SET_BY_AUTHOR,
        "baseline_alpha": pytest.approx(node["ep_alpha"]),
        "baseline_beta": pytest.approx(node["ep_beta"]),
    }


def test_a_system_default_point_produces_no_storable_triple(armed):
    """An unsourced point stores NO baseline column anywhere.

    ONTOLOGY v3.47 P1 (#16525): the universal 50% (Beta(1,1)) unsourced default
    is the ABSENCE of a baseline — the DECIDE_PART_KINDS exception, the
    `system-default` token and the `baseline_system_default` birth marker are
    gone from a newly-created unsourced Point (legacy record rows and
    credibility-stamped mitigation Points may still carry them). A point
    created with no credibility therefore carries no baseline triple in the
    graph, journals none, and binds no record column.
    """
    sdk, log = armed
    point = sdk._create_point("decision", "ship the cache fix or not")
    node = sdk._get_point(point["id"])
    assert node.get("baseline_source") is None
    assert node.get("baseline_system_default") is None
    assert node.get("baseline_alpha") is None

    snapshot = _last_point_snapshot(log)
    assert snapshot.get("baseline_source") is None
    assert "baseline_alpha" not in snapshot
    assert _baseline_columns(snapshot) == {}


def test_a_rebuild_re_derives_the_ep_pair_from_the_record(armed):
    """The cache half: a record-sourced rebuild re-derives calibrated points.

    `rebuild_from_record` materialises what the record holds — the author-set
    triple (and, for legacy/credibility-stamped rows, the
    `baseline_system_default` marker) — and the EP scalars are DERIVED, so they
    must come back for those points or they read as uncalibrated
    (`compute_confidence(require_calibration=True)` raises, EP treats it as
    prior-less). An unsourced point carries no stored baseline (v3.47 P1) and
    the hydration leaves it absent/uncalibrated. The pre-hydration state is
    asserted too: that is the defect, and asserting it is what keeps this test
    from passing vacuously.
    """
    sdk, _log = armed
    author = sdk._create_point("statement", "an authored claim",
                              credibility="high")
    default = sdk._create_point("decision", "a decide part born live")

    def strip_derived_scalars() -> None:
        """Leave exactly what the record reproduces — no EP scalar survives it.

        The record stores the author-set triple for the `author` point; the
        unsourced `default` point stores no baseline triple and no birth marker
        (v3.47 P1), so it comes back with neither — which is exactly the state
        the hydration must recognise as "leave it absent". It refuses
        `ep_alpha`/`ep_beta`/`baseline_set` (§17.5) AND the recomputable
        `system-default` token (`chk_point_baseline_author_set`).
        """
        sdk._get_proj().g._query(
            "MATCH (n:Point) WHERE n.id IN $ids "
            "REMOVE n.ep_alpha, n.ep_beta, n.baseline_set",
            params={"ids": [author["id"], default["id"]]})

    def calibrated(point_id: str) -> bool:
        rows = [r for r in sdk._calibrate_summary() if r["id"] == point_id]
        assert rows, f"{point_id} vanished from calibrate_summary"
        return bool(rows[0]["calibrated"])

    strip_derived_scalars()
    assert not calibrated(author["id"])
    assert not calibrated(default["id"])

    with _replay_write_scope():
        _hydrate_rebuilt_point_baselines(sdk._get_proj().g)

    restored_author = sdk._get_point(author["id"])
    assert restored_author["ep_alpha"] == pytest.approx(
        restored_author["baseline_alpha"])
    assert restored_author["ep_beta"] == pytest.approx(
        restored_author["baseline_beta"])
    assert calibrated(author["id"])

    # v3.47 P1: an unsourced point has no stored baseline to re-derive, so the
    # hydration leaves it absent (Beta(1,1) universal default is the absence).
    restored_default = sdk._get_point(default["id"])
    assert restored_default.get("baseline_source") is None
    assert not calibrated(default["id"])


def test_a_record_sourced_rebuild_hydrates_through_the_real_entry_point(armed):
    """THE WIRING, not just the helper: `rebuild_from_record` re-derives.

    The helper's own test above calls `_hydrate_rebuilt_point_baselines`
    directly, so it proves the two statements and nothing about the path that
    runs them in production. That leaves the whole wiring unasserted: a rebuild
    that placed points with no `baseline_source` (arm 1's `WHERE` then matches
    nothing), or a call moved outside `_replay_write_scope()` / before
    `project_records`, or a dropped `baselines_hydrated` report key, would pass
    every other test in this file.

    So this leg drives the PUBLIC entry point end to end — a `RecordView` built
    from record ROWS (`cache_projection.node_from_row`, the record→cache
    placement map), `rebuild_from_record`, then the cache — and asserts both the
    materialised EP pair and the report the operator reads.
    """
    sdk, _log = armed
    proj = sdk._get_proj()
    view = cp.RecordView(nodes=(
        # Arm 1: the author's prior, PRIMARY in `public.point`.
        cp.node_from_row("Point", {
            "id": "p-author", "content": "an authored claim",
            "point_kind": "statement", "status": "live",
            "baseline_source": "set-by-author",
            "baseline_alpha": 1.4, "baseline_beta": 1.2,
            "props": {},
        }),
        # Arm 2: the recorded #2199 birth fact, with NO storable token (the
        # record refuses `system-default`) and no source evidence.
        cp.node_from_row("Point", {
            "id": "p-default", "content": "a decide part born live",
            "point_kind": "decision", "status": "live",
            "props": {"baseline_system_default": True},
        }),
        # Arm 3 (#11935 L6): a DERIVED JUDGEMENT claim. Its prior is stated
        # ONLY by the claim's own `judgementState` + `judgementStrength` —
        # `record_judgement` writes it through
        # `_set_point_baseline(source='system-default')`, which clears the
        # storable pair, and `ep_alpha`/`ep_beta`/`baseline_set` are derived.
        cp.node_from_row("Point", {
            "id": "p-judgement", "content": "a derived judgement",
            "point_kind": "statement", "status": "live",
            "props": {"claimClass": "derived", "judgementState": "met",
                       "judgementStrength": 0.8},
        }),
    ))

    report = proj.rebuild_from_record(view, confirm_destructive=True)

    rows = proj.g._query(
        "MATCH (n:Point) RETURN n.id, properties(n)").result_set
    rebuilt = {row[0]: dict(row[1]) for row in rows}
    assert set(rebuilt) == {"p-author", "p-default", "p-judgement"}, rebuilt

    author = rebuilt["p-author"]
    assert author["ep_alpha"] == pytest.approx(author["baseline_alpha"])
    assert author["ep_beta"] == pytest.approx(author["baseline_beta"])
    assert author["baseline_set"] is True

    default = rebuilt["p-default"]
    assert default["baseline_source"] == "system-default"
    assert default["ep_alpha"] is not None and default["ep_beta"] is not None
    assert default["baseline_set"] is True

    # The judgement arm re-derives the SAME pair the live writer's
    # `prior_for('met', 0.8)` produced — Beta(8, 2), not the default Beta(9, 1).
    judgement = rebuilt["p-judgement"]
    assert judgement["baseline_source"] == "system-default"
    assert judgement["ep_alpha"] == pytest.approx(8.0)
    assert judgement["ep_beta"] == pytest.approx(2.0)
    assert judgement["baseline_set"] is True

    assert report["baselines_hydrated"] == {"author_set": 1,
                                            "system_default": 1,
                                            "derived_judgement": 1}


def test_a_caller_cannot_forge_the_records_baseline_names(armed):
    """The record's own names are producer-owned, closed at EVERY props intake.

    Without this a props bag could write a `baseline_alpha` the graph's
    `ep_alpha` contradicts — a prior in the record that no live read ever used,
    which is authority the caller does not have. ⛔ THE THIRD SEAM IS NOT
    OPTIONAL, and #13207 is what made it consequential: `EventAPI.add_point`
    journals caller `fields` verbatim (`_sanitize_props` is not on its path), so
    before this PR a forged pair there failed CLOSED on the record's CHECK —
    and after it the forged triple is stored cleanly and hydrated into
    `ep_alpha`/`ep_beta` on every rebuild. `baseline_system_default` is in the
    set because it is the marker the system-default hydration arm keys on.
    """
    sdk, log = armed
    # ⛔ BOTH SPELLINGS. The record resolves every prop key through `snake()`,
    # so `baselineAlpha` reaches the same `public.point` COLUMN as
    # `baseline_alpha` — a spelling list at the door would let the alias
    # through and the rebuild would hydrate the forgery into `ep_alpha`.
    for spelling in ({"baseline_alpha": 9.0, "baseline_beta": 1.0},
                     {"baselineAlpha": 9.0, "baselineBeta": 1.0}):
        with pytest.raises(ValueError, match=r"baseline_alpha|baselineAlpha"):
            sdk._create_point("statement", "forged prior", **spelling)
    point = sdk._create_point("statement", "an honest claim")
    for spelling in ({"baseline_alpha": 9.0}, {"baselineAlpha": 9.0}):
        with pytest.raises(ValueError, match=r"baseline_alpha|baselineAlpha"):
            sdk._update_point(point["id"], **spelling)
    # …and the non-SDK producer, through its own journal door.
    api = EventAPI(log, initiated_by="extractor")
    for spelling in ({"baseline_alpha": 9.0, "baseline_beta": 1.0},
                     {"baselineAlpha": 9.0},
                     {"baseline_source": BASELINE_SOURCE_SET_BY_AUTHOR},
                     {"baseline_system_default": True}):
        with pytest.raises(ValueError, match="baseline fields"):
            api.add_point("forged prior", {"source": "probe"}, **spelling)
    # A refusal writes NOTHING — the row must not carry a half-forged triple.
    node = sdk._get_point(point["id"])
    assert node.get("baseline_alpha") is None
    assert node.get("baselineAlpha") is None


def test_a_hydrated_point_with_sources_stays_inherit_eligible(armed):
    """The system-default arm must NOT overwrite an inherited prior.

    Under v3.47 P1 a plain decide part no longer carries
    `baseline_system_default` by default (the default prior is Beta(1,1)), so
    this test seeds the legacy marker-bearing shape explicitly. A point that
    has since inherited its belief carries the marker and NO storable token —
    the shape the hydration arm used to claim. Stamping the flat default there
    replaced a real inherited prior with the default and, worse, put the point
    in the FROZEN provenance class, so the recompute then skipped it and the
    inherited belief was lost for ever (#13207 review). A source-bearing
    marker-bearing point is therefore left inherit-eligible by the hydration,
    while a source-less marker-bearing twin IS hydrated — the control that
    keeps the source guard load-bearing.
    """
    sdk, _log = armed
    with_source = sdk._create_point(
        "decision", "a decide part with a source",
        extractedFrom=["https://example.com/source"])
    without_source = sdk._create_point(
        "decision", "a decide part with no source")
    sdk._get_proj().g._query(
        "MATCH (n:Point) WHERE n.id IN $ids "
        "REMOVE n.ep_alpha, n.ep_beta, n.baseline_set, n.baseline_source "
        "SET n.baseline_system_default = true",
        params={"ids": [with_source["id"], without_source["id"]]})

    with _replay_write_scope():
        _hydrate_rebuilt_point_baselines(sdk._get_proj().g)

    node = sdk._get_point(with_source["id"])
    assert node.get("baseline_source") is None, (
        "the hydration stamped the flat system default onto a point that "
        "carries source evidence — the recompute then treats it as frozen and "
        "the inherited prior is lost")
    assert node.get("baseline_set") is None

    control = sdk._get_point(without_source["id"])
    assert control.get("baseline_source") == "system-default", (
        "the hydration did not claim a source-less marker-bearing point — the "
        "test cannot distinguish the source guard from a disabled arm")
    assert control.get("baseline_set") is True


def test_a_derived_judgement_with_sources_stays_inherit_eligible(armed):
    """Arm 3 must carry arm 2's provenance guard (#11935 review finding 3).

    `baseline_source` does not survive a replay — `_set_point_baseline` emits no
    `PointAdded`/`PointRevised` for the judgement write and the prop is not
    journaled — so after a replay every derived judgement reads
    `baseline_source IS NULL` whatever the live row held. Arm 3 therefore claimed
    a SOURCE-BEARING derived judgement and stamped `system-default` over it,
    putting the point in the FROZEN provenance class so the recompute skipped it
    and the inherited belief was lost for ever: exactly the failure arm 2's own
    `AND NOT (n)-[:extractedFrom]->(:Source)` guard was measured against.

    Two points in ONE fixture, on purpose: the sourced one must be left
    inherit-eligible, and the source-less one MUST still be hydrated — otherwise
    a guard that disabled the whole arm would read as a pass.
    """
    sdk, _log = armed
    proj = sdk._get_proj()
    sourced = sdk._create_point(
        "statement", "a derived judgement with a source",
        claim_class="derived", extractedFrom=["https://example.com/derived"],
        judgementState="met", judgementStrength=0.8)
    bare = sdk._create_point(
        "statement", "a derived judgement with no source",
        claim_class="derived", judgementState="met", judgementStrength=0.8)
    for point_id in (sourced["id"], bare["id"]):
        proj.g._query(
            "MATCH (n:Point {id:$id}) REMOVE n.ep_alpha, n.ep_beta, "
            "n.baseline_set, n.baseline_source",
            params={"id": point_id})

    # The fixture is only meaningful if the source edge is really there — the
    # guard keys on `extractedFrom`, not on the prop bag it was created with.
    edge_count = proj.g._query(
        "MATCH (n:Point {id:$id})-[:extractedFrom]->(:Source) RETURN count(*)",
        params={"id": sourced["id"]}).result_set
    assert int(edge_count[0][0]) == 1, edge_count

    with _replay_write_scope():
        _hydrate_rebuilt_point_baselines(proj.g)

    left_alone = sdk._get_point(sourced["id"])
    assert left_alone.get("baseline_source") is None, (
        "the derived-judgement arm stamped the frozen system default onto a "
        "point that carries source evidence — the recompute then skips it and "
        "the inherited prior is lost for ever")
    assert left_alone.get("baseline_set") is None

    hydrated = sdk._get_point(bare["id"])
    assert hydrated["baseline_source"] == "system-default"
    assert hydrated["ep_alpha"] == pytest.approx(8.0)
    assert hydrated["ep_beta"] == pytest.approx(2.0)
    assert hydrated["baseline_set"] is True


def test_an_inherited_recompute_does_not_red_the_consistency_gate(armed):
    """A FAITHFUL graph is not reported as diverged after a recompute (#13207).

    The producer that moves an author-set point to `inherited-from-source`
    CLEARS the pair live, and it journals that outcome
    (`set_point_baseline`'s own `PointRevised`), so the checker's
    `derived == replay(journal)` comparison sees the same value the graph holds.

    ⛔ THIS IS THE LEG THAT KEEPS THE RECORD IN PLACE. Before the write was
    journaled, this shape could only be handled by EXCLUDING the pair from the
    comparison — and an exclusion cannot tell a faithful graph from an
    out-of-band rewrite of the same property, which is the one value #13207
    exists to protect (`test_an_out_of_band_author_prior_write_is_reported` is
    the other half: it reds if the pair is ever excluded again). Denying the
    names instead would break `test_7951_create_point_outbox.py`, which measures
    the replayed property map against the live one.
    """
    sdk, log = armed
    url = "https://doi.org/10.9999/inherit-13207"
    point = sdk._create_point("statement", "an authored claim",
                              credibility="high", extractedFrom=url)
    sdk._get_proj().g._query(
        "MATCH (s:Source {url:$url}) SET s.credibilityTier = 'T1'",
        params={"url": url})
    sdk._apply_source_inheritance(recency_decay=1.0)

    node = sdk._get_point(point["id"])
    assert node["baseline_source"] == "inherited-from-source"
    assert node.get("baseline_alpha") is None
    assert node["ep_alpha"] is not None

    # ...and the journal states the SAME transition, which is why the checker
    # has nothing to exclude.
    revisions = [r for r in log.read_all()
                 if r.get("type") == "PointRevised"
                 and r.get("id") == point["id"]
                 and "baseline_source" in r]
    assert revisions, "the inherited recompute was not journaled"
    assert revisions[-1]["baseline_source"] == "inherited-from-source"
    assert revisions[-1]["baseline_alpha"] is None

    result = check_consistency(str(log.path), sdk._get_proj())
    assert result["ok"], result.get("divergent_points")

    # ⛔ ...and the CLEARED pair is still COMPARED. A journaled `None` is a
    # statement ("no prior"), not a carriage loss: when `_uncarried` classified
    # it as one, the pair was skipped on BOTH sides for exactly the points whose
    # last transition was a clear, and this graph-only write read as clean
    # (measured in review — a false PASS on the value #13207 protects, one shape
    # over from the leg below).
    sdk._get_proj().g._query(
        "MATCH (n:Point {id:$id}) SET n.baseline_alpha = 99.0",
        params={"id": point["id"]})
    result = check_consistency(str(log.path), sdk._get_proj())
    assert not result["ok"], result
    named = {d["id"]: d["fields"] for d in result["divergent_points"]}
    assert "baseline_alpha" in named.get(point["id"], []), result["divergent_points"]


def test_an_out_of_band_author_prior_write_is_reported(armed):
    """A graph-only write to the AUTHOR prior IS a divergence (#13207).

    `baseline_alpha` is the PRIMARY value #13207 exists to protect, and the
    journal now states every value the producer writes, so there is NO shape in
    which the pair may be excluded from the comparison: an out-of-band rewrite is
    a write the journal did not record, and must be reported as one. The earlier
    per-point exclusion read this exact graph as clean (measured in review), so
    this leg is the guard against reintroducing any exclusion.
    """
    sdk, log = armed
    point = sdk._create_point("statement", "an authored claim",
                              credibility="high")
    node = sdk._get_point(point["id"])
    assert node["baseline_source"] == "set-by-author"
    assert node["baseline_alpha"] == node["ep_alpha"]

    # Out of band: no journal event states this.
    sdk._get_proj().g._query(
        "MATCH (n:Point {id:$id}) SET n.baseline_alpha = 99.0",
        params={"id": point["id"]})

    result = check_consistency(str(log.path), sdk._get_proj())
    assert not result["ok"], result
    named = {d["id"]: d["fields"] for d in result["divergent_points"]}
    assert "baseline_alpha" in named.get(point["id"], []), result["divergent_points"]


def test_a_post_create_baseline_write_is_journaled_and_reaches_the_record(armed):
    """The prior set AFTER creation is recorded, and `public.point` learns it.

    `_set_point_baseline` (the public `tortoise_set_point_baseline` tool,
    `mitigate_operator`'s re-assert on an existing mitigation, a dedup hit) used
    to bind the pair LIVE with no event at all. That made the record's PRIMARY
    triple go STALE: the row kept the prior from the point's creation while the
    graph held a newer one, so a record-sourced rebuild reinstated a superseded
    prior (measured in review: the record planned `1.1/1.0` against a live
    `0.6/0.4`). The writer now journals its own outcome, and this leg pins both
    halves of that — the graph/replay agreement AND the statement the record
    layer gets.
    """
    sdk, log = armed
    point = sdk._create_point("statement", "a claim whose prior is set later")
    sdk._set_point_baseline(point["id"], alpha=0.6, beta=0.4,
                            source="set-by-author")

    node = sdk._get_point(point["id"])
    assert node["baseline_source"] == "set-by-author"
    assert node["baseline_alpha"] == pytest.approx(0.6)

    # The replayed view agrees with the live graph, so a faithful graph is clean.
    assert check_consistency(str(log.path), sdk._get_proj())["ok"]

    # ...and the record's own statement carries the complete triple. A pair
    # WITHOUT its token is an orphan `chk_point_baseline_complete` requires the
    # record to refuse, which is how the row stayed stale before.
    plan = rp.replay_plan(log.read_all(), org_id="o", graph_id="g")
    patches = [st for st in plan
               if "public.point" in getattr(st, "sql", "")
               and "baseline_alpha" in getattr(st, "sql", "")]
    assert patches, "the record layer was not told about the prior write"
    assert any(0.6 in tuple(getattr(st, "params", ()) or ())
               and "set-by-author" in tuple(getattr(st, "params", ()) or ())
               for st in patches), [getattr(st, "params", None) for st in patches]


def test_an_explicit_prior_write_clears_the_birth_marker_in_both_views(armed):
    """The #2199 marker the same statement clears is journaled too (#13207).

    Under v3.47 P1 (#16525) an unsourced Point carries NO birth marker (the
    universal 50% default is the absence of a baseline); a mitigation Point
    created with a credibility word is still born with
    `baseline_system_default: True`, so it is the marker-bearing fixture here.
    `_set_point_baseline` removes that marker on its two frozen provenance
    classes, and the marker is COMPARED by `check_consistency`. While the clear
    had no record, such a Point reddened the gate on `baseline_system_default`
    the moment a prior was set explicitly — a FAITHFUL graph reported as
    diverged, with an `action` ("replay the journal") that reproduces the
    marker the graph had already dropped.
    """
    sdk, log = armed
    src = sdk._create_point("statement", "source claim", status="live")
    claim = sdk._create_point("statement", "target claim", status="live")
    op = sdk._create_operator("IMPL", src["id"], [claim["id"]])
    mit = sdk._mitigate_operator(op["id"], "a limitation", strength=0.5,
                                 credibility="T2")
    mid = mit["id"]
    node = sdk._get_point(mid)
    assert node["baseline_system_default"] is True
    assert node["baseline_source"] == BASELINE_SOURCE_SET_BY_AUTHOR

    sdk._set_point_baseline(mid, 0.6, 0.4)
    node = sdk._get_point(mid)
    assert node["baseline_source"] == "set-by-author"
    assert node.get("baseline_system_default") is None

    assert check_consistency(str(log.path), sdk._get_proj())["ok"]


def test_a_promotion_does_not_launder_a_superseded_prior(armed):
    """A draft promoted mid-sequence keeps replay == live (#13207 review 4, P1).

    The promotion SNAPSHOT is taken from the live node, so it carries whatever
    pair the graph holds at that moment — including one bound by a LIVE-ONLY
    write. With the write journaled the snapshot is simply one more truthful
    record; without it the snapshot LAUNDERED a live-only pair into the journal,
    and a later prior write left the journal's last word at the promoted value,
    so a FAITHFUL graph reported `divergence=content` and its offered remedy
    ("replay the journal") reinstated the superseded prior. This is the exact
    sequence the reviewer reproduced, kept as the regression.
    """
    sdk, log = armed
    point = sdk._create_point("statement", "a draft claim", status="draft")
    sdk._set_point_baseline(point["id"], 0.6, 0.4)
    sdk._promote_point(point["id"])
    sdk._set_point_baseline(point["id"], 0.7, 0.3)

    node = sdk._get_point(point["id"])
    assert node["baseline_source"] == "set-by-author"
    assert node["baseline_alpha"] == pytest.approx(0.7)
    assert node["baseline_beta"] == pytest.approx(0.3)

    result = check_consistency(str(log.path), sdk._get_proj())
    assert result["ok"], result.get("divergent_points")


def test_mitigation_create_and_remitigation_preserve_birth_markers_across_rebuild(armed):
    """New and re-mitigated mitigations keep baseline_system_default & credibility
    aligned across live graph, check_consistency, and rebuild_all (#13207 review).
    """
    sdk, log = armed
    p1 = sdk._create_point("statement", "cause claim", status="live")
    p2 = sdk._create_point("statement", "effect claim", status="live")
    op = sdk._create_operator("IMPL", p1["id"], [p2["id"]])

    # 1. Fresh mitigation creation must NOT emit a pre-PointAdded PointRevised clear
    mit = sdk._mitigate_operator(op["id"], "initial mitigation", strength=0.6, credibility="T2")
    mid = mit["id"]
    _expected_kcid = sdk._resolve_sdk_kind_concept_id("statement", table="point")
    assert _expected_kcid, "fixture requires a resolvable statement kind concept"
    assert mit["baseline_system_default"] is True
    assert mit["credibility"] == "T2"
    assert mit["kindConceptId"] == _expected_kcid
    assert check_consistency(str(log.path), sdk._get_proj())["ok"]
    _pin_rows = sdk._get_proj().g._query(
        "MATCH (p:Meta {key: 'skos:Point:' + $id}) RETURN count(p)",
        params={"id": mid}).result_set
    assert int(_pin_rows[0][0]) == 0, "inferred mitigation kind must not create an explicit pin"

    sdk._get_proj().rebuild_all(str(log.path.parent), confirm_destructive=True)
    rebuilt = sdk._get_point(mid)
    assert rebuilt["baseline_system_default"] is True
    assert rebuilt["credibility"] == "T2"
    assert rebuilt["kindConceptId"] == _expected_kcid
    assert check_consistency(str(log.path), sdk._get_proj())["ok"]

    # 2. Idempotent re-mitigation must journal the re-stamped markers, not a false clear
    # v3.47 §3.9: idempotency keys on the SAME reason (a distinct reason mints a
    # new modifier Point), so the update path is reached with the same reason.
    mit2 = sdk._mitigate_operator(op["id"], "initial mitigation", strength=0.8, credibility="T1")
    assert mit2["id"] == mid
    assert mit2["baseline_system_default"] is True
    assert mit2["credibility"] == "T1"
    assert mit2["kindConceptId"] == _expected_kcid
    res2 = check_consistency(str(log.path), sdk._get_proj())
    assert res2["ok"], res2.get("divergent_points")

    sdk._get_proj().rebuild_all(str(log.path.parent), confirm_destructive=True)
    rebuilt2 = sdk._get_point(mid)
    assert rebuilt2["baseline_system_default"] is True
    assert rebuilt2["credibility"] == "T1"
    assert rebuilt2["kindConceptId"] == _expected_kcid
    res3 = check_consistency(str(log.path), sdk._get_proj())
    assert res3["ok"], res3.get("divergent_points")


def test_out_of_band_credibility_and_default_marker_tampering_detected_after_clear(armed):
    """Journaled clears of credibility and baseline_system_default are compared,
    not silently skipped as _UNCARRIED_NULL (#13207 review P2).
    """
    sdk, log = armed
    point = sdk._create_point("decision", "ship feature", credibility="T2")
    pid = point["id"]
    sdk._set_point_baseline(pid, 0.7, 0.3)

    clean = check_consistency(str(log.path), sdk._get_proj())
    assert clean["ok"], clean.get("divergent_points")
    assert "credibility" not in clean["uncarried_journal_fields"]
    assert "baseline_system_default" not in clean["uncarried_journal_fields"]

    # Out-of-band graph tampering on both cleared markers must fail consistency
    sdk._get_proj().g._query(
        "MATCH (n:Point {id:$id}) SET n.credibility = 'T1', n.baseline_system_default = true",
        params={"id": pid},
    )
    tampered = check_consistency(str(log.path), sdk._get_proj())
    assert not tampered["ok"], "out-of-band tampering on cleared markers went undetected"
    named = {d["id"]: d["fields"] for d in tampered["divergent_points"]}
    assert {"credibility", "baseline_system_default"} <= set(named.get(pid, [])), (
        tampered["divergent_points"]
    )
