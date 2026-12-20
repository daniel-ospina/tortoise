"""Hosted onboarding website-seed router (#16989).

One authenticated REST door: ``POST /v1/onboarding/seed-website``.
URL validation and bounded outbound HTTP crawling run BEFORE opening a graph
SDK handle or acquiring a ``tortoise-graph`` worker slot so invalid/blocked
URLs fail fast with zero DB overhead and slow third-party sites never starve
the shared graph pool.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .sense_making_routes import (
    _authorize_workspace_access,
    _run_write,
    _session_org_dep,
)
from .website_seed import (
    DEFAULT_MAX_PAGES,
    OnboardingSeedError,
    crawl_website_pages,
    ingest_crawled_pages,
    validate_seed_inputs,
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


def _seed_error_response(exc: OnboardingSeedError) -> JSONResponse:
    return JSONResponse(
        status_code=int(exc.status_code or 422),
        content={
            "error": _SAFE_ERROR_MESSAGES.get(exc.code, "Could not read that website."),
            "code": str(exc.code or ""),
        },
    )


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

    # 1. Fail fast on invalid/SSRF URLs BEFORE opening any SDK or checking quota.
    try:
        validate_seed_inputs(req.url, req.extra_urls, req.max_pages)
    except OnboardingSeedError as exc:
        return _seed_error_response(exc)

    # 2. Crawl public pages off the event loop and OFF the tortoise-graph pool
    # so slow external HTTP never starves graph workers.
    try:
        pages, crawl_warnings = await asyncio.to_thread(
            crawl_website_pages,
            url=req.url,
            extra_urls=req.extra_urls,
            max_pages=req.max_pages,
        )
    except OnboardingSeedError as exc:
        return _seed_error_response(exc)

    # 3. Ingest the already-fetched clean pages through the standard write door.
    def _do(sdk: Any):
        stats: dict[str, Any] = {}
        try:
            result = ingest_crawled_pages(
                sdk,
                pages,
                initial_warnings=crawl_warnings,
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
