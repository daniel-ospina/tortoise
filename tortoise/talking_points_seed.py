"""Deterministic D6 seed fixture + idempotent seeder for v1 Talking Points.

The fixture (``packs/marketing/fixtures/talking_points_v1.yaml``) is a
template/seed input containing 10 ``marketing:talkingPoint`` items. Loading it
performs no writes; :func:`seed_talking_points` writes only when an explicit
SDK handle is supplied, and is idempotent by ``talking_point_id``.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .ep_visibility import current_ep_visibility_scope
from .pack_registry import default_packs_dir
from .talking_points import (
    MARKETING_TALKING_POINT_KIND,
    TALKING_POINTS_SCHEMA_VERSION,
    TalkingPointContractError,
    TalkingPointScopeError,
    _checked_graph_scope,
    read_talking_points,
    validate_talking_point_record,
)

__all__ = [
    "DEFAULT_SEED_FIXTURE_PATH",
    "SEED_FIXTURE_COUNT_RANGE",
    "load_seed_fixture",
    "seed_talking_points",
]

SEED_FIXTURE_COUNT_RANGE = (8, 12)

_STANDARD_STATUS = {
    "active": "live",
    "invalidated": "deprecated",
    "retracted": "retracted",
}


def _beta_params(confidence: float, variance: float) -> tuple[float, float]:
    """Recover the canonical Beta posterior (alpha, beta) from mean + variance."""
    if 0.0 < confidence < 1.0 and variance > 0.0:
        total = confidence * (1.0 - confidence) / variance - 1.0
        if total > 0.0:
            return confidence * total, (1.0 - confidence) * total
    return 1.0, 1.0


def default_seed_fixture_path() -> Path:
    """Resolve the shipped fixture path from the active pack catalog."""
    return Path(default_packs_dir()) / "marketing" / "fixtures" / "talking_points_v1.yaml"


DEFAULT_SEED_FIXTURE_PATH = default_seed_fixture_path()


def load_seed_fixture(
    path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Load and validate the D6 Talking Point fixture (zero graph writes)."""
    fixture_path = Path(path) if path is not None else default_seed_fixture_path()
    doc = yaml.safe_load(fixture_path.read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise TalkingPointContractError("seed fixture must be a YAML mapping")
    if doc.get("fixture") is not True:
        raise TalkingPointContractError("seed fixture must declare fixture: true")
    if doc.get("schema_version") != TALKING_POINTS_SCHEMA_VERSION:
        raise TalkingPointContractError(
            f"seed fixture schema_version must be {TALKING_POINTS_SCHEMA_VERSION!r}"
        )
    raw_items = doc.get("items")
    if not isinstance(raw_items, list):
        raise TalkingPointContractError("seed fixture must carry an items list")
    lo, hi = SEED_FIXTURE_COUNT_RANGE
    if not (lo <= len(raw_items) <= hi):
        raise TalkingPointContractError(
            f"seed fixture must contain {lo}-{hi} talking points, got {len(raw_items)}"
        )
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items:
        item = validate_talking_point_record(raw).to_dict()
        if item["ep_confidence"] is None or item["ep_variance"] is None:
            raise TalkingPointContractError(
                "seed fixture items require ep_confidence and ep_variance"
            )
        if item["talking_point_id"] in seen:
            raise TalkingPointContractError(
                f"duplicate talking_point_id in seed fixture: {item['talking_point_id']!r}"
            )
        seen.add(item["talking_point_id"])
        items.append(item)
    return items


def _create_was_minted(result: Any) -> bool:
    """Return True only when the SDK's create result says the node was minted."""
    if not isinstance(result, Mapping):
        return False
    identity = result.get("identity")
    if not isinstance(identity, Mapping):
        return False
    return identity.get("outcome") == "minted"


def seed_talking_points(
    sdk: object,
    *,
    path: str | Path | None = None,
    graph_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently seed the validated D6 fixture into *sdk*'s graph.

    Nodes already carrying the fixture's ``talking_point_id`` are skipped, so a
    repeated call creates zero duplicates. ``dry_run=True`` validates and
    reports the plan without writing. Refuses a ``graph_id`` that crosses the
    SDK's graph scope, and refuses to run under an active EP visibility scope
    because the existence check would be filtered.
    """
    if current_ep_visibility_scope() is not None:
        raise TalkingPointScopeError(
            "cannot seed talking points while an EP visibility scope is active: "
            "the existing-portfolio read would be filtered and existing talking "
            "points could be reported as newly created"
        )
    items = load_seed_fixture(path)
    scope = _checked_graph_scope(sdk, graph_id)

    existing_ids = {
        item["talking_point_id"]
        for item in read_talking_points(sdk, graph_id=scope)
    }
    planned: list[dict[str, Any]] = []
    skipped: list[str] = []
    created_ids: list[str] = []
    for item in items:
        if item["talking_point_id"] in existing_ids:
            skipped.append(item["talking_point_id"])
            continue
        planned.append(item)
        if dry_run:
            continue
        alpha, beta = _beta_params(item["ep_confidence"], item["ep_variance"])
        props: dict[str, Any] = {
            "key": f"seed:{item['talking_point_id']}",
            "talkingPointId": item["talking_point_id"],
            # Canonical EP state so the EP layer sees the seeded belief.
            "confidence": item["ep_confidence"],
            "posterior_alpha": alpha,
            "posterior_beta": beta,
            "talkingPointStatus": item["status"],
            # updatedAt is the SDK's mutation clock; seed it to the fixture stamp
            # so the initial cursor is deterministic and later SDK writes advance it.
            "updatedAt": item["updated_at"],
            "updated_at": item["updated_at"],
            "createdAt": item["updated_at"],
            "tags": list(item["tags"]),
            "status": _STANDARD_STATUS[item["status"]],
        }
        if item["invalidation_reason"] is not None:
            props["invalidationReason"] = item["invalidation_reason"]
        result = sdk.create_entity(  # type: ignore[attr-defined]
            "point",
            item["statement"],
            pointKind=MARKETING_TALKING_POINT_KIND,
            **props,
        )
        if _create_was_minted(result):
            created_ids.append(item["talking_point_id"])
        else:
            skipped.append(item["talking_point_id"])

    return {
        "fixture": True,
        "schema_version": TALKING_POINTS_SCHEMA_VERSION,
        "graph_id": scope,
        "dry_run": bool(dry_run),
        "total": len(items),
        "created": 0 if dry_run else len(created_ids),
        "skipped": len(skipped),
        "planned": [item["talking_point_id"] for item in planned],
        "created_ids": created_ids,
        "skipped_ids": skipped,
    }
