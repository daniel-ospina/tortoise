"""Hosted onboarding website-seed router (#16989).

``POST /v1/onboarding/seed-website`` fails fast on invalid/blocked URLs and
starts a bounded background seed job (202 + job id); ``GET
/v1/onboarding/seed-website/{job_id}`` polls the job and returns the preview
when complete. The crawl + extraction run on a dedicated bounded pool (never
the loop's shared default executor or the interactive onboarding pool) and off
the request's 10 s transport wait bound (#3834).
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any
from urllib.parse import quote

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
    filter_preview_for_visibility,
    ingest_crawled_pages,
    merge_page_results,
    validate_seed_inputs,
)

logger = logging.getLogger(__name__)

_OP = "onboarding.seed_website"
_JOB_EVICT_S = 3600
_JOB_ACTIVE_TTL_S = 600
_MAX_ACTIVE_SEED_JOBS = 8

_SAFE_ERROR_MESSAGES = {
    "invalid_url": "Enter a full public website URL.",
    "blocked_url": "That address is not public. Enter your public website URL.",
    "fetch_failed": "We could not reach that website. Check the URL and try again.",
    "quota_exceeded": "Your Organization has reached its Business Spine limit. Try again later or skip for now.",
    "busy": "The service is busy right now. Try again in a moment, or skip for now.",
    "forbidden": "You do not have permission to change this Organization's Business Spine.",
    "not_found": "We could not find that Organization or graph.",
    "server_error": "Something went wrong while reading your website. Try again, or skip for now.",
}

router = APIRouter(prefix="/v1", tags=["onboarding"])

# job_id -> {job_id, org_id, status, created_at, result, error, code, status_code}
_WEBSITE_SEED_JOBS: dict[str, dict[str, Any]] = {}
_WEBSITE_SEED_TASKS: set[asyncio.Task] = set()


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
    if status == 402:
        code = "quota_exceeded"
    elif status == 403:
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
        status = job.get("status")
        age = now - float(job.get("created_at") or now)
        expired = (
            (status in ("completed", "failed") and age >= _JOB_EVICT_S)
            or (status == "started" and age >= _JOB_ACTIVE_TTL_S)
        )
        if expired:
            _WEBSITE_SEED_JOBS.pop(jid, None)


def _active_job_for_org(org_id: str, now: float) -> dict[str, Any] | None:
    for job in _WEBSITE_SEED_JOBS.values():
        if job.get("org_id") != org_id or job.get("status") != "started":
            continue
        if now - float(job.get("created_at") or now) >= _JOB_ACTIVE_TTL_S:
            continue
        return job
    return None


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
    from tortoise.cohort_cost import enforce_cohort_cost_cap
    from tortoise.document_budget import remaining_document_tokens
    from tortoise.metering import record_capture_usage

    org_id = scoped_org["org_id"]
    token_limits: dict[str, Any] = {}
    if "max_extraction_tokens" in scoped_org:
        token_limits["max_extraction_tokens"] = scoped_org["max_extraction_tokens"]
    total_stats: dict[str, Any] = {}

    def _crawl():
        return crawl_website_pages(
            url=url, extra_urls=extra_urls, max_pages=max_pages
        )

    def _remaining_tokens() -> int:
        return remaining_document_tokens(org_id, token_limits)

    def _on_usage(model, prompt_tokens, completion_tokens):
        record_capture_usage(
            org_id,
            calls=1,
            cost_usd=float(getattr(model, "last_cost_usd", 0.0) or 0.0),
            tokens_in=prompt_tokens,
            tokens_out=completion_tokens,
        )

    try:
        pages, crawl_warnings = await ha._run_off_loop(
            ha._WEBSITE_SEED_EXECUTOR, _crawl
        )
        await ha._run_off_loop(
            ha._WEBSITE_SEED_EXECUTOR, enforce_cohort_cost_cap, scoped_org
        )
        sdk = await _data_sdk_for_route(scoped_org, op=_OP)
        page_results: list[dict[str, Any]] = []
        warnings: list[str] = list(crawl_warnings)
        dirty_roots: list[str] = []
        try:
            await ha._check_org_limit_off_loop(
                scoped_org, "documents", op=f"{_OP}.documents", sdk=sdk
            )
            for page in pages:
                await ha._check_org_limit_off_loop(
                    scoped_org, "points", op=f"{_OP}.limit", sdk=sdk
                )
                remaining = await ha._run_off_loop(
                    ha._WEBSITE_SEED_EXECUTOR, _remaining_tokens
                )
                if remaining <= 0:
                    warnings.append(
                        "Stopped early because the document extraction allowance was exhausted."
                    )
                    break
                page_stats: dict[str, Any] = {}


                def _do_page(page=page, remaining=remaining, page_stats=page_stats):
                    return ingest_crawled_pages(
                        sdk,
                        [page],
                        initial_warnings=[],
                        visibility=visibility,
                        token_budget=remaining,
                        on_usage=_on_usage,
                        stats_out=page_stats,
                    )

                try:
                    page_result = await ha._run_off_loop(
                        ha._WEBSITE_SEED_EXECUTOR, _do_page
                    )
                except OnboardingSeedError:
                    warnings.append("Skipped one page because it could not be ingested.")
                    continue
                page_results.append(page_result)
                warnings.extend(
                    str(w) for w in (page_result.get("warnings") or ())
                )
                for key in (
                    "points_written",
                    "operators_written",
                    "entities_written",
                    "pages_written",
                ):
                    total_stats[key] = int(total_stats.get(key) or 0) + int(
                        page_stats.get(key) or 0
                    )
                if page_stats.get("budget_unmeasured"):
                    total_stats["budget_unmeasured"] = True
                    warnings.append(
                        "Stopped early because extraction usage could not be measured."
                    )
                    break
                if page_stats.get("budget_exhausted"):
                    total_stats["budget_exhausted"] = True
                    warnings.append(
                        "Stopped early because the document extraction allowance was exhausted."
                    )
                    break
            dirty_roots = list(getattr(sdk, "_dirty_roots", ()) or ())
        finally:
            await asyncio.to_thread(sdk.close)

        if not page_results:
            raise OnboardingSeedError(
                warnings[0] if warnings else "Nothing could be read from that website.",
                code="fetch_failed",
                status_code=502,
            )
        result = merge_page_results(page_results)
        result["warnings"] = list(dict.fromkeys(warnings))
        counts = result.get("counts") or {}
        nodes_written = (
            int(total_stats.get("points_written") or 0)
            + int(total_stats.get("operators_written") or 0)
            + int(total_stats.get("entities_written") or 0)
            + int(total_stats.get("pages_written") or 0)
        )
        await ha._run_off_loop(
            ha._WEBSITE_SEED_EXECUTOR,
            ha._record_write_op,
            scoped_org,
            nodes_written=nodes_written,
        )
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
    org_id = str(scoped_org["org_id"])
    active = _active_job_for_org(org_id, now)
    if active is not None:
        job_id = str(active["job_id"])
        return JSONResponse(
            status_code=202,
            content={
                "job_id": job_id,
                "status": "started",
                "status_url": f"/v1/onboarding/seed-website/{job_id}?org_id={quote(org_id, safe='')}",
            },
        )
    active_count = sum(
        1 for job in _WEBSITE_SEED_JOBS.values() if job.get("status") == "started"
    )
    if active_count >= _MAX_ACTIVE_SEED_JOBS:
        return JSONResponse(
            status_code=429,
            content={"error": _SAFE_ERROR_MESSAGES["busy"], "code": "busy"},
            headers={"Retry-After": "30"},
        )
    job_id = secrets.token_hex(16)
    _WEBSITE_SEED_JOBS[job_id] = {
        "job_id": job_id,
        "org_id": scoped_org["org_id"],
        "graph_id": scoped_org.get("graph_id"),
        "status": "started",
        "created_at": now,
        "result": None,
        "error": None,
        "code": None,
        "status_code": None,
    }
    task = asyncio.get_running_loop().create_task(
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
    _WEBSITE_SEED_TASKS.add(task)
    task.add_done_callback(_WEBSITE_SEED_TASKS.discard)
    return JSONResponse(
        status_code=202,
        content={
            "job_id": job_id,
            "status": "started",
            "status_url": f"/v1/onboarding/seed-website/{job_id}?org_id={quote(org_id, safe='')}",
        },
    )


@router.get("/onboarding/seed-website/{job_id}")
async def website_seed_status(
    job_id: str,
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Poll a website seed job; org-scoped isolation and workspace read guard."""
    job = _WEBSITE_SEED_JOBS.get(job_id)
    if not job or job.get("org_id") != org.get("org_id"):
        raise HTTPException(status_code=404, detail="Job not found")
    _scoped_org, _capabilities, visibility = await _authorize_workspace_access(
        org, "read", _OP, graph_id=job.get("graph_id")
    )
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
            "result": filter_preview_for_visibility(job.get("result"), visibility),
        }
    return {"job_id": job_id, "status": "started"}


__all__ = ["WebsiteSeedRequest", "router"]
