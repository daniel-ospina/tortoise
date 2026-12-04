"""P1-9 #6984: API key Bearer token auth + dev bypass + secret hashing.

If TORTOISE_API_KEY is set, require `Authorization: Bearer <key>`.
If not set, warn but allow (dev mode).

#7395: hash_api_key() for encrypting secrets at rest in the graph.
Uses PBKDF2-HMAC-SHA256 with per-key random salt stored alongside the hash.
TORTOISE_SECRET_PEPPER is mandatory — injected as additional PBKDF2 input.
"""
from __future__ import annotations

import hashlib
import hmac as _hmac
import logging
import os
import secrets
import threading as _threading
import time

_logger = logging.getLogger(__name__)

# TORTOISE_SECRET_PEPPER is mandatory in PRODUCTION. Without a stable pepper,
# API key hashes cannot be verified across process restarts (#67).
# Dev mode (no TORTOISE_API_KEY): auth is bypassed and hashing is never used,
# so fall back to a stable dev-only pepper instead of failing at import
# (which broke local MCP server / pi sessions and the test suite).
_DEV_PEPPER = "dev-mode-tortoise-pepper-do-not-use-in-production"
_SECRET_PEPPER = os.environ.get("TORTOISE_SECRET_PEPPER", "")
if not _SECRET_PEPPER:
    if os.environ.get("TORTOISE_API_KEY"):
        raise RuntimeError(
            "TORTOISE_API_KEY is the hosted/cloud key — it is not used by local "
            "stdio MCP and causes this startup error. For local stdio, UNSET "
            "TORTOISE_API_KEY (dev mode). For authenticated local MCP, run "
            "'tortoise serve --http' (needs TORTOISE_SECRET_PEPPER for key "
            "hashing; set a stable value, e.g. openssl rand -hex 32). "
            "API key hashes cannot be verified without a stable pepper value."
        )
    _SECRET_PEPPER = _DEV_PEPPER

_PEPPER_BYTES = _SECRET_PEPPER.encode()

# #2204: the dev-pepper fallback is NOISE at module import — most processes
# (doctor/init/index, plain SDK use) never touch the pepper, and dev mode
# (no TORTOISE_API_KEY) bypasses auth entirely, so the fallback is inert
# there. The warning that matters is the one at first actual pepper USE
# (hash_api_key / verify_api_key / lookup_hash) in a process that really
# does key hashing with the dev fallback — emitted once per process via
# _warn_dev_pepper_once(). Keeps `import tortoise.*` clean without masking
# the production misconfig signal (missing TORTOISE_SECRET_PEPPER where keys
# are actually hashed/verified).
_DEV_PEPPER_WARNED = False
_DEV_PEPPER_WARN_LOCK = _threading.Lock()


def _warn_dev_pepper_once() -> None:
    """Warn (once per process) when key hashing runs on the dev pepper."""
    global _DEV_PEPPER_WARNED
    if _SECRET_PEPPER != _DEV_PEPPER or _DEV_PEPPER_WARNED:
        return
    with _DEV_PEPPER_WARN_LOCK:
        if _DEV_PEPPER_WARNED:
            return
        _logger.warning(
            "TORTOISE_SECRET_PEPPER not set — hashing with dev-mode pepper. "
            "Set TORTOISE_SECRET_PEPPER before minting/verifying keys in any "
            "non-dev deployment."
        )
        _DEV_PEPPER_WARNED = True


def require_auth(headers: dict | None = None) -> bool:
    """Check if the request is authorized. Returns True if allowed.

    Dev mode (no TORTOISE_API_KEY set): always True.
    Production mode: requires `Authorization: Bearer <key>` header match.
    """
    api_key = os.environ.get("TORTOISE_API_KEY", "")
    if not api_key:
        _logger.warning("TORTOISE_API_KEY not set — running in dev mode (no auth)")
        return True

    if headers is None:
        return False

    auth = headers.get("authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:]
        return _hmac.compare_digest(token, api_key)

    return False


def is_dev_mode() -> bool:
    """Return True if no API key is configured (dev bypass active)."""
    return not bool(os.environ.get("TORTOISE_API_KEY", ""))


# C2 (#2111): accepted API-key prefixes. ``tt_`` = legacy/current mints;
# ``tk_`` = C2/C3 per-graph scoped keys (epic #2083 — minted by the
# provisioning service). A tuple so callers use ``token.startswith(PREFIXES)``.
API_KEY_PREFIXES = ("tt_", "tk_")

# #8694: bound on the DELEGATION LINEAGE walk (``created_by_key_id`` upward).
# One level of delegation exists today — ``chk_minted_key_no_escalation`` plus
# the ``POST /v1/team/keys`` gate keep a deleg=0 key from minting another key —
# so a real chain is at most one hop. The bound is declared ONCE here and
# consumed by BOTH lanes (``supabase_control.key_lineage_live`` and the registry
# twin in ``sdk``) so the two can never disagree about how far they look, and
# it is deep enough that a future depth change (a child allowed to delegate
# onward) cannot silently leave an orphan beyond the horizon: the walk stops
# and FAILS CLOSED instead of returning "no revoked ancestor found".
KEY_LINEAGE_MAX_DEPTH = 8


def hash_api_key(key: str) -> str:
    """PBKDF2-HMAC-SHA256 hash an API key for at-rest storage. Not reversible.

    Uses a per-key 32-byte random salt stored alongside the hash.
    TORTOISE_SECRET_PEPPER is injected as additional key material.
    100,000 iterations.

    Returns "salt_hex:hash_hex" — store this full string; pass it to
    verify_api_key() which extracts the salt.
    """
    _warn_dev_pepper_once()
    per_key_salt = secrets.token_bytes(32)
    # Pepper is mixed into the key material (not used as salt)
    key_material = key.encode() + _PEPPER_BYTES
    digest = hashlib.pbkdf2_hmac(
        "sha256", key_material, per_key_salt, 100_000
    )
    return f"{per_key_salt.hex()}:{digest.hex()}"


def verify_api_key(key: str, stored: str) -> bool:
    """Verify a provided API key against a stored "salt:hash" string.

    Parses the per-key salt from the stored value, recomputes the hash,
    and compares in constant time via hashlib.compare_digest.
    """
    _warn_dev_pepper_once()
    try:
        salt_hex, expected_hex = stored.split(":", 1)
        if len(salt_hex) != 64:
            return False
    except (ValueError, AttributeError):
        return False
    # #750.1: a non-hex salt (corrupt/garbage stored value) must fail closed
    # with False, not raise ValueError → 500.
    try:
        per_key_salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    if len(per_key_salt) != 32:
        return False
    key_material = key.encode() + _PEPPER_BYTES
    computed = hashlib.pbkdf2_hmac(
        "sha256", key_material, per_key_salt, 100_000
    )
    return _hmac.compare_digest(computed.hex(), expected_hex)


def lookup_hash(key: str) -> str:
    """Instant key-lookup hash for the Supabase control plane (#669 plan P1-1).

    lookup_hash := SHA-256(pepper + key), hex-encoded. Unlike the salted
    PBKDF2 hash_api_key() (verification-only, iterated, salt per key), this
    is a deterministic one-way digest used to LOOK UP a key at request time:
    the presented key is hashed and matched against the indexed
    lookup_hash column (org_memberships / api_keys) — O(1) index equality,
    no scan. The pepper is held in app code (never the DB), so the DB cannot
    reverse the digest without it.

    Construction is "pepper first, then key" — the plan's exact spelling
    ("SHA-256(pepper + key)"). The TS mirror lives in
    supabase/functions/_shared/lookup.ts and MUST stay byte-identical;
    supabase/tests/lookup_parity.test.mjs locks both sides to the same
    test vectors. Do NOT change the order here without updating the mirror
    and the parity vectors.
    """
    _warn_dev_pepper_once()
    return hashlib.sha256(_PEPPER_BYTES + key.encode()).hexdigest()


# ── #10893: the last_used_at bump is COALESCED, not paid per request ────────
#
# Every successful authentication writes ``api_keys.last_used_at`` (#685 —
# write-through, so NULL-first rotation can tell a live credential from a
# never-used one, #1854). That write is best-effort BY CONTRACT: its own helper
# swallows transport errors and says "a telemetry write must NEVER gate
# authentication" (``supabase_control.update_last_used``).
#
# ⛔ It gated the request anyway, two ways, and neither is visible from the
# helper's contract:
#
# * the REST lane ``await``ed the offload (``hosted_api._get_current_org_supabase``)
#   — the coroutine resumes only when the worker's PATCH has RETURNED, so the
#   request paid one full control-plane round trip for telemetry on the way to
#   its handler;
# * the registry lanes (``hosted_api``'s registry fallback, ``mcp_auth``'s
#   ``OrgResolutionMiddleware``) ran it SYNCHRONOUSLY on the event loop — a
#   whole round trip with the loop stopped.
#
# Measured on production (2026-12-04): the control-plane round trip was
# **145–722 ms** while the host was saturated (``/health``'s own
# ``db.latency_ms``; a prior lane measured 2.6–3.1 ms on the same code), so that
# single telemetry write was 0.15–0.72 s of every authenticated request in that
# window.
#
# ⛔ AND THE CONCLUSION DRAWN FROM IT WAS WRONG, WHICH IS WHY IT IS RECORDED HERE
# RATHER THAN QUIETLY DELETED. An earlier cut of this comment argued that an
# authenticated route reading no graph (``/v1/team/keys``, 4.65–10.6 s) was
# SLOWER than the tenant-graph read (``/v1/points?limit=1``, 5.9 s), and that
# this made the per-request preamble, "not retrieval", the dominant term. Re-measured
# after the host was replaced (build ``594e2056f8b6``, its ``db.latency_ms``
# back to 2.8–135.7) the pair INVERTS: ``/v1/team/keys`` 293 ms against
# ``/v1/points?limit=1`` 471 ms, and the same 404 answered in 116–121 ms — so
# what those sampled figures described was a SATURATED HOST, not a steady-state
# ratio, and retrieval is the larger term when the host is healthy. The fix
# below is still right on its own terms (a telemetry write must not gate
# authentication); what it is NOT is the dominant term of a request the earlier
# cut took it for. Its saving is bounded by ONE control-plane round trip — on a
# healthy host the 2.8–135.7 ms range above, not the "a fifth to a half second"
# the earlier cut read into that saturated window (0.2–0.5 s, quoted against the
# 145–722 ms it actually measured: a rounding, and the reason this paragraph no
# longer repeats it as if the window had produced it).
#
# The fix is a coalescing window, not a semantic change: the write stays
# write-through (it still happens on use, in the request that crosses the
# window), and a credential in continuous use still carries a
# ``last_used_at`` no older than the window.
#
# ⛔ THE WINDOW IS RELEASED WHEN THE WRITE FAILS — WHICH BUYS LATENCY, NOT
# CORRECTNESS. Be precise about the bound: a suppressed admission does NOT
# refresh the stamp, so with no release at all a failed bump costs AT MOST ONE
# WINDOW of extra staleness — ``last_used_at`` is never frozen and never
# unbounded (an earlier draft of this comment claimed otherwise; it was wrong,
# caught in review). What the release buys is that the retry happens on the NEXT
# request instead of up to a window later, which matters because a refused
# telemetry submission is an expected condition here (``hosted_api._cp_offload``
# backlog refusals): without it a busy credential would drift by a window at a
# time, and the window is the whole margin #1854's rotation has.
LAST_USED_COALESCE_S = 60.0


def _now() -> float:
    """The gate's ONE clock, behind a name a test can patch.

    ⛔ NOT ``time.monotonic`` DIRECTLY (#10893 review cycle 8, P3). ``auth.time``
    *is* the stdlib module, so ``monkeypatch.setattr(auth.time, "monotonic", …)``
    freezes ``time.monotonic()`` for the WHOLE PROCESS, the asyncio event loop's
    own clock included — and every PRODUCTION caller of the gate is a coroutine
    already running on that loop (``hosted_api.get_current_org``,
    ``hosted_api._get_current_org_supabase``, ``mcp_auth.OrgResolutionMiddleware
    .dispatch``), so the freeze lands on the auth hot path itself. What is NOT yet
    true is that a test does it: no current test of the throttle drives a loop
    while its clock is frozen, which is why the hazard is latent rather than
    observed. The indirection costs one call and makes the patch land on this
    module only.
    """
    return time.monotonic()


#: ``key_id -> monotonic seconds of the last bump this process ADMITTED``.
#: Bounded: a long-lived process with churning keys must not grow this without
#: limit, and the map is only a throttle, so the eviction policy is "forget the
#: oldest" — a forgotten key bumps again on its next request, which is the
#: benign direction.
_LAST_USED_SEEN: dict[str, float] = {}
_LAST_USED_LOCK = _threading.Lock()
#: ⛔ ONE REFUSAL IS ONE LINE, NOT ONE PER REQUEST. ``last_used_coalesce_s()``
#: runs on EVERY authenticated request, so an operator typo in
#: ``TORTOISE_LAST_USED_COALESCE_S`` would otherwise emit a WARNING — and its
#: handler I/O — once per request, forever, on the very path this change exists
#: to make cheap. Same convention as ``embed_seam._warn_refusal``. Keyed on the
#: RAW VALUE, so a DIFFERENT bad value warns again (the same one does not, until
#: the process restarts or a reset clears it); the parse itself stays uncached,
#: so a corrected value takes effect on the very next read.
_LAST_USED_ENV_WARNED: set[str] = set()
#: At most this many key ids remembered. 4096 keys × ~40 B ≈ 160 KB, well above
#: any deployment's live-credential count and small enough to bound a runaway.
LAST_USED_MAX_KEYS = 4096


def last_used_coalesce_s() -> float:
    """The window, resolved at CALL time from ``TORTOISE_LAST_USED_COALESCE_S``.

    ⛔ RESOLVED AT CALL TIME, AND PARSED TOLERANTLY. A bare ``float(os.environ[...])``
    at import time turns an operator typo into an IMPORT-TIME crash of the whole
    app (``hosted_api`` imports this module at module level, so a
    ``TORTOISE_LAST_USED_COALESCE_S=60s`` would take the service down over a
    telemetry knob) — and it accepts ``inf``, which would suppress every bump
    for the life of the process. Non-finite and negative values are refused
    outright (the ``embed_seam._env_float`` convention); a malformed value falls
    back to the default rather than failing anything. ``0`` is legal and means
    "never coalesce" — the pre-#10893 behaviour, as an opt-in.
    """
    raw = os.environ.get("TORTOISE_LAST_USED_COALESCE_S")
    if raw is None or not str(raw).strip():
        return LAST_USED_COALESCE_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        _warn_env_once(raw, "is not a number")
        return LAST_USED_COALESCE_S
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        _warn_env_once(raw, "is not a finite non-negative number")
        return LAST_USED_COALESCE_S
    return value


def _warn_env_once(raw: str, why: str) -> None:
    """One line per bad value, not one per request (see _LAST_USED_ENV_WARNED)."""
    with _LAST_USED_LOCK:
        if raw in _LAST_USED_ENV_WARNED:
            return
        _LAST_USED_ENV_WARNED.add(raw)
    _logger.warning(
        "TORTOISE_LAST_USED_COALESCE_S=%r %s — using %.0fs",
        raw, why, LAST_USED_COALESCE_S)


def last_used_due(key_id: str | None) -> bool:
    """True when THIS request should bump ``last_used_at`` for ``key_id``.

    Marks the key as admitted when it returns True, so concurrent requests for
    the same credential collapse to the first one — the rest pay a dict lookup
    and nothing else (no offload submission, no thread hop, no round trip).

    ⛔ THE MARK IS AN ADMISSION, NOT A COMPLETION. A caller whose write does not
    land SHOULD call :func:`release_last_used` so the next request retries
    immediately; if it does not, the damage is bounded — one window of extra
    staleness — because a suppressed admission never refreshes the stamp.

    ⛔ A THROTTLE, NEVER A DECISION: it cannot grant access, and returning
    False skips only a telemetry write whose value the window bounds — never a
    read the request needs. The one clock is :func:`_now` (``time.monotonic``
    through a module-local name, so a test can freeze it without stopping the
    event loop's clock): the throttle compares monotonic stamps, so a wall clock
    that can step backwards must never reach it — a stepped-back comparison
    would read as "recently used" and suppress a live credential indefinitely.
    """
    if not key_id:
        return False
    stamp = _now()
    window = last_used_coalesce_s()
    with _LAST_USED_LOCK:
        previous = _LAST_USED_SEEN.get(key_id)
        if window > 0 and previous is not None and (stamp - previous) < window:
            return False
        if previous is None and len(_LAST_USED_SEEN) >= LAST_USED_MAX_KEYS:
            # Forget the oldest stamp — a throttle's eviction, never an
            # eviction of state anything else reads.
            oldest = min(_LAST_USED_SEEN, key=_LAST_USED_SEEN.__getitem__)
            _LAST_USED_SEEN.pop(oldest, None)
        _LAST_USED_SEEN[key_id] = stamp
        return True


def release_last_used(key_id: str | None) -> None:
    """Un-mark ``key_id`` because its bump did NOT land.

    The retry half of :func:`last_used_due`. Called from the write's completion
    handler when the submission was refused, the worker raised, or its write
    reported that it did not land — so the next request for that credential tries again instead of
    sitting out a window in which nothing was written. Bounded in what it can
    cost: releasing early can only cause one extra attempt, never a loop
    (a re-admission always re-stamps).
    """
    if not key_id:
        return
    with _LAST_USED_LOCK:
        _LAST_USED_SEEN.pop(key_id, None)


def reset_last_used_gate() -> None:
    """Clear the coalescing window AND the env-warning latch.

    Tests and process-level resets only. The latch is a third process-global
    this module owns, and leaving it out would make "did a bad env value warn?"
    order-dependent across tests — the same class ``_LAST_USED_SEEN`` is reset
    for.
    """
    with _LAST_USED_LOCK:
        _LAST_USED_SEEN.clear()
        _LAST_USED_ENV_WARNED.clear()
