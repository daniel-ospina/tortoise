"""Server-side PostHog analytics events (#528) — account/usage telemetry.

Consent framing: the events emitted here (user_signed_up, tenant_provisioned,
api_key_created, first_api_call, onboarding_seed_complete,
onboarding_decide_complete) are account/usage telemetry for the
tenant lifecycle — covered by the privacy policy, with PostHog as a
disclosed data processor (US Cloud project, see website/privacy.html +
website/dpa.html). They are NOT gated by the web consent banner: the
banner (website/consent.js) gates CLIENT-side tracking (posthog-js);
server telemetry is operational, consistent with the existing audit-event
logger, and cannot be opted out client-side (a server that records who
provisioned an org must keep that record).

Fail-safe by design (R19 — telemetry never degrades the API):
  * Disabled when POSTHOG_API_KEY is empty or starts with "__" (the same
    placeholder convention as website/consent.js).
  * Every call wrapped in try/except — capture() never raises.
  * posthog.capture is sync + buffered (the HTTP send happens in posthog's
    background flush thread), so handlers run it via asyncio.to_thread
    (fire-and-forget, consistent with _async_audit in hosted_api.py).

Identity: distinct_id is the Supabase user UUID wherever it is resolvable
(created_by on provision, key creator on first_api_call), falling back to
the org id — this joins the web funnel (user_signed_up with
distinct_id = user UUID) to server events.

Deduplication depends on the lifecycle event:
  * OAuth ``user_signed_up`` — only the caller that deleted the new user's
    first-session receipt attempts capture. Delivery is best effort.
  * ``first_api_call`` — no durable once-only fact exists in the graph, so
    it keeps an in-process set (see the single-worker caveat documented on
    ``_first_api_call_seen`` below).
  * ``capability_used`` counts successful actions before and after setup.
    Group by company and use occurred_at to measure activity across days.
    A sync is background activity, distinct from connecting an integration.
  * ``onboarding_first_use``, ``onboarding_seed_complete`` / ``onboarding_decide_complete`` (#2006
    W11) — the durable once-only fact ALREADY exists: the ``COMPLETED_STEP``
    edge's new creation, returned as ``created`` by
    ``onboarding.state.write_completed_step``. The CALLER emits only when it
    observed that ``created=True``, so these are exact-once per edge
    creation by construction — restart-safe and multi-worker-safe, with no
    second dedup store, no threshold and no in-process set. (The one W11
    edge with a sanctioned REMOVAL path is ``decide-completed`` — the #3912
    false-completion repair — after which a genuine re-completion creates
    the edge again and re-emits; see ``onboarding_decide_complete``.)
"""
from __future__ import annotations

import os
import threading
from datetime import UTC, datetime

import posthog

from tortoise.acquisition import normalize_utm

POSTHOG_API_KEY = os.environ.get("POSTHOG_API_KEY", "")
POSTHOG_HOST = os.environ.get("POSTHOG_HOST", "https://us.i.posthog.com")

# D8 post-signup attribution taxonomy (premise-labs#667 spec §3). ONE definition
# shared by the dashboard option list (via the API contract) and server-side
# validation: the exact UI labels in rendered order, keyed by canonical source.
ATTRIBUTION_QUESTION_VERSION = "d8_v1"
ATTRIBUTION_SOURCE_LABELS: dict[str, str] = {
    "x": "X / Twitter",
    "linkedin": "LinkedIn",
    "word_of_mouth": "Friend or colleague",
    "search": "Google or other search",
    "github": "GitHub",
    "blog_docs": "Blog or docs",
    "newsletter": "Newsletter or email",
    "community": "Community (Discord, Slack, forum, Reddit, Hacker News, Product Hunt)",
    "event": "Event or conference",
    "ai_assistant": "AI assistant / chatbot answer",
    "podcast_video": "Podcast or video",
    "other": "Other",
    "prefer_not_to_say": "Prefer not to say",
}

posthog.project_api_key = POSTHOG_API_KEY
posthog.host = POSTHOG_HOST
# Disabled when the key is missing or a placeholder ("__..." — the same
# convention consent.js uses to detect a non-wired key).
posthog.disabled = not POSTHOG_API_KEY or POSTHOG_API_KEY.startswith("__")

# In-process dedup for first_api_call (activation): one event per org per
# process. Thread-safe via the lock (capture may be called from multiple
# asyncio.to_thread workers concurrently).
# NOTE: single-worker caveat — under multiple Fly replicas each worker
# dedups independently, so an org's first call could in theory be recorded
# once per worker. Acceptable for funnel activation; a cross-worker store
# (Redis / FalkorDB) is the follow-up if exact-once is ever required.
_first_api_call_seen: set[str] = set()
_first_api_call_lock = threading.Lock()


def is_enabled() -> bool:
    """True when PostHog is wired (non-placeholder key configured)."""
    return not posthog.disabled


def capture(
    event: str,
    distinct_id: str,
    properties: dict | None = None,
    *,
    uuid: str | None = None,
) -> None:
    """Record an event. Never raises; no-op when disabled.

    Sync + buffered — async handlers should call via
    ``await asyncio.to_thread(capture, ...)`` so the enqueue never blocks
    the event loop (the actual HTTP send happens in posthog's flush thread).

    ``uuid`` is the optional stable event id PostHog deduplicates on (same
    uuid + event + distinct_id + UTC day). Retryable callers (the Stripe
    webhook) derive it from the upstream event id so a replay collapses.
    """
    if posthog.disabled:
        return
    try:
        kwargs = {
            "distinct_id": distinct_id,
            "event": event,
            "properties": properties or {},
        }
        if uuid is not None:
            kwargs["uuid"] = uuid
        posthog.capture(**kwargs)
    except Exception:
        pass  # drop-on-failure — analytics must never break the API


def _with_utm(properties: dict, utm: object = None) -> dict:
    """Merge the bounded, allowlisted UTM fields into an event's props."""
    properties.update(normalize_utm(utm))
    return properties


def user_signed_up(
    distinct_id: str, provider: str, utm: object = None
) -> None:
    """The caller consumed the first OAuth session receipt (#17703).

    #17903: the acquisition UTM set from the auth flow is carried onto the
    same event so the signup can be joined to the ad click server-side.
    """
    props = {"provider": provider}
    _with_utm(props, utm)
    capture("user_signed_up", distinct_id, props)


def _paid_conversion_props(
    org_id: str,
    tier: str,
    interval: str,
    currency: str,
    utm: object = None,
) -> dict:
    props = {
        "org_id": org_id,
        "tier": tier,
        "interval": interval,
        "currency": currency,
    }
    return _with_utm(props, utm)


def subscription_started(
    distinct_id: str,
    org_id: str,
    *,
    tier: str,
    interval: str,
    currency: str,
    utm: object = None,
    event_uuid: str | None = None,
) -> None:
    """Server-side paid conversion: initial paid activation (#17903)."""
    capture(
        "subscription_started",
        distinct_id,
        _paid_conversion_props(org_id, tier, interval, currency, utm),
        uuid=event_uuid,
    )


def plan_upgraded(
    distinct_id: str,
    org_id: str,
    *,
    tier: str,
    interval: str,
    currency: str,
    utm: object = None,
    event_uuid: str | None = None,
) -> None:
    """Server-side paid conversion: an existing paid org moved to a higher tier."""
    capture(
        "plan_upgraded",
        distinct_id,
        _paid_conversion_props(org_id, tier, interval, currency, utm),
        uuid=event_uuid,
    )


def tenant_provisioned(
    distinct_id: str, org_id: str, org_name: str, tier: str, graph_name: str
) -> None:
    """Org provisioned (server, fresh creation only)."""
    capture(
        "tenant_provisioned",
        distinct_id,
        {"org_id": org_id, "org_name": org_name, "tier": tier,
         "graph_name": graph_name},
    )


def api_key_created(
    distinct_id: str, org_id: str, key_prefix: str, key_id: str, source: str
) -> None:
    """API key created (source='provision' or 'org_keys')."""
    capture(
        "api_key_created",
        distinct_id,
        {"org_id": org_id, "key_prefix": key_prefix, "key_id": key_id,
         "source": source},
    )


def first_api_call_pending(org_id: str) -> bool:
    """Cheap thread-safe peek: True only before the org's activation event
    has been claimed in this process. Guards against spawning a worker
    thread for every authenticated request once the org has fired."""
    if posthog.disabled:
        return False
    with _first_api_call_lock:
        return org_id not in _first_api_call_seen


def first_api_call(
    distinct_id: str, org_id: str, endpoint: str, method: str
) -> None:
    """Activation event — deduped per org (in-process set, thread-safe).

    The dedup claim is authoritative here even when the caller also peeked
    via first_api_call_pending (idempotent — safe for direct callers too).
    """
    with _first_api_call_lock:
        if org_id in _first_api_call_seen:
            return
        _first_api_call_seen.add(org_id)
    capture(
        "first_api_call",
        distinct_id,
        {"org_id": org_id, "endpoint": endpoint, "method": method},
    )


# A closed vocabulary keeps queries, memory text and provider details out of
# analytics. Use the workspace as the stable unit even when actors change.
_USAGE_CAPABILITIES = {
    "memory_capture", "session_save", "memory_recall", "auto_injection",
    "mcp_work", "decision", "business_map", "integration",
}


def capability_used(org_id: str, capability: str, surface: str) -> None:
    """One observation per successful action, independent of setup state."""
    if (not org_id or capability not in _USAGE_CAPABILITIES
            or surface not in {"mcp", "api", "dashboard", "hook", "sync"}):
        return
    capture("capability_used", org_id, {
        "capability": capability, "surface": surface,
        "occurred_at": datetime.now(UTC).isoformat(),
        "$groups": {"company": org_id},
    })


def onboarding_first_use(distinct_id: str, org_id: str, source: str) -> None:
    """The first verified use, emitted only by a new server-owned edge."""
    capture("onboarding_first_use", org_id, {
        "source": source, "$groups": {"company": org_id},
        "occurred_at": datetime.now(UTC).isoformat(),
    })


def onboarding_seed_complete(
    distinct_id: str, org_id: str, source: str
) -> None:
    """Onboarding funnel: the seed step completed (#2006 W11).

    EMIT ONLY when the caller observed the ``anchors-seeded``
    ``COMPLETED_STEP`` edge being NEWLY created — i.e. gated on
    ``onboarding.state.write_completed_step(...)["created"]``. That
    edge-creation transition IS the once-only fact, so this event is
    exact-once per edge creation by construction (restart-safe,
    multi-worker-safe). There is deliberately NO in-process dedup set here
    (unlike ``first_api_call``) and no threshold: a replay that reports
    ``created=False`` must emit nothing.

    ``source`` names the write path that observed the creation
    ('seed' | 'starter_seed')
    so the funnel read can attribute the entry point.
    """
    capture(
        "onboarding_seed_complete",
        distinct_id,
        {"org_id": org_id, "source": source},
    )


def _attribution_props(org_id: str) -> dict:
    """Base D8 attribution properties (spec §4) — includes the org group."""
    return {
        "org_id": org_id,
        "question_version": ATTRIBUTION_QUESTION_VERSION,
        "step": "signup_attribution",
        "surface": "dashboard_onboarding",
        "screen_position": "post_signup_first",
        "$groups": {"company": org_id},
    }


def onboarding_attribution_shown(distinct_id: str, org_id: str) -> None:
    """D8 attribution prompt rendered (once per org/version/session, server-deduped)."""
    capture(
        "onboarding_attribution_shown",
        distinct_id,
        _attribution_props(org_id),
    )


def onboarding_attribution_skipped(distinct_id: str, org_id: str) -> None:
    """D8 attribution prompt skipped (first committed skip only)."""
    capture(
        "onboarding_attribution_skipped",
        distinct_id,
        _attribution_props(org_id),
    )


def onboarding_attribution_answered(
    distinct_id: str,
    org_id: str,
    *,
    attribution_source: str,
    attribution_detail: str | None = None,
    answer_method: str = "select",
) -> None:
    """D8 attribution answered (first committed answer only).

    Free text stays in Supabase only — never forwarded here (privacy
    minimization, spec §4). ``attribution_source_raw`` is the exact UI label for
    the canonical source.
    """
    props = _attribution_props(org_id)
    props.update({
        "attribution_source": attribution_source,
        "attribution_source_raw": ATTRIBUTION_SOURCE_LABELS.get(attribution_source, ""),
        "attribution_detail": attribution_detail,
        "answer_method": answer_method,
    })
    capture("onboarding_attribution_answered", distinct_id, props)


def onboarding_decide_complete(
    distinct_id: str, org_id: str, source: str
) -> None:
    """Onboarding funnel: the decide step completed (#2006 W11).

    EMIT ONLY when the caller observed the ``decide-completed``
    ``COMPLETED_STEP`` edge being NEWLY created — the same structural gate
    as ``onboarding_seed_complete`` (see it for the full contract).
    ``decide-completed`` is the self-fork display row; the build fork's
    ``catalog-presented`` carries no W11 event, and ``harness-connected`` and
    ``connection-written`` (#3451 — a client-side config-write trace, not a
    funnel transition) are deliberately uninstrumented.

    CAVEAT — ``decide-completed`` is the one W11 edge with a sanctioned
    REMOVAL path (the #3912 false-completion repair, an operator-only
    ``graph-scripts`` tool). After such a repair the next genuine decide
    write recreates the edge and reports ``created=True`` again, so the org
    re-emits. The invariant is exact-once per EDGE CREATION, not per org
    forever: the funnel read should therefore dedupe this event per org
    when a repaired cohort is in scope.
    """
    capture(
        "onboarding_decide_complete",
        distinct_id,
        {"org_id": org_id, "source": source},
    )
