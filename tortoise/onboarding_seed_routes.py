"""Hosted onboarding website-seed router (#16989).

One authenticated REST door: ``POST /v1/onboarding/seed-website``. Auth and the
write pipeline reuse the sense-making router's workspace access resolver and
``_run_write`` so graph scoping, role/scope checks, off-loop execution, limits,
dream enqueue and audit stay identical to the rest of the hosted dashboard API.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .onboarding_seed import DEFAULT_MAX_PAGES, OnboardingSeedError, seed_website_spine
from .sense_making_routes import (
    _authorize_workspace_access,
    _run_write,
    _session_org_dep,
)

_SAFE_ERROR_MESSAGES = {
    "invalid_url": "Enter a full public website URL.",
    "blocked_url": "That address is not public. Enter your public website URL.",
    "fetch_failed": "We could not reach that website. Check the URL and try again.",
}

router = APIRouter(prefix="/v1", tags=["onboarding"])


class WebsiteSeedRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    extra_urls: list[str] | None = Field(default=None, max_length=10)
    max_pages: int = Field(default=DEFAULT_MAX_PAGES, ge=1)
    graph_id: str | None = None
    model_config = {"extra": "forbid"}


@router.post("/onboarding/seed-website")
async def seed_onboarding_website(
    req: WebsiteSeedRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Fetch a public website and seed the Business Spine with Source provenance."""
    scoped_org, _, _visibility = await _authorize_workspace_access(
        org,
        "write",
        "onboarding.seed_website",
        graph_id=req.graph_id or graph_id,
    )

    def _do(sdk: Any):
        stats: dict[str, Any] = {}
        try:
            result = seed_website_spine(
                sdk=sdk,
                url=req.url,
                extra_urls=req.extra_urls,
                max_pages=req.max_pages,
                stats_out=stats,
            )
        except OnboardingSeedError as exc:
            payload = {
                "_seed_error": {
                    "error": _SAFE_ERROR_MESSAGES.get(exc.code, "Could not read that website."),
                    "code": exc.code,
                    "status_code": exc.status_code,
                }
            }
            return (
                payload,
                0,
                "onboarding_seed_website",
                None,
                {"code": exc.code},
            )
        counts = result.get("counts") or {}
        nodes_written = int(stats.get("entities_written") or 0) + int(
            stats.get("pages_written") or 0
        )
        return (
            result,
            nodes_written,
            "onboarding_seed_website",
            None,
            {
                "pages": len(result.get("seeded_pages") or ()),
                "entities": int(counts.get("total_entities") or 0),
            },
        )

    result = await _run_write(
        request,
        scoped_org,
        _do,
        op="onboarding.seed_website",
        check_limit=True,
    )
    if isinstance(result, dict) and isinstance(result.get("_seed_error"), dict):
        err = result["_seed_error"]
        return JSONResponse(
            status_code=int(err.get("status_code") or 422),
            content={"error": str(err.get("error") or ""), "code": str(err.get("code") or "")},
        )
    return result


def _register_wait_bound_route() -> None:
    """Classify this route as long so a slow third-party site is not a data-plane fault."""
    import re

    import tortoise.hosted_api as ha

    pattern = re.compile(r"^/v1/onboarding/seed-website/?$")
    if pattern not in ha._WAIT_BOUND_LONG_ROUTES:
        ha._WAIT_BOUND_LONG_ROUTES = (*ha._WAIT_BOUND_LONG_ROUTES, pattern)


_register_wait_bound_route()

__all__ = ["WebsiteSeedRequest", "router"]
