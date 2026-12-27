"""Adapted Extractor v4 document-mode impact analysis for GitHub issues (#1843).

The deterministic GitHub issue sync (``github_indexer.GitHubIndexer``) stays
object/event/source-only and ungated.  This module adds the optional epistemic
layer on top of it: eligible issues are formatted into a redacted document and
run through the shared Extractor v4 document pipeline
(``sdk._extract_session_v2(..., extract_mode="document", source_url=...)``),
which maps Subjects, Objects, Events, Points and Relations/Operators through
S2/S2.2/S2.3/S3/S5.  Extraction is fail-soft: no LLM key, a disabled org
toggle, or an exhausted Ingest-token allowance stops the batch cleanly without
touching deterministic sync or the walk cursor.

Raw issue bodies are only formatted into the transient extraction input; they
are never written to :Object/:Event/:Source (#3998).  The per-issue extraction
fingerprint is a hash over the redacted formatted document and is recorded on
the issue :Source as ``issueAnalysisHash``.
"""
from __future__ import annotations

import contextlib
import logging
import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from tortoise import github_map
from tortoise.ep_visibility import internal_entity_read_scope
from tortoise.ids import content_hash as _content_hash
from tortoise.quota import QuotaCheckError, QuotaExceededError, enforce_org_limit
from tortoise.security import redact_secrets

logger = logging.getLogger(__name__)

#: An issue needs at least this many meaningful body characters after
#: whitespace/HTML-comment/boilerplate trimming to be worth an LLM pass.
MIN_ISSUE_BODY_CHARS = 40

#: Automation logins that are skipped even when GitHub omits the ``[bot]``
#: suffix (dependabot/renovate account names have varied over time).
KNOWN_BOT_LOGINS = frozenset({
    "dependabot",
    "dependabot-preview",
    "renovate",
    "github-actions",
    "github-actions-bot",
    "codecov",
    "snyk-bot",
    "snyk-io",
    "greenkeeper",
    "mergify",
    "stale",
    "imgbot",
    "allcontributors",
    "pre-commit-ci",
    "whitesource",
    "deepsource",
    "sonarcloud",
    "netlify",
    "vercel",
})

WINDOW_MODE_DAYS = "days"
WINDOW_MODE_LIFETIME = "lifetime"
WINDOW_MODES = (WINDOW_MODE_DAYS, WINDOW_MODE_LIFETIME)
DEFAULT_WINDOW_MODE = WINDOW_MODE_DAYS
DEFAULT_WINDOW_DAYS = 90
MIN_WINDOW_DAYS = 1
MAX_WINDOW_DAYS = 3650

#: #14277 document-mode token fits (cold arm, docs/evidence/14277-extractor-cost):
#: ``tokens_in = 45,503 + 2.159 * T`` and ``tokens_out = 22,802 + 0.180 * T``,
#: where T is the document's own token count.
DOC_TOKENS_IN_BASE = 45_503
DOC_TOKENS_IN_PER_DOC_TOKEN = 2.159
DOC_TOKENS_OUT_BASE = 22_802
DOC_TOKENS_OUT_PER_DOC_TOKEN = 0.180

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HR_RE = re.compile(r"^[-*_=]{3,}$")
_HEADING_RE = re.compile(r"^#{1,6}\s*")
_LIST_RE = re.compile(r"^[-*+]\s*(\[[ xX]\]\s*)?")
_QUOTE_RE = re.compile(r"^>\s*")

_BOILERPLATE_LINES = frozenset({
    "describe the bug",
    "bug description",
    "describe the problem",
    "steps to reproduce",
    "to reproduce",
    "reproduction steps",
    "expected behavior",
    "expected behaviour",
    "actual behavior",
    "actual behaviour",
    "additional context",
    "additional information",
    "screenshots",
    "environment",
    "version",
    "related",
    "acceptance criteria",
    "description",
    "context",
    "summary",
    "todo",
    "tbd",
    "n/a",
    "na",
    "none",
    "no response",
    "nothing",
    "...",
})

_BOILERPLATE_PHRASES = (
    "a clear and concise description of what the bug is",
    "a clear and concise description of what you expected to happen",
    "add any other context about the problem here",
    "if applicable, add screenshots to help explain your problem",
)


def _unpack_entry(entry: Any, default_repo: str | None) -> tuple[str, dict]:
    """Return ``(repo, issue)`` for a raw issue, a ``(repo, issue)`` tuple, or
    a ``{"repo": ..., "issue": ...}`` wrapper."""
    if isinstance(entry, (tuple, list)) and len(entry) == 2:
        repo, issue = entry
        return str(repo or default_repo or ""), issue if isinstance(issue, Mapping) else {}
    if isinstance(entry, Mapping) and isinstance(entry.get("issue"), Mapping):
        repo = entry.get("repo") or default_repo or ""
        return str(repo), dict(entry["issue"])
    if isinstance(entry, Mapping):
        repo = default_repo
        if not repo:
            raw_repo = entry.get("_repo") or entry.get("repo")
            if isinstance(raw_repo, str):
                repo = raw_repo
        if not repo:
            url = str(entry.get("html_url") or "")
            marker = "github.com/"
            if marker in url:
                tail = url.split(marker, 1)[1]
                parts = tail.split("/")
                if len(parts) >= 2 and parts[0] and parts[1]:
                    repo = f"{parts[0]}/{parts[1]}"
        return str(repo or ""), dict(entry)
    return str(default_repo or ""), {}


def _issue_html_url(issue: Mapping, repo: str) -> str:
    n = github_map._norm_issue(dict(issue))
    url = str(n.get("url") or "").strip()
    if url:
        return url
    number = n.get("number")
    if repo and number:
        return f"https://github.com/{repo}/issues/{number}"
    return ""


def _is_bot_author(author: str) -> bool:
    login = (author or "").strip().casefold()
    if not login:
        return False
    if login.endswith("[bot]"):
        return True
    return login in KNOWN_BOT_LOGINS


def _is_pull_request(issue: Mapping) -> bool:
    if issue.get("pull_request") is not None:
        return True
    url = str(issue.get("html_url") or issue.get("url") or "")
    return "/pull/" in url


def _meaningful_body_text(body: str) -> str:
    text = _HTML_COMMENT_RE.sub(" ", body or "")
    kept: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        plain = _HEADING_RE.sub("", line)
        plain = _LIST_RE.sub("", plain)
        plain = _QUOTE_RE.sub("", plain)
        plain = plain.strip().strip("*_`>").strip().rstrip(":").strip()
        if not plain:
            continue
        if _HR_RE.fullmatch(plain):
            continue
        low = plain.casefold()
        if low in _BOILERPLATE_LINES:
            continue
        replaced = False
        for phrase in _BOILERPLATE_PHRASES:
            if phrase in low:
                plain = re.sub(re.escape(phrase), " ", plain, flags=re.I)
                replaced = True
        if replaced:
            plain = " ".join(plain.split())
            if not plain or plain.casefold() in _BOILERPLATE_LINES:
                continue
        kept.append(plain)
    return " ".join(" ".join(kept).split())


def _body_is_trivial(body: str) -> bool:
    return len(_meaningful_body_text(body)) < MIN_ISSUE_BODY_CHARS


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif value:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _resolve_now(now: Any) -> datetime:
    parsed = _parse_dt(now)
    return parsed if parsed is not None else datetime.now(UTC)


def validate_window_settings(window_mode: str, window_days: int) -> tuple[str, int]:
    """Strictly validate the org window settings (same rules as the PATCH API)."""
    if not isinstance(window_mode, str) or window_mode not in WINDOW_MODES:
        raise ValueError(
            "github_issues_analysis_window_mode must be 'days' or 'lifetime'")
    if type(window_days) is not int or not (
            MIN_WINDOW_DAYS <= window_days <= MAX_WINDOW_DAYS):
        raise ValueError(
            "github_issues_analysis_window_days must be an integer between "
            f"{MIN_WINDOW_DAYS} and {MAX_WINDOW_DAYS}")
    return window_mode, window_days


def _window_allows(issue: Mapping, *, window_mode: str, window_days: int,
                   now: datetime) -> bool:
    if window_mode == WINDOW_MODE_LIFETIME:
        return True
    n = github_map._norm_issue(dict(issue))
    state = str(n.get("state") or "open").strip().lower()
    if state == "open":
        return True
    updated = _parse_dt(n.get("updated_at"))
    if updated is None:
        return False
    return updated >= now - timedelta(days=int(window_days))


def format_issue_document(issue: Mapping, repo: str = "") -> str:
    """Format one issue into the redacted document the extractor reads.

    The returned text is the transient extraction input only; callers never
    persist it on :Object/:Event/:Source (#3998).
    """
    if not repo:
        _rp, issue = _unpack_entry(issue, None)
        repo = _rp
    n = github_map._norm_issue(dict(issue))

    def _scrub(value: object) -> str:
        text, _ = redact_secrets("" if value is None else str(value))
        return text

    body = str(n.get("body") or "")
    scrubbed_body, _ = redact_secrets(body)
    header = [
        f"Repository: {_scrub(repo)}",
        f"Issue: #{n['number']}",
        f"Title: {_scrub(n['title'])}",
        f"State: {n['state']}",
    ]
    labels = n.get("labels") or []
    if labels:
        header.append("Labels: " + ", ".join(_scrub(x) for x in labels))
    assignees = n.get("assignees") or []
    if assignees:
        header.append("Assignees: " + ", ".join(_scrub(x) for x in assignees))
    return "\n".join(header) + "\n\n" + scrubbed_body.strip() + "\n"


def issue_content_hash(issue: Mapping, repo: str = "") -> str:
    """Stable hash over the redacted formatted issue document."""
    return _content_hash(format_issue_document(issue, repo))


def _source_url_for(issue: Mapping, repo: str) -> str:
    return _issue_html_url(issue, repo)


def _get_entity_props(sdk: Any, url: str) -> dict:
    getter = getattr(sdk, "get_entity", None)
    if not callable(getter):
        return {}
    try:
        try:
            with internal_entity_read_scope():
                ent = getter(url, cache_only=True)
        except TypeError:
            ent = getter(url)
    except Exception:
        return {}
    if not isinstance(ent, Mapping):
        return {}
    if ent.get("url") or ent.get("id") or ent.get("issueAnalysisHash"):
        return dict(ent)
    return {}


def _load_stored_hashes(sdk: Any, proj: Any, urls: Iterable[str]) -> dict[str, str]:
    url_list = sorted({u for u in urls if u})
    if not url_list:
        return {}
    p = proj
    if p is None and sdk is not None:
        try:
            p = sdk._get_proj()
        except Exception:
            p = None
    out: dict[str, str] = {}
    if p is not None:
        try:
            rows = p.g.ro_query(
                "MATCH (s:Source) WHERE s.url IN $urls "
                "RETURN s.url, s.issueAnalysisHash",
                params={"urls": url_list},
            ).result_set
            for url, h in rows or ():
                if isinstance(url, str) and isinstance(h, str) and h:
                    out[url] = h
            return out
        except Exception:
            logger.debug("issue analysis hash lookup fell back to per-source reads")
    if sdk is not None:
        for url in url_list:
            props = _get_entity_props(sdk, url)
            h = props.get("issueAnalysisHash") if props else None
            if isinstance(h, str) and h:
                out[url] = h
    return out


def _stored_hash_for(issue: Mapping, repo: str, *, stored_hash: str | None = None,
                     stored_hashes: Mapping[str, str] | None = None,
                     sdk: Any = None, proj: Any = None) -> str | None:
    if isinstance(stored_hash, str) and stored_hash:
        return stored_hash
    if isinstance(issue, Mapping):
        for _k in ("contentHash", "content_hash", "previously_extracted_hash"):
            _v = issue.get(_k)
            if isinstance(_v, str) and _v:
                return _v
    url = _source_url_for(issue, repo)
    if stored_hashes is not None:
        found = stored_hashes.get(url) if url else None
        return found if isinstance(found, str) and found else None
    if url:
        loaded = _load_stored_hashes(sdk, proj, [url])
        if loaded.get(url):
            return loaded[url]
        if sdk is not None:
            props = _get_entity_props(sdk, url)
            h = props.get("issueAnalysisHash") if props else None
            if isinstance(h, str) and h:
                return h
    return None


def classify_issue(
    issue: Mapping,
    *,
    repo: str = "",
    window_mode: str = DEFAULT_WINDOW_MODE,
    window_days: int = DEFAULT_WINDOW_DAYS,
    now: Any = None,
    stored_hash: str | None = None,
    stored_hashes: Mapping[str, str] | None = None,
    sdk: Any = None,
    proj: Any = None,
) -> tuple[str, str]:
    """Return ``(skip_reason, content_hash)`` where skip_reason is one of
    ``eligible`` / ``skipped_filter`` / ``skipped_window`` / ``skipped_unchanged``.
    """
    window_mode, window_days = validate_window_settings(window_mode, window_days)
    if not isinstance(issue, Mapping) or not issue:
        return "skipped_filter", ""
    if _is_pull_request(issue):
        return "skipped_filter", ""
    n = github_map._norm_issue(dict(issue))
    if not n.get("title") or not n.get("number"):
        return "skipped_filter", ""
    if _is_bot_author(str(n.get("author") or "")):
        return "skipped_filter", ""
    if _body_is_trivial(str(n.get("body") or "")):
        return "skipped_filter", ""
    if not _window_allows(issue, window_mode=window_mode,
                          window_days=window_days, now=_resolve_now(now)):
        return "skipped_window", ""
    ch = issue_content_hash(issue, repo)
    prev = _stored_hash_for(
        issue, repo, stored_hash=stored_hash, stored_hashes=stored_hashes,
        sdk=sdk, proj=proj)
    if prev and prev == ch:
        return "skipped_unchanged", ch
    return "eligible", ch


def is_issue_eligible(
    issue: Mapping,
    repo: str = "",
    *,
    window_mode: str = DEFAULT_WINDOW_MODE,
    window_days: int = DEFAULT_WINDOW_DAYS,
    mode: str | None = None,
    days: int | None = None,
    now: Any = None,
    previously_extracted_hash: str | None = None,
    stored_hash: str | None = None,
    stored_hashes: Mapping[str, str] | None = None,
    settings: Mapping | None = None,
    sdk: Any = None,
    proj: Any = None,
) -> bool:
    """Pre-filter one issue for impact analysis.

    Skips pull requests, bot authors, trivial bodies, issues outside the
    lookback window, and issues whose computed contentHash matches the
    previously extracted hash (0 tokens on unchanged re-polls).
    """
    if settings:
        if "github_issues_analysis_window_mode" in settings:
            window_mode = settings["github_issues_analysis_window_mode"]
        if "github_issues_analysis_window_days" in settings:
            window_days = settings["github_issues_analysis_window_days"]
    if mode is not None:
        window_mode = mode
    if days is not None:
        window_days = days
    reason, _ = classify_issue(
        issue, repo=repo, window_mode=window_mode,
        window_days=window_days, now=now,
        stored_hash=previously_extracted_hash or stored_hash,
        stored_hashes=stored_hashes, sdk=sdk, proj=proj)
    return reason == "eligible"


def classify_issue_entries(
    sdk: Any,
    issues: Iterable | None,
    *,
    repo: str | None = None,
    window_mode: str = DEFAULT_WINDOW_MODE,
    window_days: int = DEFAULT_WINDOW_DAYS,
    now: Any = None,
    stored_hashes: Mapping[str, str] | None = None,
) -> list[dict]:
    """Return eligible entries from ``issues`` without spending tokens.

    Includes the stored-hash check so unchanged issues never enter the
    server-owned pending retry queue after an analysis failure.
    """
    window_mode, window_days = validate_window_settings(window_mode, window_days)
    entries = _prepare_entries(issues, repo)
    if stored_hashes is None:
        urls = [_issue_html_url(iss, rp) for rp, iss in entries]
        stored_hashes = _load_stored_hashes(sdk, None, urls)
    out: list[dict] = []
    for rp, iss in entries:
        reason, _ = classify_issue(
            iss, repo=rp, window_mode=window_mode, window_days=window_days,
            now=now, stored_hashes=stored_hashes, sdk=sdk)
        if reason != "eligible":
            continue
        n = github_map._norm_issue(dict(iss))
        num = n.get("number")
        if type(num) is not int or not (1 <= num <= 10_000_000):
            continue
        out.append({"repo": rp, "number": num,
                    "url": _issue_html_url(iss, rp)})
    return out


def estimate_document_ingest_tokens(text: str) -> int:
    """Estimated Ingest tokens for one document-mode extraction (#14277)."""
    doc_tokens = max(1, math.ceil(len(text or "") / 4))
    tokens_in = (DOC_TOKENS_IN_BASE
                 + DOC_TOKENS_IN_PER_DOC_TOKEN * doc_tokens)
    tokens_out = (DOC_TOKENS_OUT_BASE
                  + DOC_TOKENS_OUT_PER_DOC_TOKEN * doc_tokens)
    return math.ceil(tokens_in + tokens_out)


def _remaining_tokens(org_id: str | None, limits: Mapping | None) -> int | None:
    resolved_org = org_id or (limits or {}).get("org_id")
    if resolved_org:
        from tortoise.document_budget import remaining_document_tokens
        try:
            return int(remaining_document_tokens(str(resolved_org),
                                                 dict(limits or {})))
        except Exception:
            return 0
    if limits and "max_extraction_tokens" in limits:
        raw = limits.get("max_extraction_tokens")
        if type(raw) is int:
            # A configured zero/negative allowance is EXHAUSTED, not unlimited.
            return max(0, raw)
        # Explicit null / unreadable cap is fail-closed (0).
        return 0
    return None


def _apply_settings(settings: Mapping | None, enabled: bool,
                    window_mode: str, window_days: int) -> tuple[bool, str, int]:
    if not settings:
        return enabled, window_mode, window_days
    if "github_issues_analysis_enabled" in settings:
        enabled = settings["github_issues_analysis_enabled"]
    if "github_issues_analysis_window_mode" in settings:
        window_mode = settings["github_issues_analysis_window_mode"]
    if "github_issues_analysis_window_days" in settings:
        window_days = settings["github_issues_analysis_window_days"]
    if type(enabled) is not bool:
        enabled = bool(enabled)
    return enabled, window_mode, window_days


def _prepare_entries(issues: Iterable | None, repo: str | None) -> list[tuple[str, dict]]:
    entries: list[tuple[str, dict]] = []
    if isinstance(issues, Mapping):
        issues = [issues]
    for raw in issues or ():
        entries.append(_unpack_entry(raw, repo))
    return entries


def estimate_issue_analysis_tokens(
    issues: Iterable | None = None,
    *,
    repo: str | None = None,
    sdk: Any = None,
    proj: Any = None,
    org_id: str | None = None,
    limits: Mapping | None = None,
    enabled: bool = True,
    window_mode: str = DEFAULT_WINDOW_MODE,
    window_days: int = DEFAULT_WINDOW_DAYS,
    mode: str | None = None,
    days: int | None = None,
    now: Any = None,
    settings: Mapping | None = None,
    stored_hashes: Mapping[str, str] | None = None,
) -> dict:
    """Pre-sync Ingest token estimate for a set of GitHub issues (#1843)."""
    enabled, window_mode, window_days = _apply_settings(
        settings, enabled, window_mode, window_days)
    if mode is not None:
        window_mode = mode
    if days is not None:
        window_days = days
    window_mode, window_days = validate_window_settings(window_mode, window_days)
    entries = _prepare_entries(issues, repo)
    if stored_hashes is None:
        urls = [_issue_html_url(iss, rp) for rp, iss in entries]
        stored_hashes = _load_stored_hashes(sdk, proj, urls)
    counts = {
        "eligible_issues": 0,
        "skipped_window": 0,
        "skipped_filter": 0,
        "skipped_unchanged": 0,
    }
    estimated = 0
    for rp, iss in entries:
        reason, _ch = classify_issue(
            iss, repo=rp, window_mode=window_mode,
            window_days=window_days, now=now,
            stored_hashes=stored_hashes, sdk=sdk, proj=proj)
        if reason == "eligible":
            counts["eligible_issues"] += 1
            estimated += estimate_document_ingest_tokens(
                format_issue_document(iss, rp))
        elif reason == "skipped_window":
            counts["skipped_window"] += 1
        elif reason == "skipped_unchanged":
            counts["skipped_unchanged"] += 1
        else:
            counts["skipped_filter"] += 1
    remaining = _remaining_tokens(org_id, limits)
    return {
        "eligible_issues": counts["eligible_issues"],
        "skipped_window": counts["skipped_window"],
        "skipped_filter": counts["skipped_filter"],
        "skipped_unchanged": counts["skipped_unchanged"],
        "estimated_ingest_tokens": int(estimated),
        "remaining_ingest_tokens": int(remaining) if remaining is not None else 0,
    }


def _extractor_available(model_override: Any = None) -> bool:
    if model_override is not None:
        return True
    try:
        from tortoise.model_adapters import resolve_extractor_provider
        from tortoise.sdk import _session_llm_mock_enabled
        if _session_llm_mock_enabled():
            return True
        return resolve_extractor_provider()[0] is not None
    except Exception:
        return False


def _ensure_issue_source(sdk: Any, url: str) -> None:
    if not url:
        return
    if _get_entity_props(sdk, url):
        return
    creator = getattr(sdk, "_create_source", None)
    if callable(creator):
        try:
            creator(url, "github_issue")
            return
        except Exception as exc:
            # Log only the exception class: message/url may carry redacted
            # issue text (CodeQL clear-text-logging surface).
            logger.debug("issue source create failed (%s)",
                         type(exc).__name__)
    register = getattr(sdk, "register_source", None)
    if callable(register):
        try:
            register(url, "github_issue")
        except Exception as exc:
            logger.debug("issue register_source failed (%s)",
                         type(exc).__name__)


def _record_analysis_hash(sdk: Any, url: str, hash_value: str, at_iso: str) -> bool:
    if not url or not hash_value:
        return False
    updater = getattr(sdk, "update_knowledge", None)
    if not callable(updater):
        return False
    try:
        result = updater(
            url, issueAnalysisHash=hash_value, issueAnalysisAt=at_iso)
        return (isinstance(result, dict)
                and result.get("issueAnalysisHash") == hash_value)
    except Exception as exc:
        logger.warning("issue analysis hash record failed (%s)",
                       type(exc).__name__)
        return False


def _resolve_points_and_limits(
        resolved_org: str | None,
        limits: Mapping | None) -> tuple[dict | None, dict]:
    """Return ``(points_limits, limits)`` for the quota gates.

    Fail-closed on a resolver fault for a configured org (carry ``org_id``
    with no limit keys so ``enforce_org_limit`` refuses); an absent org record
    is a lookup miss with no configured cap to enforce.
    """
    points_limits: dict | None = None
    out_limits: dict = dict(limits or {})
    if limits and "max_points" in limits:
        points_limits = dict(limits)
    elif resolved_org:
        try:
            from tortoise.quota import resolve_org_limits
            resolved = resolve_org_limits(resolved_org)
            points_limits = resolved
            if not out_limits:
                out_limits = resolved
        except Exception as _lim_exc:
            from tortoise.quota import OrgNotFoundError
            if not isinstance(_lim_exc, OrgNotFoundError):
                logger.warning(
                    "issue analysis limits resolve failed (org=%s); points "
                    "quota will fail closed", resolved_org, exc_info=True)
                points_limits = {"org_id": resolved_org}
                if not out_limits:
                    out_limits = {"org_id": resolved_org}
    return points_limits, out_limits


def analysis_preflight(
    sdk: Any, *, org_id: str | None = None, limits: Mapping | None = None,
    model_override: Any = None,
) -> tuple[bool, bool, dict, dict | None]:
    """Cheap pre-flight mirroring the gates extract_issue_batch enforces.

    Returns ``(can_run, quota_hit, limits, points_limits)``. The hosted
    pending-retry path uses it so a run that cannot spend anything (budget 0,
    no extractor key, points cap, cohort cap) skips the per-issue GitHub
    fetches that would only be deferred again.
    """
    resolved_org = org_id or (limits or {}).get("org_id")
    if isinstance(resolved_org, str):
        resolved_org = resolved_org.strip() or None
    points_limits, out_limits = _resolve_points_and_limits(
        resolved_org, limits)
    if sdk is None or not hasattr(sdk, "_extract_session_v2"):
        return False, False, out_limits, points_limits
    if not _extractor_available(model_override):
        return False, False, out_limits, points_limits
    remaining = _remaining_tokens(resolved_org, out_limits)
    if remaining is not None and remaining <= 0:
        return False, False, out_limits, points_limits
    if points_limits is not None:
        try:
            enforce_org_limit(points_limits, "points", sdk=sdk)
        except QuotaExceededError:
            return False, True, out_limits, points_limits
        except QuotaCheckError:
            logger.warning(
                "issue analysis points quota check failed (org=%s); failing "
                "closed", resolved_org)
            return False, False, out_limits, points_limits
    if resolved_org:
        try:
            from tortoise.cohort_cost import enforce_cohort_cost_cap
            enforce_cohort_cost_cap({
                "org_id": resolved_org, **dict(out_limits or {})})
        except QuotaExceededError:
            return False, True, out_limits, points_limits
        except Exception:
            # Cohort resolution/cap faults fail CLOSED: defer rather than
            # spend past an unverified spend ceiling.
            logger.warning("issue analysis cohort cost cap check failed",
                           exc_info=True)
            return False, False, out_limits, points_limits
    return True, False, out_limits, points_limits


def extract_issue_batch(
    *args: Any,
    sdk: Any = None,
    issues: Iterable | None = None,
    repo: str | None = None,
    org_id: str | None = None,
    limits: Mapping | None = None,
    enabled: bool = True,
    window_mode: str = DEFAULT_WINDOW_MODE,
    window_days: int = DEFAULT_WINDOW_DAYS,
    mode: str | None = None,
    days: int | None = None,
    now: Any = None,
    settings: Mapping | None = None,
    model_override: Any = None,
    piece_chars: int | None = None,
    max_issues: int | None = None,
    on_progress: Callable[[], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    stored_hashes: Mapping[str, str] | None = None,
) -> dict:
    """Extract the business map from a batch of GitHub issues (#1843).

    Deterministic Object/Event/Source sync is the caller's prerequisite and is
    never gated here.  This function only spends extraction tokens on eligible
    issues, records each success's ``issueAnalysisHash`` on its :Source, and
    returns honest counters.  Fail-soft by construction: disabled, no LLM key,
    exhausted budget, or a per-issue failure stops/continues cleanly without
    raising out of the batch.
    """
    # Accept (sdk, issues), (issues, sdk) or (issues, sdk=...) call orders.
    leftover: list[Any] = list(args)
    if sdk is None:
        for _i, _cand in enumerate(leftover):
            if hasattr(_cand, "_extract_session_v2"):
                sdk = leftover.pop(_i)
                break
    if issues is None and leftover:
        issues = leftover.pop(0)
    if leftover:
        raise TypeError("extract_issue_batch: too many positional arguments")

    enabled, window_mode, window_days = _apply_settings(
        settings, enabled, window_mode, window_days)
    if mode is not None:
        window_mode = mode
    if days is not None:
        window_days = days
    window_mode, window_days = validate_window_settings(window_mode, window_days)
    resolved_org = org_id or (limits or {}).get("org_id")
    if isinstance(resolved_org, str):
        resolved_org = resolved_org.strip() or None

    result = {
        "issues_analyzed": 0,
        "issues_skipped_window": 0,
        "issues_skipped_filter": 0,
        "issues_skipped_unchanged": 0,
        "issues_pending_budget": 0,
        "analysis_tokens_used": 0,
        "issues_failed": 0,
        "quota_hit": False,
        "pending_issues": [],
        "errors": [],
    }
    entries = _prepare_entries(issues, repo)
    if stored_hashes is None:
        urls = [_issue_html_url(iss, rp) for rp, iss in entries]
        stored_hashes = _load_stored_hashes(sdk, None, urls)

    eligible: list[tuple[str, dict, str, str]] = []

    def _pending_entry(rp: str, iss: dict, *, failed: bool = False) -> dict:
        n = github_map._norm_issue(dict(iss))
        entry = {"repo": rp, "number": n.get("number"),
                 "url": _issue_html_url(iss, rp)}
        if failed:
            entry["failed"] = True
        return entry

    for rp, iss in entries:
        reason, ch = classify_issue(
            iss, repo=rp, window_mode=window_mode,
            window_days=window_days, now=now,
            stored_hashes=stored_hashes, sdk=sdk)
        if reason == "eligible":
            url = _issue_html_url(iss, rp)
            eligible.append((rp, iss, url, ch))
        elif reason == "skipped_window":
            result["issues_skipped_window"] += 1
        elif reason == "skipped_unchanged":
            result["issues_skipped_unchanged"] += 1
        else:
            result["issues_skipped_filter"] += 1

    if max_issues is not None and max_issues >= 0 and len(eligible) > max_issues:
        overflow = eligible[max_issues:]
        eligible = eligible[:max_issues]
        result["issues_pending_budget"] += len(overflow)
        result["pending_issues"].extend(
            _pending_entry(o[0], o[1]) for o in overflow)

    def _defer_all() -> None:
        result["issues_pending_budget"] += len(eligible)
        result["pending_issues"].extend(
            _pending_entry(e[0], e[1]) for e in eligible)

    if not enabled:
        _defer_all()
        return result
    can_run, quota_hit, limits, points_limits = analysis_preflight(
        sdk, org_id=resolved_org, limits=limits,
        model_override=model_override)
    if quota_hit:
        result["quota_hit"] = True
    if not can_run:
        _defer_all()
        return result

    try:
        from tortoise.extractor_v2 import build_master_list
        master = build_master_list(sdk)
    except Exception:
        # A graph-read fault must not silently downgrade a tenant-scoped
        # extraction to the ungated catalog-union master: defer the batch.
        logger.warning("issue analysis master-list build failed",
                       exc_info=True)
        _defer_all()
        return result

    tokens_used = 0
    _batch_rem0 = _remaining_tokens(resolved_org, limits)
    now_iso_factory = lambda: datetime.now(UTC).isoformat()  # noqa: E731
    total = len(eligible)
    for idx, (rp, iss, url, ch) in enumerate(eligible):
        if should_stop is not None:
            try:
                if should_stop():
                    result["issues_pending_budget"] += total - idx
                    result["pending_issues"].extend(
                        _pending_entry(e[0], e[1]) for e in eligible[idx:])
                    break
            except Exception:
                pass
        if on_progress is not None:
            with contextlib.suppress(Exception):
                on_progress()
        rem = _remaining_tokens(resolved_org, limits)
        if _batch_rem0 is not None:
            # Bound this batch by its own starting allowance even when the
            # ledger increment is dropped/not yet visible (a metering write
            # failure must not hand every issue the same full allowance).
            _local_rem = max(0, _batch_rem0 - int(tokens_used))
            rem = _local_rem if rem is None else min(rem, _local_rem)
        if rem is not None and rem <= 0:
            result["issues_pending_budget"] += total - idx
            result["pending_issues"].extend(
                _pending_entry(e[0], e[1]) for e in eligible[idx:])
            break
        if points_limits is not None:
            try:
                enforce_org_limit(points_limits, "points", sdk=sdk)
            except QuotaExceededError:
                result["quota_hit"] = True
                result["issues_pending_budget"] += total - idx
                result["pending_issues"].extend(
                    _pending_entry(e[0], e[1]) for e in eligible[idx:])
                break
            except QuotaCheckError:
                logger.warning(
                    "issue analysis points quota check failed (org=%s); "
                    "failing closed", resolved_org)
                result["issues_pending_budget"] += total - idx
                result["pending_issues"].extend(
                    _pending_entry(e[0], e[1]) for e in eligible[idx:])
                break
        n = github_map._norm_issue(dict(iss))
        number = n.get("number")
        doc_text = format_issue_document(iss, rp)
        try:
            _ensure_issue_source(sdk, url)
        except Exception as exc:
            logger.debug("issue source ensure failed (%s)",
                         type(exc).__name__)

        issued_at = now_iso_factory()

        def _on_usage(model, prompt_tokens, completion_tokens,
                      _org=resolved_org):
            nonlocal tokens_used
            tin = int(prompt_tokens or 0)
            tout = int(completion_tokens or 0)
            tokens_used += tin + tout
            if _org:
                # Let a metering failure propagate into DocumentBudget: it
                # marks the spend unmeasured and fails closed before graph
                # writes (no ledger / write divergence; #3825/#3981).
                from tortoise.metering import record_capture_usage
                record_capture_usage(
                    _org,
                    calls=1,
                    cost_usd=float(
                        getattr(model, "last_cost_usd", 0.0) or 0.0),
                    tokens_in=tin,
                    tokens_out=tout,
                )

        kwargs: dict[str, Any] = {
            "master": master,
            "extract_mode": "document",
            "source_url": url,
            "model_override": model_override,
        }
        if piece_chars is not None:
            kwargs["piece_chars"] = piece_chars
        # Measure usage even when no token budget is configured (no org id /
        # no allowance): otherwise analysis_tokens_used stays 0 while tokens
        # are spent. record_capture_usage still fires only when an org exists.
        kwargs["on_usage"] = _on_usage
        if rem is not None:
            kwargs["token_budget"] = rem
        try:
            from tortoise.document_ingest import source_turn_from_text
            _extracted, meta = sdk._extract_session_v2(
                [source_turn_from_text(doc_text, source_id=url)],
                f"github-issue:{rp}#{number}",
                issued_at,
                **kwargs,
            )
        except Exception as exc:
            from tortoise.document_budget import DocumentBudgetStopped
            if isinstance(exc, DocumentBudgetStopped):
                result["issues_pending_budget"] += total - idx
                result["pending_issues"].extend(
                    _pending_entry(e[0], e[1]) for e in eligible[idx:])
                break
            logger.warning("issue analysis failed (%s)",
                           type(exc).__name__)
            result["issues_failed"] += 1
            result["pending_issues"].append(
                _pending_entry(rp, iss, failed=True))
            result["errors"].append(f"{rp}#{number}: {exc}")
            continue

        meta = meta if isinstance(meta, dict) else {}
        budget_stopped = bool(
            meta.get("budget_exhausted") or meta.get("budget_unmeasured"))
        if budget_stopped:
            if meta.get("budget_unmeasured"):
                # Tokens were spent but the ledger could not record them:
                # fail closed (defer, no graph writes), surface it, and mark
                # THIS issue failed so it consumes a bounded retry attempt
                # instead of retrying forever.
                logger.warning(
                    "issue analysis usage unmeasured (metering failed closed)")
                result["issues_failed"] += 1
                result["errors"].append(
                    f"{rp}#{number}: token usage unavailable — metering "
                    "failed closed")
                result["pending_issues"].append(
                    _pending_entry(rp, iss, failed=True))
                result["issues_pending_budget"] += total - idx
                result["pending_issues"].extend(
                    _pending_entry(e[0], e[1]) for e in eligible[idx + 1:])
                break
            result["issues_pending_budget"] += total - idx
            result["pending_issues"].extend(
                _pending_entry(e[0], e[1]) for e in eligible[idx:])
            break
        if meta.get("errors"):
            logger.warning(
                "issue analysis reported %d error(s)",
                len(meta["errors"][:3]))
            result["issues_failed"] += 1
            result["pending_issues"].append(
                _pending_entry(rp, iss, failed=True))
            result["errors"].append(
                f"{rp}#{number}: " + "; ".join(str(e) for e in meta["errors"][:3]))
            continue
        if not _record_analysis_hash(sdk, url, ch, issued_at):
            # The extraction ran but idempotency was not recorded: count it as
            # a failure and keep the issue pending rather than silently
            # re-spending on the next poll.
            result["issues_failed"] += 1
            result["pending_issues"].append(
                _pending_entry(rp, iss, failed=True))
            result["errors"].append(
                f"{rp}#{number}: issueAnalysisHash write failed")
            continue
        result["issues_analyzed"] += 1

    result["analysis_tokens_used"] = int(tokens_used)
    return result
