"""Wave 3D behavioural coverage: auto-refreshed Goal judgement, Focus Bar
segments, stewardship owner chips, and SKOS kind-family Spine fallback."""

from __future__ import annotations

from tortoise.goal_judgement import latest_judgement
from tortoise.sense_making import (
    _classify_model_edge,
    _classify_spine_bucket,
    focus_bar_options,
)


def _judgement_points(sdk, goal_id: str | None = None) -> list[tuple]:
    g = sdk._get_proj().g
    if goal_id is not None:
        return g.ro_query(
            "MATCH (p:Point) WHERE p.judgementState IS NOT NULL "
            "AND p.goalId = $g "
            "RETURN p.id AS id, p.judgementState AS state, "
            "coalesce(p.status, 'live') AS status",
            params={"g": goal_id},
        ).result_set
    return g.ro_query(
        "MATCH (p:Point) WHERE p.judgementState IS NOT NULL "
        "RETURN p.id AS id, p.judgementState AS state"
    ).result_set


def _measured_goal(sdk, tag: str) -> tuple[str, str, str]:
    goal = sdk.create_entity(
        "object", f"Grow ARR {tag}", objectKind="core:goal"
    )["node"]["id"]
    indicator = sdk.create_entity(
        "object", f"ARR {tag}", objectKind="core:indicator"
    )["node"]["id"]
    target = sdk.create_entity(
        "object", f"ARR target {tag}", objectKind="core:target",
        comparator=">=", threshold=100.0, dwell=1,
    )["node"]["id"]
    sdk.link_entities("measuredBy", goal, indicator, direction="->")
    sdk.link_entities("hasTarget", indicator, target, direction="->")
    return goal, indicator, target


def test_measurement_reading_auto_refreshes_goal_judgement_idempotently(
    sdk_factory,
):
    sdk = sdk_factory()
    try:
        goal, indicator, target = _measured_goal(sdk, "auto")

        # Recording a measurement Event aboutObject the Indicator refreshes the
        # Goal's derived judgement.
        sdk.create_entity(
            "event", "ARR reading 120", eventKind="measurement",
            aboutObject=indicator, value=120.0, unit="k",
            startedAt="2026-12-18T10:00:00Z",
        )
        first = latest_judgement(
            sdk, goal_id=goal, indicator_id=indicator, target_id=target
        )
        assert first is not None
        assert first["judgementState"] == "met"
        before = _judgement_points(sdk, goal)
        assert len(before) == 1

        # An unchanged state on the next reading writes nothing (idempotent).
        sdk.create_entity(
            "event", "ARR reading 130", eventKind="measurement",
            aboutObject=indicator, value=130.0, unit="k",
            startedAt="2026-12-18T11:00:00Z",
        )
        after = _judgement_points(sdk, goal)
        assert len(after) == 1
        assert after[0][0] == before[0][0]
        assert after[0][2] == "live"

        # Linking an already-recorded reading Event aboutObject the Indicator
        # triggers the same refresh.
        goal2, indicator2, target2 = _measured_goal(sdk, "link")
        ev = sdk.create_entity(
            "event", "ARR reading 80", eventKind="measurement",
            value=80.0, unit="k", startedAt="2026-12-18T10:00:00Z",
        )["node"]["id"]
        assert latest_judgement(
            sdk, goal_id=goal2, indicator_id=indicator2, target_id=target2
        ) is None
        sdk.link_entities("aboutObject", ev, indicator2)
        linked = latest_judgement(
            sdk, goal_id=goal2, indicator_id=indicator2, target_id=target2
        )
        assert linked is not None
        assert linked["judgementState"] == "unmet"

        # A reading about a non-indicator entity is a no-op.
        prod = sdk.create_entity(
            "object", "Product Q", objectKind="product-strategy:product"
        )["node"]["id"]
        count_before = len(_judgement_points(sdk))
        sdk.create_entity(
            "event", "Product reading", eventKind="measurement",
            aboutObject=prod, value=1.0, unit="x",
            startedAt="2026-12-18T12:00:00Z",
        )
        assert len(_judgement_points(sdk)) == count_before
    finally:
        sdk.close()


def test_focus_bar_includes_marketing_audience_and_omits_phantom_seeds(
    sdk_factory,
):
    sdk = sdk_factory()
    try:
        aud = sdk.create_entity(
            "object", "Ops leaders audience", objectKind="marketing:audience"
        )["node"]["id"]
        seg = sdk.create_entity(
            "object", "Enterprise", objectKind="product-strategy:customerSegment"
        )["node"]["id"]
        svc = sdk.create_entity("object", "Billing service")["node"]["id"]
        prog = sdk.create_entity("object", "Growth program")["node"]["id"]
        graph = sdk._get_proj().g
        for node_id, kind in ((svc, "dev:service"), (prog, "core:Program")):
            graph.query("MATCH (n:Object {id:$id}) SET n.objectKind=$kind",
                        params={"id": node_id, "kind": kind})

        opts = focus_bar_options(sdk)
        assert {o["id"] for o in opts["segments"]} >= {aud, seg}

        options = opts["products"] + opts["segments"] + opts["owners"]
        all_ids = {o["id"] for o in options}
        assert svc not in all_ids
        assert prog not in all_ids
        for phantom in ("dev:service", "core:Program"):
            assert phantom not in all_ids
            assert all(o.get("kind") != phantom for o in options)
    finally:
        sdk.close()


def test_owned_by_holds_direction_classifies_as_stewardship():
    owned = _classify_model_edge(
        predicate="ownedBy",
        mechanism=None,
        direction="<-",
        qualifier=None,
        from_meta={"canonical_slug": "venture:investment", "family": "actor"},
        to_meta={"canonical_slug": "core:organization", "family": "actor"},
        to_layer="Subject",
        catalog={},
    )
    assert owned["direction"] == "<-"
    assert owned["visual_role"] == "stewardship"

    holds = _classify_model_edge(
        predicate="holds",
        mechanism=None,
        direction="<-",
        qualifier=None,
        from_meta={"canonical_slug": "venture:investment", "family": "actor"},
        to_meta={"canonical_slug": "core:organization", "family": "actor"},
        to_layer="Subject",
        catalog={},
    )
    assert holds["visual_role"] == "stewardship"


def test_spine_bucket_family_fallback_and_commitment_guard():
    assert _classify_spine_bucket(
        "custom:droid", "Droid", "Object", {"family": "actor"}
    ) == ("markets_segments", None)
    assert _classify_spine_bucket(
        "custom:dilemma", "Dilemma", "Object", {"family": "problem"}
    ) == ("pain_points_jobs", None)
    assert _classify_spine_bucket(
        "custom:charter", "Charter", "Object", {"family": "governance"}
    ) == (None, "governance_constraints")
    # Commitment-lens kinds stay unplaced; `products_features` is never a sink.
    assert _classify_spine_bucket(
        "core:goal", "Goal", "Object", {"family": "governance"}
    ) == (None, None)
    assert _classify_spine_bucket(
        "custom:widget", "Widget", "Object", {"family": "offering"}
    ) == (None, None)
