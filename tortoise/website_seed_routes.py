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
import json
import logging
import os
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
_MAX_ACTIVE_SEED_JOBS = 8
_MAX_ACTIVE_SEED_JOBS_PER_ORG = 2
_DEFAULT_ONBOARDING_TOKEN_BUDGET = 120_000
_MAX_ONBOARDING_TOKEN_BUDGET = 1_000_000


def _effective_seed_limits(org_id: str, limits: dict[str, Any]) -> dict[str, Any]:
    """Ensure freshly signed-up orgs have a bounded onboarding token budget.

    Honors any explicit plan ``max_extraction_tokens`` or per-org
    ``TORTOISE_GITHUB_DOCS_TOKEN_LIMITS`` grant (including explicit ``0``).
    When neither is configured, supplies a strictly bounded onboarding budget
    that still passes through ``remaining_document_tokens`` (so real measured
    capture spend is subtracted and ``MeterUnavailable`` still fails closed).
    """
    from tortoise.allowance_gate import ALLOWANCE_KEYS

    key = ALLOWANCE_KEYS["capture_extraction"]
    starter = limits.get("_extraction_is_monthly") is False
    if key in limits and not starter:
        return limits
    if not starter and "_extraction_token_allowance" in limits:
        from tortoise.quota import extraction_overage_available

        if extraction_overage_available(org_id):
            # The armed ledger owns both the included allowance and paid
            # overage; injecting the onboarding default here would cap a paying
            # org at 120k tokens and bypass the wallet.
            return limits
    raw_grants = os.environ.get("TORTOISE_GITHUB_DOCS_TOKEN_LIMITS", "")
    if raw_grants.strip():
        try:
            grants = json.loads(raw_grants)
        except (TypeError, ValueError):
            # Fail closed on malformed grants map, matching remaining_document_tokens.
            return limits
        if not isinstance(grants, dict) or org_id in grants:
            return limits
    raw_default = os.environ.get("TORTOISE_WEBSITE_SEED_TOKEN_BUDGET", "").strip()
    budget = _DEFAULT_ONBOARDING_TOKEN_BUDGET
    if raw_default:
        try:
            parsed = int(raw_default)
        except ValueError:
            budget = 0
        else:
            budget = parsed if 0 <= parsed <= _MAX_ONBOARDING_TOKEN_BUDGET else 0
    # Keep the onboarding grant separate from the shared lifetime ceiling.
    return {**limits, ("_document_token_grant" if starter else key): budget}

_SAFE_ERROR_MESSAGES = {
    "invalid_url": "Enter a full public website URL.",
    "blocked_url": "That address is not public. Enter your public website URL.",
    "fetch_failed": "We could not reach that website. Check the URL and try again.",
    "quota_exceeded": "Your Organization has reached its Business Map limit. Try again later or skip for now.",
    "busy": "The service is busy right now. Try again in a moment, or skip for now.",
    "forbidden": "You do not have permission to change this Organization's Business Map.",
    "not_found": "We could not find that Organization or graph.",
    "server_error": "Something went wrong while reading your website. Try again, or skip for now.",
}

router = APIRouter(prefix="/v1", tags=["onboarding"])

# job_id -> {job_id, org_id, graph_id, graph_namespace, request_key, status,
#            created_at, result, error, code, status_code}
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
    from tortoise.quota import QuotaExceededError

    status = getattr(exc, "status_code", None)
    status = int(status) if isinstance(status, int) and 400 <= status < 600 else 500
    if isinstance(exc, PermissionError) and status == 500:
        status = 403
    if isinstance(exc, QuotaExceededError) or status == 402:
        code = "quota_exceeded"
        status = 402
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
        if (
            job.get("status") in ("completed", "failed")
            and now - float(job.get("created_at") or now) >= _JOB_EVICT_S
        ):
            _WEBSITE_SEED_JOBS.pop(jid, None)


def _active_job_for(
    org_id: str, graph_namespace: Any, request_key: tuple[str, tuple[str, ...], int]
) -> tuple[dict[str, Any] | None, bool]:
    """Return (active job on this org+graph, whether its request matches)."""
    for job in _WEBSITE_SEED_JOBS.values():
        if (
            job.get("status") == "started"
            and job.get("org_id") == org_id
            and job.get("graph_namespace") == graph_namespace
        ):
            return job, job.get("request_key") == request_key
    return None, False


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
    total_stats: dict[str, Any] = {}

    def _crawl():
        return crawl_website_pages(
            url=url, extra_urls=extra_urls, max_pages=max_pages
        )

    def _on_usage(model, prompt_tokens, completion_tokens):
        record_capture_usage(
            org_id,
            calls=1,
            cost_usd=float(getattr(model, "last_cost_usd", 0.0) or 0.0),
            tokens_in=prompt_tokens,
            tokens_out=completion_tokens,
        )

    async def _audit_committed_pages() -> None:
        """Audit pages an aborted job already committed before it failed."""
        pages_written = int(total_stats.get("pages_written") or 0)
        entities_written = int(total_stats.get("entities_written") or 0)
        if not (pages_written or entities_written):
            return
        try:
            await ha._async_audit(
                request,
                org_id,
                _OP,
                resource_type="onboarding_seed_website",
                actor_user_id=scoped_org.get("actor_user_id"),
                detail={
                    "pages": pages_written,
                    "entities": entities_written,
                    "partial": True,
                },
            )
        except Exception:
            logger.warning("seed partial audit failed (job=%s)", job_id, exc_info=True)

    try:
        pages, crawl_warnings = await ha._run_off_loop(
            ha._WEBSITE_SEED_EXECUTOR, _crawl
        )
        limits = await ha._resolve_org_limits_off_loop(org_id)
        effective_limits = _effective_seed_limits(org_id, limits)
        sdk = await _data_sdk_for_route(scoped_org, op=_OP)
        page_results: list[dict[str, Any]] = []
        warnings: list[str] = list(crawl_warnings)
        dirty_roots: list[str] = []
        try:
            for page in pages:
                await ha._check_org_limit_off_loop(
                    scoped_org, "documents", op=f"{_OP}.documents", sdk=sdk
                )
                await ha._check_org_limit_off_loop(
                    scoped_org, "points", op=f"{_OP}.limit", sdk=sdk
                )
                await ha._run_off_loop(
                    ha._WEBSITE_SEED_EXECUTOR, enforce_cohort_cost_cap, scoped_org
                )
                remaining = await ha._run_off_loop(
                    ha._WEBSITE_SEED_EXECUTOR,
                    remaining_document_tokens,
                    org_id,
                    effective_limits,
                )
                page_stats: dict[str, Any] = {}
                page_budget = max(0, int(remaining))

                def _do_page(page=page, remaining=page_budget, page_stats=page_stats):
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
                finally:
                    for key in (
                        "points_written",
                        "operators_written",
                        "entities_written",
                        "pages_written",
                    ):
                        total_stats[key] = int(total_stats.get(key) or 0) + int(
                            page_stats.get(key) or 0
                        )
                page_results.append(page_result)
                warnings.extend(
                    str(w) for w in (page_result.get("warnings") or ())
                )
                if page_stats.get("budget_unmeasured"):
                    warnings.append(
                        "Saved a page from your website, but could not measure extraction usage yet."
                    )
                    break
            dirty_roots = list(getattr(sdk, "_dirty_roots", ()) or ())
        finally:
            dirty_roots = list(getattr(sdk, "_dirty_roots", ()) or dirty_roots)
            await asyncio.to_thread(sdk.close)
            nodes_written = (
                int(total_stats.get("points_written") or 0)
                + int(total_stats.get("operators_written") or 0)
                + int(total_stats.get("entities_written") or 0)
                + int(total_stats.get("pages_written") or 0)
            )
            if nodes_written:
                try:
                    await ha._run_off_loop(
                        ha._WEBSITE_SEED_EXECUTOR,
                        ha._record_write_op,
                        scoped_org,
                        nodes_written=nodes_written,
                    )
                except Exception:
                    logger.warning("seed write-op metering failed", exc_info=True)
            if dirty_roots:
                try:
                    dream_ns = (
                        scoped_org.get("graph_namespace")
                        if scoped_org.get("graph_id")
                        else None
                    )
                    ha._enqueue_dream(
                        scoped_org["org_id"],
                        dirty_roots,
                        graph_namespace=dream_ns,
                        record_tenant=ha._dream_record_tenant(scoped_org, dream_ns),
                        default_graph_name=ha._default_graph_name(scoped_org),
                    )
                except Exception:
                    logger.warning("seed dream enqueue failed", exc_info=True)

        if not page_results:
            raise OnboardingSeedError(
                warnings[0] if warnings else "Nothing could be read from that website.",
                code="fetch_failed",
                status_code=502,
            )
        entity_buckets: dict[str, str] = {}
        for page_result in page_results:
            for eid, bucket in (page_result.get("_entity_buckets") or {}).items():
                entity_buckets.setdefault(str(eid), str(bucket))
        result = merge_page_results(page_results)
        result["warnings"] = list(dict.fromkeys(warnings))
        counts = result.get("counts") or {}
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
        _finish_job(
            job_id,
            status="completed",
            result=result,
            entity_buckets=entity_buckets,
        )
    except OnboardingSeedError as exc:
        await _audit_committed_pages()
        _finish_job(job_id, status="failed", **_safe_error(exc))
    except Exception as exc:
        err = _error_for_exception(exc)
        if err["status_code"] < 500:
            logger.warning(
                "website seed job refused (job=%s code=%s)", job_id, err["code"]
            )
        else:
            logger.exception("website seed job failed (job=%s)", job_id)
        await _audit_committed_pages()
        _finish_job(job_id, status="failed", **err)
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

    request_key = (primary, tuple(extras), cap)
    now = time.time()
    _prune_jobs(now)
    org_id = str(scoped_org["org_id"])
    active, same_request = _active_job_for(
        org_id, scoped_org.get("graph_namespace"), request_key
    )
    if active is not None:
        if not same_request:
            return JSONResponse(
                status_code=409,
                content={"error": _SAFE_ERROR_MESSAGES["busy"], "code": "busy"},
                headers={"Retry-After": "30"},
            )
        job_id = str(active["job_id"])
        return JSONResponse(
            status_code=202,
            content={
                "job_id": job_id,
                "status": "started",
                "status_url": f"/v1/onboarding/seed-website/{job_id}?org_id={quote(org_id, safe='')}",
            },
        )
    org_active_count = sum(
        1
        for job in _WEBSITE_SEED_JOBS.values()
        if job.get("status") == "started" and job.get("org_id") == org_id
    )
    if org_active_count >= _MAX_ACTIVE_SEED_JOBS_PER_ORG:
        return JSONResponse(
            status_code=429,
            content={"error": _SAFE_ERROR_MESSAGES["busy"], "code": "busy"},
            headers={"Retry-After": "30"},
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
        "graph_namespace": scoped_org.get("graph_namespace"),
        "request_key": request_key,
        "status": "started",
        "created_at": now,
        "result": None,
        "error": None,
        "code": None,
        "status_code": None,
    }
    from tortoise.retrieval_metering import run_metered_coro

    task = asyncio.get_running_loop().create_task(
        run_metered_coro(
            scoped_org.get("org_id"),
            _run_seed_job,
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

    def _on_done(done: asyncio.Task, jid: str = job_id) -> None:
        _WEBSITE_SEED_TASKS.discard(done)
        job = _WEBSITE_SEED_JOBS.get(jid)
        if job is not None and job.get("status") == "started":
            _finish_job(
                jid,
                status="failed",
                code="busy",
                status_code=503,
                error=_SAFE_ERROR_MESSAGES["busy"],
            )

    task.add_done_callback(_on_done)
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
    scoped_org, _capabilities, visibility = await _authorize_workspace_access(
        org, "read", _OP, graph_id=job.get("graph_id")
    )
    if scoped_org.get("graph_id") != job.get("graph_id") or (
        job.get("graph_namespace") is not None
        and scoped_org.get("graph_namespace") != job.get("graph_namespace")
    ):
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
            "result": filter_preview_for_visibility(
                job.get("result"),
                visibility,
                entity_buckets=job.get("entity_buckets"),
            ),
        }
    return {"job_id": job_id, "status": "started"}


__all__ = ["WebsiteSeedRequest", "router"]
