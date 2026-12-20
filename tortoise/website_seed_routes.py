"""Hosted onboarding website-seed router (#16989).

``POST /v1/onboarding/seed-website`` fails fast on invalid/blocked URLs and
starts a bounded background seed job (202 + job id); ``GET
/v1/onboarding/seed-website/{job_id}`` polls the job and returns the preview
when complete. The crawl + extraction never rides the 10 s transport wait bound
(#3834) or the graph-offload submission bound, and the crawl runs off the
event loop and off the tortoise-graph pool.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .sense_making_routes import (
    _authorize_workspace_access,
    _data_sdk_for_route,
    _session_org_dep,
)
from .website_seed import (
    DEFAULT_MAX_PAGES,
    OnboardingSeedError,
    crawl_website_pages,
    ingest_crawled_pages,
    validate_seed_inputs,
)

logger = logging.getLogger(__name__)

_OP = "onboarding.seed_website"
_JOB_EVICT_S = 3600

_SAFE_ERROR_MESSAGES = {
    "invalid_url": "Enter a full public website URL.",
    "blocked_url": "That address is not public. Enter your public website URL.",
    "fetch_failed": "We could not reach that website. Check the URL and try again.",
}

router = APIRouter(prefix="/v1", tags=["onboarding"])

# job_id -> {job_id, org_id, status, created_at, result, error, code, status_code}
_WEBSITE_SEED_JOBS: dict[str, dict[str, Any]] = {}


class WebsiteSeedRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    extra_urls: list[str] | None = Field(default=None, max_length=10)
    max_pages: int = Field(default=DEFAULT_MAX_PAGES, ge=1)
    graph_id: str | None = None
    model_config = {"extra": "forbid"}


def _safe_error(exc: OnboardingSeedError) -> dict[str, Any]:
    return {
        "error": _SAFE_ERROR_MESSAGES.get(exc.code, "Could not read that website."),
        "code": str(exc.code or ""),
        "status_code": int(exc.status_code or 422),
    }


def _error_for_exception(exc: Exception) -> dict[str, Any]:
    status = getattr(exc, "status_code", None)
    status = int(status) if isinstance(status, int) and 400 <= status < 600 else 500
    if status == 403:
        code = "forbidden"
    elif status == 404:
        code = "not_found"
    elif status in (429, 503):
        code = "busy"
    elif status >= 500:
        code = "server_error"
    else:
        code = "fetch_failed"
    return {
        "error": _SAFE_ERROR_MESSAGES.get(code, "Could not read that website."),
        "code": code,
        "status_code": status,
    }


def _finish_job(job_id: str, **fields: Any) -> None:
    entry = _WEBSITE_SEED_JOBS.get(job_id)
    if entry is not None:
        for key, value in fields.items():
            entry[key] = value


def _prune_jobs(now: float) -> None:
    for jid, job in list(_WEBSITE_SEED_JOBS.items()):
        if (
            job.get("status") in ("completed", "failed")
            and now - float(job.get("created_at") or now) >= _JOB_EVICT_S
        ):
            _WEBSITE_SEED_JOBS.pop(jid, None)


async def _run_seed_job(
    job_id: str,
    request: Request,
    scoped_org: dict,
    visibility: Any,
    *,
    url: str,
    extra_urls: list[str],
    max_pages: int,
) -> None:
    import tortoise.hosted_api as ha

    stats: dict[str, Any] = {}
    started = False
    try:
        pages, crawl_warnings = await asyncio.to_thread(
            crawl_website_pages,
            url=url,
            extra_urls=extra_urls,
            max_pages=max_pages,
        )
        sdk = await _data_sdk_for_route(scoped_org, op=_OP)
        try:
            await ha._check_org_limit_off_loop(
                scoped_org, "points", op=f"{_OP}.limit", sdk=sdk
            )
        except Exception:
            await asyncio.to_thread(sdk.close)
            raise

        def _do() -> tuple[dict[str, Any], list[str]]:
            nonlocal started
            started = True
            try:
                result = ingest_crawled_pages(
                    sdk,
                    pages,
                    initial_warnings=crawl_warnings,
                    visibility=visibility,
                    stats_out=stats,
                )
                dirty = list(getattr(sdk, "_dirty_roots", ()) or ())
                return result, dirty
            finally:
                sdk.close()

        try:
            result, dirty_roots = await ha._run_off_loop(
                ha._ONBOARDING_WRITE_EXECUTOR, _do
            )
        except Exception:
            if not started:
                await asyncio.to_thread(sdk.close)
            raise

        counts = result.get("counts") or {}
        nodes_written = int(stats.get("entities_written") or 0) + int(
            stats.get("pages_written") or 0
        )
        ha._record_write_op(scoped_org, nodes_written=nodes_written)
        if dirty_roots:
            dream_ns = (
                scoped_org.get("graph_namespace") if scoped_org.get("graph_id") else None
            )
            ha._enqueue_dream(
                scoped_org["org_id"],
                dirty_roots,
                graph_namespace=dream_ns,
                record_tenant=ha._dream_record_tenant(scoped_org, dream_ns),
                default_graph_name=ha._default_graph_name(scoped_org),
            )
        await ha._async_audit(
            request,
            scoped_org["org_id"],
            _OP,
            resource_type="onboarding_seed_website",
            actor_user_id=scoped_org.get("actor_user_id"),
            detail={
                "pages": len(result.get("seeded_pages") or ()),
                "entities": int(counts.get("total_entities") or 0),
            },
        )
        _finish_job(job_id, status="completed", result=result)
    except OnboardingSeedError as exc:
        _finish_job(job_id, status="failed", **_safe_error(exc))
    except Exception as exc:
        logger.exception("website seed job failed (job=%s)", job_id)
        _finish_job(job_id, status="failed", **_error_for_exception(exc))
    finally:
        asyncio.get_running_loop().call_later(
            _JOB_EVICT_S, lambda jid=job_id: _WEBSITE_SEED_JOBS.pop(jid, None)
        )


@router.post("/onboarding/seed-website", status_code=202)
async def seed_onboarding_website(
    req: WebsiteSeedRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Validate URL(s) and queue a bounded website seed job."""
    scoped_org, _, visibility = await _authorize_workspace_access(
        org,
        "write",
        _OP,
        graph_id=req.graph_id or graph_id,
    )
    # Fail fast on invalid/SSRF URLs before creating a job or opening an SDK.
    try:
        primary, extras, cap = validate_seed_inputs(
            req.url, req.extra_urls, req.max_pages
        )
    except OnboardingSeedError as exc:
        err = _safe_error(exc)
        return JSONResponse(
            status_code=err["status_code"],
            content={"error": err["error"], "code": err["code"]},
        )

    now = time.time()
    _prune_jobs(now)
    job_id = secrets.token_hex(8)
    _WEBSITE_SEED_JOBS[job_id] = {
        "job_id": job_id,
        "org_id": scoped_org["org_id"],
        "status": "started",
        "created_at": now,
        "result": None,
        "error": None,
        "code": None,
        "status_code": None,
    }
    asyncio.get_running_loop().create_task(
        _run_seed_job(
            job_id,
            request,
            scoped_org,
            visibility,
            url=primary,
            extra_urls=extras,
            max_pages=cap,
        )
    )
    return JSONResponse(
        status_code=202,
        content={
            "job_id": job_id,
            "status": "started",
            "status_url": f"/v1/onboarding/seed-website/{job_id}",
        },
    )


@router.get("/onboarding/seed-website/{job_id}")
async def website_seed_status(
    job_id: str,
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Poll a website seed job; org-scoped isolation."""
    job = _WEBSITE_SEED_JOBS.get(job_id)
    if not job or job.get("org_id") != org.get("org_id"):
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") == "failed":
        return JSONResponse(
            status_code=int(job.get("status_code") or 502),
            content={
                "error": str(job.get("error") or ""),
                "code": str(job.get("code") or "fetch_failed"),
            },
        )
    if job.get("status") == "completed":
        return {
            "job_id": job_id,
            "status": "completed",
            "result": job.get("result"),
        }
    return {"job_id": job_id, "status": "started"}


__all__ = ["WebsiteSeedRequest", "router"]
