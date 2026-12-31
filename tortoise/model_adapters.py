"""Production LLM model adapters + provider routing for the v2 extractor (#1530).

Ports the eval-proven adapters from ``tests/model_adapters.py`` (OpenRouterModel,
DeepSeekDirectModel, MODELS — #1350) into a production module, adds the
provider-routing layer (D2/D4/D5 of the #1530 plan) and the error-class
taxonomy that M2 (pre-flight) and M3 (retry/backoff) import. ``tests/
model_adapters.py`` is now a re-export shim so the eval harness keeps working
unchanged; production imports only this module (``test_no_tests_imports_in_
production.py`` stays green by construction).

Routing env vars (documented here; ``.env.example`` entries deferred to P4):
  - ``TORTOISE_EXTRACTOR_PROVIDER`` = ``deepseek-direct`` | ``openrouter`` |
    ``fireworks`` | ``together`` — selects the PRIMARY; the ordered chain
    fails over to the configured providers behind it. Unset infers the Western
    zero-retention chain (Fireworks -> Together -> strict-ZDR OpenRouter, #16265)
    when either Western key is configured, else DEEPSEEK first (owner-confirmed
    production decision: DeepSeek direct = primary extractor provider,
    OpenRouter = fallback — epic #1509 00-scope item 6). An explicit value whose
    key is absent fails closed with ValueError (never silently route elsewhere).
  - ``TORTOISE_EXTRACTOR_FAILOVER_COOLDOWN`` seconds — process-local flap
    guard: a primary that failed transiently is skipped for this window
    (default 300; ``0`` disables). #1350 protection: without it every
    extraction pays a dead-primary attempt first during a sustained provider
    collapse. Process-local by design (per-worker); shared breakers are a
    follow-up if the collapse class recurs.
  - ``TORTOISE_EXTRACT_MODEL`` — canonical family-prefixed model id
    (default ``deepseek/deepseek-v4-flash``); the direct route sends the
    flash family's documented id (``deepseek-v4-flash``) with thinking
    explicitly disabled on the wire (pilot #1549 — ``deepseek-v4-flash``
    reasons by default and collapses to empty output; the legacy
    non-reasoning chat alias was retired upstream 2026-07-24 (still
    served during transition), #1790); the
    openrouter route sends the spec unchanged (D6).

Taxonomy contract (M2/M3 import these — do not fork):
  ``LlmErrorClass``, ``FATAL_STATUS_CODES``, ``FATAL_CONFIG_STATUS_CODES``,
  ``TRANSIENT_STATUS_CODES``, ``classify_llm_error``, ``is_transient``,
  ``is_fatal``.
"""
from __future__ import annotations

import contextlib
import contextvars
import enum
import errno
import functools
import json
import logging
import math
import os
import socket
import threading
import time
from urllib import error as urllib_error

import requests

# #2185 seam: the canonical usage-sink fire helper (models.py is dependency-
# free of model_adapters — this one-way import cannot cycle).
from tortoise import llm_trace  # #16917: metadata-only LLM request trace
from tortoise.env_truthy import env_flag, is_truthy  # #4097: the declared truthy contract
from tortoise.models import _emit_usage_sink, _warn_on_model_substitution

_logger = logging.getLogger("tortoise.model_adapters")


def _cache_hit_tokens(usage: object) -> int:
    """The CACHED portion of this call's ``prompt_tokens`` (#14277).

    ``usage["prompt_tokens"]`` is the SUM of cached and uncached input, and the
    two bill at different rates (DeepSeek's automatic prefix cache is ~50×
    cheaper on the hit side). A cost reader that sees only the sum cannot price
    a warm call, which is why ``tools/longmem_eval/costing.py`` already carries
    a ``prompt_cache_hit_tokens`` dimension — one this module had no producer
    for until #14277, so the dimension read 0 on every real row.

    Two provider spellings, both read (never one alone):

    * ``prompt_cache_hit_tokens`` — DeepSeek's own field, live-verified on
      api.deepseek.com (0 on a cold prefix, >0 on a repeated one);
    * ``prompt_tokens_details.cached_tokens`` — the OpenAI-compatible shape,
      which some gateway routes report instead.

    Returns 0 when neither is present: a route with no cache dimension has no
    cached tokens, which is not the same claim as "the cache was cold" — the
    caller distinguishes them by the presence of the key, not by this value.
    A non-numeric or negative value is treated as absent rather than coerced
    into the cost basis (the #5854 rule: a shaped wrong number is worse than a
    disclosed absence).
    """
    if not isinstance(usage, dict):
        return 0
    raw = usage.get("prompt_cache_hit_tokens")
    if raw is None:
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            raw = details.get("cached_tokens")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0
    # A provider can report an integer of ANY length (Python parses a JSON
    # integer exactly), and ``float(10**400)`` raises OverflowError — so the
    # guard below would raise where this function promises to treat a bad
    # value as absent. It would also raise from the LAST statement of each
    # adapter's success path, i.e. AFTER the paid response was consumed,
    # discarding a call that succeeded. Bound the magnitude first, the same
    # 1e300 bound ``extractor_v2._normalise_token_count`` applies for exactly
    # this reason (#14277 review, P3).
    if abs(raw) > 1e300:
        return 0
    if not math.isfinite(float(raw)) or raw < 0:
        return 0
    return int(raw)


#: The extraction route runs the flash family NON-REASONING on all three of
#: its pool members (#1790, pilot #1549). ⛔ NOT "every route", deliberately:
#: the ASK lane (``build_reader_model``) is out of scope for #14357, and the
#: eval registry's ``MODELS['deepseek-flash']`` still builds a bare
#: ``OpenRouterModel`` — that route is #14368, not covered here.
#:
#: ONE predicate, THREE pool members (#14357). Before this, the family gate
#: lived only inside ``DeepSeekDirectModel.complete``, so ``deepseek-direct``
#: sent ``thinking: disabled`` while the ``openrouter`` and ``venice`` members
#: of the SAME pool sent no suppression field at all and ran at the model's
#: default (thinking: high) — the collapse this module records as
#: *"1500/1500 reasoning tokens, finish_reason=length, ZERO output content"*.
#: A failover silently changed the extraction's behaviour, and only on the
#: route nobody watches. Now ``_build_single`` asks THIS predicate for the two
#: HOP members (``openrouter`` / ``venice``) at build time, so they cannot drift
#: apart from each other or from the family gate (the gate ↔ MODELS hazard #1790
#: names). ⛔ The ``deepseek-direct`` member is NOT decided here: it returns
#: before the predicate and hardcodes ``thinking: disabled`` in its own
#: ``DeepSeekDirectModel.complete``, which is why the ask lane's primary is
#: suppressed even though ``suppress_reasoning`` is False there.
#:
#: Prefix-agnostic (``deepseek/deepseek-v4-flash`` counts) — a prefixed id must
#: never bypass the gate — and FAMILY-matched, not literal-matched (#4129):
#: ``deepseek-v4-flash`` is RETIRED, api.deepseek.com answers 200 to it and
#: silently serves ``deepseek-flash``, and keying the #1790 thinking-disable on
#: ONE exact id is what let that rename re-enable thinking with no failing test
#: to say so. Same family rule as ``analyze._is_deepseek_flash_family``, kept
#: local because ``model_adapters`` is the module that builds the wire body.
#: ``deepseek-v4-pro`` is deliberately NOT in the set: it keeps its default (no
#: collapse evidence — pending verification, #1790).
_FLASH_FAMILY_IDS: tuple[str, ...] = ("deepseek-v4-flash", "deepseek-flash")


def _runs_non_thinking(model_id: str) -> bool:
    """True → the served id is one this module runs with thinking DISABLED.

    Family-matched on the LAST path segment — dated builds
    (``deepseek-v4-flash-0731``) and OpenRouter suffixes
    (``deepseek/deepseek-v4-flash:free``) included."""
    tail = (model_id or "").rsplit("/", 1)[-1].split(":", 1)[0]
    return any(tail == i or tail.startswith(i + "-") for i in _FLASH_FAMILY_IDS)


# ── OpenRouter provider routing + Zero-Data-Retention (#16917) ──────────────
#
# Both knobs are OFF by default, so an existing request body stays byte-identical:
#   * ``TORTOISE_OPENROUTER_ZDR=1`` sends OpenRouter's documented
#     ``provider: {zdr: true, data_collection: "deny"}`` (routes only to
#     zero-retention providers; a constraint no provider meets fails the call
#     rather than routing the prompt somewhere that retains it).
#   * ``TORTOISE_OPENROUTER_PROVIDER_ROUTING`` is a JSON object merged into the
#     same ``provider`` block (e.g. ``{"order": ["deepseek"],
#     "allow_fallbacks": false}``). ZDR keys are applied LAST so a routing blob
#     cannot weaken them.
#
# The block goes ONLY on the OpenRouter route: Venice and DeepSeek-direct dial
# their own endpoints and take no OpenRouter vendor-routing object.
_OPENROUTER_ZDR_ENV = "TORTOISE_OPENROUTER_ZDR"
_OPENROUTER_ROUTING_ENV = "TORTOISE_OPENROUTER_PROVIDER_ROUTING"


@functools.lru_cache(maxsize=8)
def _parse_provider_routing(raw: str) -> dict | None:
    """Parse a routing JSON object; malformed input is LOGGED and ignored."""
    try:
        parsed = json.loads(raw)
    except ValueError:
        _logger.warning(
            "%s is not valid JSON — ignoring it (no provider routing sent)",
            _OPENROUTER_ROUTING_ENV)
        return None
    if not isinstance(parsed, dict):
        _logger.warning(
            "%s must be a JSON object — ignoring it (no provider routing sent)",
            _OPENROUTER_ROUTING_ENV)
        return None
    return parsed


def openrouter_provider_block() -> dict:
    """The ``provider`` request object for OpenRouter (``{}`` when both off)."""
    block: dict = {}
    raw = os.environ.get(_OPENROUTER_ROUTING_ENV, "").strip()
    if raw:
        parsed = _parse_provider_routing(raw)
        if parsed:
            block = dict(parsed)
    if env_flag(_OPENROUTER_ZDR_ENV, False):
        block["zdr"] = True
        block["data_collection"] = "deny"
    return block


class _ChatCompletionsModel:
    """Shared transport for registered extractor providers and isolated eval routes."""

    provider: str
    base_url: str
    key_env: str
    _sends_openrouter_provider = False

    def __init__(self, model_id: str, max_tokens: int | None = None,
                 temperature: float = 0.0,
                 thinking_budget: int = 0, disable_reasoning: bool = False,
                 json_mode: bool | None = None):
        self.id = model_id
        self.api_key = os.environ.get(self.key_env, "")
        self.max_tokens = max_tokens  # None = NO CAP (omit from request body)
        self.temperature = temperature
        self.thinking_budget = thinking_budget  # for reasoning models
        self.disable_reasoning = disable_reasoning  # send reasoning.effort=none
        # json_mode (#1987 Task 3): per-instance structural pin for the JSON
        # mode content-flip hazard (``_should_send_json_mode`` fires on the
        # substring "json" in user-controlled retrieved context — the ask
        # lane embeds retrieved memory, so a memory mentioning "json" would
        # send response_format=json_object on a free-text answer and mangle
        # it). None = unchanged behavior (the extraction lane); False = NEVER
        # send response_format; True = always send when the prompt requests
        # JSON.
        self.json_mode = json_mode
        # Session per adapter so a deadline can interrupt a hung read
        # (pilot #1549: the DeepSeek/OpenRouter API stalls mid-chunked-response;
        # requests.post per-call leaks the socket — close() on deadline kills it).
        self._session = requests.Session()
        # M3 (#1524, GATE-2): the per-call finish reason — "length" = the
        # generation hit the cap (truncation detected, not silently lost).
        self.last_finish_reason: str | None = None
        # #2906: the provider's own charge for the LAST call (USD), from
        # ``usage.cost``. None means the route did not report one — never
        # 0.0, which would read as a genuinely free call. Consumers MUST
        # test ``is None``, not truthiness, or a real 0.0 free call is
        # re-priced from the (possibly wrong) token basis.
        self.last_cost_usd: float | None = None
        # The model id the provider echoed for the last response, or None when it
        # echoed none. Kept on the adapter so an evidence reader (the paired eval
        # runner) can tell a substituted model from the one the route requested.
        self.last_served_model: str | None = None
        # #2185: additive usage-capture seam (no-op unless the harness sets
        # it — the eval collector binds a sink at registration).
        self.usage_sink = None

    def close(self) -> None:
        """Interrupt any in-flight request (pilot #1549: called by the
        extractor's deadline when a call exceeds its wall-clock bound — the
        hung socket read raises and the daemon thread dies instead of
        leaking + billing forever)."""
        try:  # noqa: SIM105
            self._session.close()
        except Exception:
            pass

    def _apply_reasoning_suppression(self, body: dict) -> None:
        """Write this provider's thinking/reasoning control into ``body``.

        Default (OpenRouter) shape: ``reasoning`` with either a hard budget
        (``max_tokens``) or ``effort: "none"``. OpenRouter's documented
        ``reasoning.effort`` enum is
        ``max | xhigh | high | medium | low | minimal | none`` (docs fetched
        2026-11-21, https://openrouter.ai/docs/use-cases/reasoning-tokens), so
        ``{"effort": "none"}`` is the documented "do not think" value on that
        wire — not an invented field.

        ``thinking_budget > 0`` wins over ``disable_reasoning`` (a bounded
        reasoning budget is a deliberate spend, and the pre-#14357 precedence
        is unchanged).
        """
        if self.thinking_budget > 0:
            body["reasoning"] = {"max_tokens": self.thinking_budget}
        elif self.disable_reasoning:
            body["reasoning"] = {"effort": "none"}

    @llm_trace.traced_complete
    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self.id,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
        }
        # Per-call override (M3 #1524): an explicit ``max_tokens`` beats the
        # constructor value — the v2 extractor's _complete passes its stage
        # caps here (race-free under --workers>1, unlike mutating
        # ``self.max_tokens``). None → the constructor default applies.
        cap = self.max_tokens if max_tokens is None else max_tokens
        if cap is not None:
            body["max_tokens"] = cap
        # Pilot #1549 (prompt-efficiency research): JSON mode — kills the
        # parse-error census class at zero prompt cost. DeepSeek requires the
        # prompt to contain "json" + an example (both present); OpenRouter
        # passes response_format through. Toggle: TORTOISE_JSON_MODE=0 disables.
        #
        # #1782: json_object mode is ONLY sent when the prompt actually
        # requests JSON — DeepSeek returns HTTP 400 if the mode is set but the
        # prompt doesn't contain the text "json" (case-insensitive substring).
        # Non-JSON calls (the preflight billing probe, ping, reader/judge
        # prompts) must NOT carry the mode. #1987 Task 3: the per-instance
        # ``json_mode=False`` pin (the ask lane) NEVER sends it — the
        # structural override beats the content heuristic.
        if self.json_mode is not False and _should_send_json_mode(system, user):
            body["response_format"] = {"type": "json_object"}
        # Thinking control (#14357): the per-PROVIDER wire shape, delegated so
        # a subclass can send its own documented field.
        self._apply_reasoning_suppression(body)
        # #16917: ZDR / provider routing — absent unless configured.
        if self._sends_openrouter_provider:
            provider_block = openrouter_provider_block()
            if provider_block:
                body["provider"] = provider_block

        r = self._session.post(
            self.base_url, headers=headers, json=body, timeout=(10, 60),
        )
        r.raise_for_status()
        data = r.json()
        # #4129: observe the SERVED model on THIS transport too. The guard
        # lived only on ``OpenAICompatModel.complete``, so the OpenRouter lane
        # — and every route built on it (Venice, DeepSeek-direct) — could not
        # see a silent substitution at all: the provider accepts the id and
        # serves a different model, and nothing in the response path noticed.
        _warn_on_model_substitution(self.id, data.get("model"))
        self.last_served_model = (data.get("model")
                                  if isinstance(data.get("model"), str) else None)

        # Extract usage for cost tracking
        usage = data.get('usage', {})
        self.last_prompt_tokens = usage.get('prompt_tokens', 0)
        self.last_completion_tokens = usage.get('completion_tokens', 0)
        self.last_cost = data.get('usage', {}).get('total_tokens', 0)  # will be overridden
        # #2906: surface the provider's own charge (OpenRouter returns it as
        # ``usage.cost``, USD). Absent on routes that do not report one.
        # ``is None`` — 0.0 is authoritative, not absent.
        _provider_cost = usage.get('cost')
        self.last_cost_usd = (None if _provider_cost is None
                              else float(_provider_cost))
        # #14277: the PROMPT-CACHE split, captured on the same in-thread
        # snapshot as the token counts above — ``prompt_tokens`` is the SUM of
        # cached and uncached input, and the cached part bills at a different
        # rate (DeepSeek's automatic prefix cache), so a cost reader that sees
        # only ``prompt_tokens`` cannot price a warm call. Two provider
        # spellings exist and both are read: DeepSeek's own
        # ``prompt_cache_hit_tokens`` and the OpenAI-compatible
        # ``prompt_tokens_details.cached_tokens``. Absent on routes that
        # report neither -> 0, which is correct for them (no cache dimension)
        # and is what the pricing reader already assumes.
        self.last_cache_hit_tokens = _cache_hit_tokens(usage)
        # #2185 seam: fire with the response-local usage (provider from the
        # class attr; no-op when no sink is bound).
        _emit_usage_sink(self, usage)

        content = data['choices'][0]['message']['content']
        self.last_finish_reason = data["choices"][0].get("finish_reason")
        return content


class OpenRouterModel(_ChatCompletionsModel):
    """Adapter for the OpenRouter API — supports any model on the platform.

    Keyword-only ``complete(*, system, user)`` contract (the v2 pipeline calls
    it with keywords); ``max_tokens=None`` means UNCAPPED — the cap is omitted
    from the request body entirely (#1468: capped adapters truncate and
    silently lose chunks in the 5-stage extractor)."""
    provider = "openrouter"
    base_url = "https://openrouter.ai/api/v1/chat/completions"
    key_env = "OPENROUTER_API_KEY"
    # OpenRouter accepts the vendor-routing ``provider`` object (#16917);
    # subclasses dialing their own endpoints opt out.
    _sends_openrouter_provider = True


class VeniceModel(OpenRouterModel):
    """Venice.ai adapter (pilot #1549 — 3-provider rotation). OpenAI-compatible
    at api.venice.ai/api/v1; serves deepseek-v4-flash at ~2x/4x cheaper than
    direct DeepSeek. Same model, different GPU farm — the rotation spreads the
    sustained load that degraded the direct API to 15-90s/call."""
    provider = "venice"
    base_url = "https://api.venice.ai/api/v1/chat/completions"
    key_env = "VENICE_API_KEY"
    _sends_openrouter_provider = False

    def __init__(self, model_id: str, max_tokens: int | None = None,
                 temperature: float = 0.0, **kw):
        super().__init__(model_id, max_tokens=max_tokens,
                         temperature=temperature, **kw)
        self.api_key = os.environ.get(self.key_env, "")

    def _apply_reasoning_suppression(self, body: dict) -> None:
        """Venice's OWN thinking toggle — not OpenRouter's ``reasoning`` object.

        Venice documents the suppression under ``venice_parameters``:
        ``disable_thinking`` (boolean, default ``false``) — *"On supported
        reasoning models, disables thinking and strips reasoning from the
        response"* (Venice API reference, POST /chat/completions,
        ``venice_parameters``, fetched 2026-11-21). Its ``deepseek-v4-flash``
        catalog entry reports ``supportsReasoning: true`` (verified against
        ``GET /models`` the same day — #4129: a provider's wire shape is only
        asserted for an id it is confirmed to SERVE), so the default is
        thinking ON and the member needs the explicit toggle to match the
        other two.

        Why the native field rather than Venice's OpenAI-compatible
        ``reasoning: {"effort": "none"}`` (which its schema also accepts):
        ``disable_thinking`` is the provider's dedicated control AND strips
        reasoning from the response, so it leaves no thinking text for the
        S2/S4 parse ladder to trip over. One field per provider, deliberately
        — sending both would leave it ambiguous which one is load-bearing.

        ``thinking_budget > 0`` keeps the OpenRouter-shaped bounded budget:
        a budget is a spend decision, not a suppression.
        """
        # Venice otherwise prepends its own instructions in every reasoning mode.
        params = dict(body.get("venice_parameters") or {})
        params.setdefault("include_venice_system_prompt", False)
        body["venice_parameters"] = params
        if self.thinking_budget > 0:
            body["reasoning"] = {"max_tokens": self.thinking_budget}
        elif self.disable_reasoning:
            params["disable_thinking"] = True


# Default wire ids for the Western zero-retention lanes (#16265). Both
# providers serve the DeepSeek V4.1 Flash family under their own snapshot
# naming, so the canonical extractor spec (``deepseek/deepseek-v4-flash`` /
# bare) maps to the provider's slug here instead of leaking an OpenRouter id
# (which 404s). The env overrides tune a snapshot without a code edit —
# verify the live slug against the provider's GET /models before cutover.
_FIREWORKS_FLASH_MODEL = "accounts/fireworks/models/deepseek-v4p1-flash"
_TOGETHER_FLASH_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"


def _western_flash_wire_id(model_id: str, *, env_var: str, default: str) -> str:
    override = os.environ.get(env_var, "").strip()
    if override:
        return override
    if _runs_non_thinking(model_id):
        return default
    # Never leak an OpenRouter-shaped ``family/model`` id to a Western provider
    # for a non-flash spec (it 404s and 404 is fatal). Strip only the canonical
    # ``deepseek/`` family prefix; provider-native slugs pass through unchanged.
    # The pool builder excludes Western lanes for non-flash specs unless the
    # provider's env override names a slug it serves (#16265 review).
    if model_id.startswith("deepseek/"):
        return model_id.split("/", 1)[1]
    return model_id


def _western_override_env(provider: str) -> str:
    return "TORTOISE_FIREWORKS_MODEL" if provider == "fireworks" else "TORTOISE_TOGETHER_MODEL"


def _western_can_serve(provider: str, model_id: str) -> bool:
    """True when a Western lane can be wired for ``model_id``: the flash family
    (its documented default slug) or an explicit snapshot override."""
    if os.environ.get(_western_override_env(provider), "").strip():
        return True
    return _runs_non_thinking(model_id)


class FireworksModel(OpenRouterModel):
    """Fireworks AI adapter — primary Western zero-retention lane (#16265).

    OpenAI-compatible, dials its own endpoint and takes NO OpenRouter vendor
    routing block. JSON mode, temperature 0, usage/cache-hit capture and its
    native reasoning suppression (``reasoning_effort="none"``) are wired here
    and in ``OpenRouterModel.complete``."""
    provider = "fireworks"
    base_url = "https://api.fireworks.ai/inference/v1/chat/completions"
    key_env = "FIREWORKS_API_KEY"
    _sends_openrouter_provider = False

    def __init__(self, model_id: str, max_tokens: int | None = None,
                 temperature: float = 0.0, **kw):
        wire_id = _western_flash_wire_id(
            model_id, env_var="TORTOISE_FIREWORKS_MODEL",
            default=_FIREWORKS_FLASH_MODEL)
        super().__init__(wire_id, max_tokens=max_tokens,
                         temperature=temperature, **kw)

    def _apply_reasoning_suppression(self, body: dict) -> None:
        """Fireworks' native suppression field is ``reasoning_effort="none"``.

        Its OpenAI-compatible endpoint ignores a nested ``reasoning`` object
        (live-verified on deepseek-v4p1-flash: ``{"effort": "none"}`` burned
        reasoning tokens and returned no content; ``reasoning_effort="none"``
        returned 0 reasoning tokens). ``thinking_budget > 0`` keeps the
        bounded-budget shape.
        """
        if self.thinking_budget > 0:
            body["reasoning"] = {"max_tokens": self.thinking_budget}
        elif self.disable_reasoning:
            body["reasoning_effort"] = "none"


class TogetherModel(OpenRouterModel):
    """Together AI adapter — secondary Western zero-retention lane (#16265).

    OpenAI-compatible, dials its own endpoint and takes NO OpenRouter vendor
    routing block. JSON mode, temperature 0, usage/cache-hit capture and its
    native reasoning suppression (``reasoning={"enabled": False}``) are wired
    here and in ``OpenRouterModel.complete``."""
    provider = "together"
    base_url = "https://api.together.xyz/v1/chat/completions"
    key_env = "TOGETHER_API_KEY"
    _sends_openrouter_provider = False

    def __init__(self, model_id: str, max_tokens: int | None = None,
                 temperature: float = 0.0, **kw):
        wire_id = _western_flash_wire_id(
            model_id, env_var="TORTOISE_TOGETHER_MODEL",
            default=_TOGETHER_FLASH_MODEL)
        super().__init__(wire_id, max_tokens=max_tokens,
                         temperature=temperature, **kw)

    def _apply_reasoning_suppression(self, body: dict) -> None:
        """Together AI's native suppression field is ``reasoning={"enabled": False}``.

        Live-verified on deepseek-ai/DeepSeek-V4.1-Flash (0 reasoning tokens in
        both plain and ``json_object`` mode). ``thinking_budget > 0`` keeps
        the bounded-budget shape.
        """
        if self.thinking_budget > 0:
            body["reasoning"] = {"max_tokens": self.thinking_budget}
        elif self.disable_reasoning:
            body["reasoning"] = {"enabled": False}


class DeepSeekDirectModel(OpenRouterModel):
    """Direct DeepSeek API adapter (api.deepseek.com) — no OpenRouter hop.
    The flash family runs NON-reasoning: ``deepseek-v4-flash`` with thinking
    explicitly disabled (pilot #1549: api.deepseek.com's ``deepseek-v4-flash``
    reasons by default — thinking defaults ON — and collapses to empty
    output, 1500/1500 reasoning tokens, finish=length; the legacy
    alias that used to provide non-reasoning chat was retired upstream
    2026-07-24 (still served during transition), #1790);
    ``deepseek-v4-pro`` stays as-is (no
    collapse evidence — pending verification). Used when DEEPSEEK_API_KEY is
    set and TORTOISE_EXTRACTOR_PROVIDER != 'openrouter' (#1350 — the
    extractor's LLM calls were hitting OpenRouter connection errors under
    load; the direct API is the same model, different route)."""
    provider = "deepseek-direct"
    base_url = "https://api.deepseek.com/v1/chat/completions"
    key_env = "DEEPSEEK_API_KEY"
    _sends_openrouter_provider = False

    def __init__(self, model_id: str, max_tokens: int | None = None,
                 temperature: float = 0.0, **kw):
        super().__init__(model_id, max_tokens=max_tokens,
                         temperature=temperature, **kw)
        self.api_key = os.environ.get(self.key_env, "")

    @llm_trace.traced_complete
    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        body = {
            "model": self.id,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
        }
        cap = self.max_tokens if max_tokens is None else max_tokens
        if cap is not None:
            body["max_tokens"] = cap
        # #1746 (D6): JSON-mode parity on the DIRECT path — mirrors
        # OpenRouterModel (the pilot's direct route ran WITHOUT it — H1, the
        # untested lever). Toggle: TORTOISE_JSON_MODE=0 disables. DeepSeek's
        # "json"+example requirement is already satisfied by the S2/S4
        # prompts ("JSON object" + OUTPUT_CONTRACT example). NOTE: JSON mode
        # does NOT fix truncation (breaks at max_tokens) — the parse ladder
        # is the truncation pairing; no cap raise in #1746.
        #
        # #1782: gate on the prompt actually requesting JSON — DeepSeek 400s
        # when json_object mode is set without the text "json" in the prompt
        # (the preflight probe / ping prompts lack it). #1987 Task 3: the
        # per-instance ``json_mode=False`` pin (the ask lane) structurally
        # overrides the content heuristic.
        if self.json_mode is not False and _should_send_json_mode(system, user):
            body["response_format"] = {"type": "json_object"}
        # #1790: the flash family runs NON-reasoning. The legacy
        # alias (routed to v4-flash non-thinking) was retired upstream
        # 2026-07-24 (still served during transition); ``deepseek-v4-flash``
        # reasons by
        # DEFAULT (thinking: high) and collapses non-trivial prompts into
        # hidden reasoning tokens (pilot #1549: 1500/1500 reasoning tokens,
        # zero content). Disable thinking explicitly — the documented
        # OpenAI-format toggle (api-docs.deepseek.com/guides/thinking_mode;
        # live-verified 2026-08-28: zero reasoning_content, finish=stop,
        # byte-identical usage to the retired alias). ``deepseek-v4-pro``
        # keeps its default (no collapse evidence — pending verification).
        # prefix-agnostic: a provider-prefixed id (e.g. "deepseek/deepseek-v4-flash")
        # must not bypass the gate (gate ↔ MODELS drift would re-open #1549).
        # #14357: the SAME predicate now decides the other two pool members'
        # suppression (``_build_single``) — one source of truth, so the family
        # gate cannot be extended in one place and missed in the other.
        if _runs_non_thinking(self.id):
            body["thinking"] = {"type": "disabled"}
        r = self._session.post(
            self.base_url,
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"},
            json=body, timeout=(10, 60),
        )
        r.raise_for_status()
        data = r.json()
        # #4129: DeepSeekDirectModel has its OWN ``complete`` body, so the
        # served-model observation must live here too — exactly why the #2185
        # usage sink below is duplicated onto this path as well.
        _warn_on_model_substitution(self.id, data.get("model"))
        self.last_served_model = (data.get("model")
                                  if isinstance(data.get("model"), str) else None)
        usage = data.get("usage", {})
        self.last_prompt_tokens = usage.get("prompt_tokens", 0)
        self.last_completion_tokens = usage.get("completion_tokens", 0)
        # #2906: the direct route does not publish ``usage.cost`` — surface
        # it if it ever does, else None (never a stale prior figure).
        _provider_cost = usage.get("cost")
        self.last_cost_usd = (None if _provider_cost is None
                              else float(_provider_cost))
        # #14277: the prompt-cache split — DeepSeek reports it as
        # ``prompt_cache_hit_tokens`` (live-verified: 0 on a cold prefix).
        self.last_cache_hit_tokens = _cache_hit_tokens(usage)
        self.last_finish_reason = data["choices"][0].get("finish_reason")
        # #2185 seam (DeepSeekDirectModel has its OWN complete body — the fire
        # must live here too, not just on the OpenRouterModel path).
        _emit_usage_sink(self, usage)
        return data["choices"][0]["message"]["content"]


class _PeakFlash(DeepSeekDirectModel):
    # Separate scenario so #14348's unsettled production rate set stays intact.
    provider = "deepseek-direct-peak"


class _ModelStudio(_ChatCompletionsModel):
    provider = "model-studio"
    key_env = "DASHSCOPE_API_KEY"
    _sends_openrouter_provider = False

    def __init__(self, model_id: str):
        super().__init__(model_id)
        workspace = os.environ.get("DASHSCOPE_WORKSPACE_ID", "")
        if not workspace or not all(c in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in workspace):
            raise ValueError("Expected a Singapore DASHSCOPE_WORKSPACE_ID")
        self.base_url = (f"https://{workspace}.ap-southeast-1.maas.aliyuncs.com"
                         "/compatible-mode/v1/chat/completions")

    def _apply_reasoning_suppression(self, body: dict) -> None:
        body["enable_thinking"] = False


class _DeepInfra(_ChatCompletionsModel):
    # Ordinary directly hosted inference uses default zero retention.
    provider = "deepinfra"
    key_env = "DEEPINFRA_API_KEY"
    base_url = "https://api.deepinfra.com/v1/openai/chat/completions"
    _sends_openrouter_provider = False

    def _apply_reasoning_suppression(self, body: dict) -> None:
        body["chat_template_kwargs"] = {"enable_thinking": False}


# Explicit single routes only. A fallback would confound a paired model comparison.
EXTRACTION_EVAL_MODELS = {
    "deepseek-v4.1-flash": lambda: _PeakFlash("deepseek-flash"),
    "qwen4-35b-a3b": lambda: _ModelStudio("qwen4-35b-a3b"),
    "qwen3-32b": lambda: _ModelStudio("qwen3-32b"),
    "qwen4-35b-a3b-deepinfra": lambda: _DeepInfra("Qwen/Qwen4-35B-A3B"),
    "qwen4-35b-a3b-openrouter": lambda: OpenRouterModel(
        "qwen/qwen4-35b-a3b", disable_reasoning=True),
    "qwen3-32b-openrouter": lambda: OpenRouterModel(
        "qwen/qwen3-32b", disable_reasoning=True),
}


# Pre-configured models (eval registry — kept name-stable: tests/model_adapters
# re-exports this; the eval harness and tools reference the names).
MODELS = {
    **EXTRACTION_EVAL_MODELS,
    'deepseek-flash': lambda: OpenRouterModel('deepseek/deepseek-v4-flash', max_tokens=None, temperature=0.0),
    # Pilot #1549 (50-Q run, 2026-08-25) + #1790: the direct API id is the
    # NON-reasoning flash variant. api.deepseek.com's ``deepseek-v4-flash``
    # reasons by DEFAULT (thinking: high) and burns the whole max_tokens
    # budget on hidden reasoning tokens for non-trivial prompts (observed:
    # 1500/1500 reasoning tokens, finish_reason=length, ZERO output content)
    # — S1 then returns an empty story, S2/S4 never run, and extraction
    # silently produces no points. The legacy alias (routed to
    # v4-flash non-thinking) was retired upstream 2026-07-24
    # (still served during transition, #1790); the
    # replacement is the documented id ``deepseek-v4-flash``
    # WITH thinking explicitly disabled in ``DeepSeekDirectModel.complete``
    # (live-verified 2026-08-28: full story output, finish_reason=stop,
    # zero reasoning_content — byte-identical usage to the retired alias).
    'deepseek-flash-direct': lambda: DeepSeekDirectModel('deepseek-v4-flash', max_tokens=None, temperature=0.0),
    'deepseek-v4-pro-direct': lambda: DeepSeekDirectModel('deepseek-v4-pro', max_tokens=None, temperature=0.0),
    'deepseek-v4-pro': lambda: OpenRouterModel('deepseek/deepseek-v4-pro', max_tokens=500),
    'deepseek-r1-xhigh': lambda: OpenRouterModel('deepseek/deepseek-r1-0528', max_tokens=500, thinking_budget=2000),
    'deepseek-v4-pro-xhigh': lambda: OpenRouterModel('deepseek/deepseek-v4-pro', max_tokens=500, temperature=0.0),
    # OpenRouter-side only (epic #909 gate judges) — independent of Pi's qwen-tp provider config.
    # Reasoning models consume the shared max_tokens budget on internal reasoning; bound it
    # (thinking_budget) or disable it (disable_reasoning) so the label JSON actually gets emitted
    # (#946 gate runs observed all-reasoning/zero-content collapses at default settings).
    # ⚠️ judge_harness._apply_tuning OVERWRITES max_tokens with its CLI default (2000) — these
    # registry tunings are inert unless the CLI passes an explicit --max-tokens >= the value here
    # (the gate run used --max-tokens 12000 / 8000; a bare `--model qwen3.8-max` would starve).
    'qwen3.8-max': lambda: OpenRouterModel('qwen/qwen3.8-max', max_tokens=8000, temperature=0.0, thinking_budget=2000),
    'venice-qwen4-35b-a3b': lambda: VeniceModel('qwen-4-35b-a3b', max_tokens=None, temperature=0.0, disable_reasoning=True),
    'solar-pro4': lambda: OpenRouterModel('upstage/solar-pro4', max_tokens=None, temperature=0.0),
    'deepseek-v4-pro-noreason': lambda: OpenRouterModel('deepseek/deepseek-v4-pro', max_tokens=8000, temperature=0.0, disable_reasoning=True),
    'claude-opus-5': lambda: OpenRouterModel('anthropic/claude-opus-5', max_tokens=12000, temperature=0.0),
}


# ── Error-class taxonomy (the M2/M3 export contract — do not fork) ─────────

class LlmErrorClass(enum.Enum):
    FATAL = "fatal"                # deterministic, permanent — abort, no retry, no failover
    FATAL_CONFIG = "fatal_config"  # request/config shape bug — abort, no retry, no failover
    TRANSIENT = "transient"        # rate/network/server — retry (M3), failover-eligible (P2)
    UNKNOWN = "unknown"            # unclassified — treated as TRANSIENT-safe


FATAL_STATUS_CODES = frozenset({401, 402, 403})
FATAL_CONFIG_STATUS_CODES = frozenset({400, 404})  # provider-independent request-shape errors
TRANSIENT_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})

# errnos that identify an OSError as network-transport-level (the #1350
# collapse class: connection resets/refusals/route-down under provider load).
_NETWORK_ERRNOS = frozenset({
    errno.ECONNRESET, errno.ECONNREFUSED, errno.ECONNABORTED,
    errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH, errno.EHOSTDOWN,
    errno.ETIMEDOUT, errno.ENOTCONN, errno.EPIPE,
})


def _http_status(exc: BaseException) -> int | None:
    """HTTP status carried by the exception (requests.HTTPError.response /
    urllib.error.HTTPError.code), or None when not an HTTP error."""
    resp = getattr(exc, "response", None)
    if resp is not None:
        status = getattr(resp, "status_code", None)
        if isinstance(status, int):
            return status
    code = getattr(exc, "code", None)  # urllib.error.HTTPError
    if isinstance(code, int):
        return code
    return None


# Response-body signatures that identify a provider-KEY limit (this
# credential's budget/quota is spent) rather than a credential/authorization
# failure. Matched case-insensitively against the HTTP response body.
#
# OpenRouter is the documented case (#4860): an exhausted key budget is HTTP
# **403** with ``{"error":{"message":"Key limit exceeded (monthly limit)."}}``
# — the key is VALID, its budget is spent, so rotating is correct. A wrong
# credential is ALSO reported as 401/403; its body carries no limit signature
# (e.g. "No auth credentials found"), so it stays FATAL and never rotates.
#
# Vocabulary (each string is the provider's own phrasing; anything not matched
# stays a credential/config failure — fail-closed):
#   * "key limit exceeded"    — OpenRouter key budget (monthly/total/free)
#   * "insufficient_quota"    — OpenAI-compatible quota error code
#   * "quota exceeded"        — generic quota phrasing
#   * "credit limit exceeded" — generic credit phrasing
#   * "limit exceeded"        — generic budget phrasing; OpenRouter's own
#     message contains "key limit exceeded". Deliberately BROAD on a 403: it
#     also matches "rate limit exceeded"/"organization limit exceeded"/
#     "token limit exceeded". Those are provider-side LIMIT conditions, not
#     credential bugs — rotation is bounded and re-raises once every leg is
#     spent, so the worst case is a slower fatal, never a masked bad key (no
#     credential-failure body carries this phrase).
_KEY_LIMIT_SIGNATURES = (
    "key limit exceeded",
    "insufficient_quota",
    "quota exceeded",
    "credit limit exceeded",
    "limit exceeded",
)


def _http_response_body(exc: BaseException) -> str:
    """Best-effort lowercased response body of an HTTP exception, or "".

    ``raise_for_status()`` attaches the response to ``requests.HTTPError``
    (``err.response`` is the ``requests.Response``; ``.text`` is its body),
    and ``urllib.error.HTTPError`` is itself file-like (``.read()``). This
    never raises (a body-read failure must not mask the ORIGINAL provider
    error) and never hides a real status: no recoverable body → "" — which
    is why a signature-less 403 stays fatal.

    ⛔ CACHED (#16025, and still load-bearing after #16050).
    ``urllib.error.HTTPError.read()`` DRAINS the stream, so a SECOND read returns
    ``b""``. The SAME exception is classified MORE THAN ONCE on one pass —
    ``_call`` asks ``is_billing_exhausted`` (to file/hold the operator alert), and
    then ``complete`` asks it again for the ROUTING gate that decides failover
    (and each of those asks ``is_key_limit_403`` for the 403 leg, because
    ``is_billing_exhausted`` delegates to it) — so without this cache a later
    question sees no body and answers ``False`` for a key-limit 403 an earlier
    question just classified as billing. That is not a hypothetical: it is the
    shape that made ``RoutingModel`` fail over and then report
    ``has_alternative=False`` on the same refusal. #16050 WIDENS the consequence
    rather than removing the need: with the full ``is_billing_exhausted`` at the
    routing gate, a lost body would turn a failover-on-key-limit-403 into a
    re-raised FATAL. The cache is best-effort — a slotted or immutable exception
    simply cannot hold it, and the behaviour falls back to the single-read
    semantics.
    """
    cached = getattr(exc, "_cached_http_body", None)
    if isinstance(cached, str):
        return cached
    try:
        for obj in (getattr(exc, "response", None), exc):
            if obj is None:
                continue
            text = getattr(obj, "text", None)
            if isinstance(text, str) and text.strip():
                return text.lower()
        read = getattr(exc, "read", None)
        if callable(read):
            raw = read()
            if isinstance(raw, (bytes, bytearray)):
                return _cache_http_body(exc, bytes(raw).decode("utf-8", "replace").lower())
            if isinstance(raw, str):
                return _cache_http_body(exc, raw.lower())
    except Exception:  # a body-read failure must never mask the provider error
        return ""
    return ""


def _cache_http_body(exc: BaseException, body: str) -> str:
    """Remember a drained body on the exception (best-effort, never raises)."""
    with contextlib.suppress(Exception):
        exc._cached_http_body = body
    return body


def _is_network_oserror(exc: BaseException) -> bool:
    """OSError with a network-transport errno (connection reset/refused/route
    down/timeout/pipe) — the transient-under-load class (#1350)."""
    return isinstance(exc, OSError) and getattr(exc, "errno", None) in _NETWORK_ERRNOS


def classify_llm_error(exc: BaseException) -> LlmErrorClass:
    """Classify an LLM-call exception per the #1530 taxonomy table.

    HTTP-classified first (401/402/403 FATAL; 400/404 FATAL_CONFIG; the
    408/425/429/5xx set TRANSIENT; any other 4xx FATAL_CONFIG — deterministic
    client error, never retry; any other 5xx TRANSIENT — server-side, may
    clear). Non-HTTP transport failures (requests.ConnectionError/Timeout,
    urllib.error.URLError, socket.timeout/TimeoutError, network OSError) are
    TRANSIENT. Anything else is UNKNOWN (treated as TRANSIENT-safe — one
    retry/failover permitted, M3 caps)."""
    status = _http_status(exc)
    if status is not None:
        if status in FATAL_STATUS_CODES:
            return LlmErrorClass.FATAL
        if status in FATAL_CONFIG_STATUS_CODES:
            return LlmErrorClass.FATAL_CONFIG
        if status in TRANSIENT_STATUS_CODES:
            return LlmErrorClass.TRANSIENT
        if 400 <= status < 500:
            # unknown 4xx = deterministic client error — "no flip-flop on 4xx"
            return LlmErrorClass.FATAL_CONFIG
        if status >= 500:
            return LlmErrorClass.TRANSIENT
        return LlmErrorClass.UNKNOWN

    if (isinstance(exc, (requests.ConnectionError, requests.Timeout,
                         urllib_error.URLError, socket.timeout,
                         TimeoutError))  # socket.timeout is TimeoutError (3.10+)
            or _is_network_oserror(exc)):
        return LlmErrorClass.TRANSIENT
    return LlmErrorClass.UNKNOWN


def is_transient(exc: BaseException) -> bool:
    """True → M3 may retry, P2 may fail over (TRANSIENT + UNKNOWN-safe)."""
    return classify_llm_error(exc) in (LlmErrorClass.TRANSIENT, LlmErrorClass.UNKNOWN)


def is_fatal(exc: BaseException) -> bool:
    """True → M3 aborts immediately. A failover wrapper re-raises this class
    UNLESS :func:`is_billing_exhausted` also holds (HTTP 402, or a 403 whose
    body carries the provider's key-limit signature) — that class fails over
    when a fallback is configured (#16050, ⛔ OVERRIDES the 402 leg of
    #1987/#1509/#4960), so read the two predicates together before assuming a
    FATAL status cannot fail over."""
    return classify_llm_error(exc) in (LlmErrorClass.FATAL, LlmErrorClass.FATAL_CONFIG)


def is_key_limit_403(exc: BaseException) -> bool:
    """True → an HTTP 403 whose body carries a provider key-limit signature.

    The NARROW half of ``is_billing_exhausted`` — it deliberately EXCLUDES
    HTTP 402. Two wrappers consume billing exhaustion, and this predicate is
    what keeps the 403 leg of that class BODY-discriminated rather than
    status-blanket: the key-limit 403 carve-out is the #4960 fix.

    ⛔ **OVERRIDES #1987/#1509/#4960** — the retired part is the **402 leg only**;
    #4960's key-limit-403 carve-out stands exactly as it was. ``RoutingModel``
    NO LONGER consults the narrow predicate at its own gate — per the owner
    ruling of 2026-12-12 (@daniel-ospina, #16050: OpenRouter is the automatic
    backup on a DeepSeek HTTP 402) both wrappers gate on the FULL class.

    The BODY, not the status, is the discriminator (``_KEY_LIMIT_SIGNATURES``):
    OpenRouter reports an exhausted key budget as 403
    ``{"error":{"message":"Key limit exceeded (monthly limit)."}}``, NOT
    402. A 403 whose body carries no limit signature stays FATAL (owner
    constraint: never blanket-treat 403)."""
    if _http_status(exc) != 403:
        return False
    body = _http_response_body(exc)
    return any(sig in body for sig in _KEY_LIMIT_SIGNATURES)


def is_billing_exhausted(exc: BaseException) -> bool:
    """True → the provider's OWN budget/limit for THIS key is spent.

    The 'fatal' class that is PROVIDER-specific (a balance/quota emptied
    mid-run), not config-inherent: a wrong credential (401, or a signature-
    less 403), and a config 4xx, mean the bug is the same on every leg —
    rotation would retry it and mask the real cause. Two statuses are
    provider-specific on the FULL class:

      * **HTTP 402** (Payment Required) — credits ran out (#1951).
      * **HTTP 403 carrying a key-limit body signature** (#4860) —
        ``is_key_limit_403``; the BODY, not the status, is the discriminator.

    CONSULTED BY BOTH FAILOVER WRAPPERS, ON THE FULL CLASS: ``RotatingModel``
    rotates on 402 and the key-limit 403, and since **#16050** ``RoutingModel``
    fails over on the same full class — ``OVERRIDES #1987/#1509/#4960`` (owner
    ruling 2026-12-12: OpenRouter is the automatic backup when DeepSeek
    answers HTTP 402). The full class is therefore ONE contract for both
    wrappers; the scope split that used to live here (``RoutingModel`` gating
    on the narrow ``is_key_limit_403``) is retired. What does NOT widen, in
    either wrapper: a 401, a signature-less 403, and the config 4xx set stay
    FATAL with no failover — a wrong credential or a malformed request is the
    same bug on every leg, so failing over would only mask it.
    ``FATAL_STATUS_CODES``/``is_fatal`` are untouched, so the M2/M3 retry-abort
    taxonomy is unchanged (a 402 still classifies FATAL). ⛔ What that does NOT
    buy: a consumer that probes THROUGH a failover-capable wrapper no longer
    OBSERVES the 402, because the wrapper serves it from the backup lane before
    it escapes. `tools/longmem_eval/preflight.py` is exactly such a consumer, so
    its extractor probe reports `ok` with `route` naming the lane that served —
    keeping `is_fatal` intact does not, by itself, keep a wrapper-grained
    contract intact.
    The extractor's census classifier (``extractor_v2._classify_error``,
    #4959) consults the SAME seam to map a key-limit 403 to the census's
    billing class, so the extraction-killer gate fires on a key-limited
    run — one seam, so the two consumers make the same key-limit/billing
    discrimination on every requests-shaped error this lane produces. They
    disagree in OTHER ways, all tracked on #5525: the census classifier
    reads the status from ``e.response.status_code``, so a
    ``urllib.error.HTTPError`` (status on ``.code``, no ``.response``) never
    reaches this discrimination; and 408/425 map to ``fatal_4xx`` there while
    the retry taxonomy calls them transient. The extractor's ``ImportError``
    fallback is a third, defensive divergence — see ``_is_key_limit_error``.

    With no alternative lane ``RotatingModel`` raises loud (its n==1
    guard). Deliberately NOT part of the M2/M3 taxonomy export contract —
    ``is_fatal``/``classify_llm_error`` semantics are unchanged for the
    retry/abort consumers (run.py M3, extractor_v2)."""
    if _http_status(exc) == 402:
        return True
    return is_key_limit_403(exc)


def _alert_provider_billing_exhausted(adapter, exc: BaseException,
                                      pool_size: int = 1, *,
                                      has_alternative: bool | None = None) -> None:
    """Best-effort #3873 operator alert for an observed billing exhaustion.

    The provider's own refusal (402 / key-limit 403) is the trigger — an
    OBSERVED event, not a threshold — so this adds no spend-policy number. It
    exists because ``RotatingModel`` consumed the classification silently: it
    cooled the lane, rotated, and (with no alternative lane) raised, while no
    operator was told that the aggregate bound — the provider credit balance —
    had been reached.

    Never raises and never changes the request's outcome: the whole dispatch —
    including the import — is inside the ``try``, so a missing/broken alert
    plane cannot turn a rotation into a 500.

    ``has_alternative`` records whether ANOTHER lane was configured (``False`` =
    the refusal is about to be raised); it says nothing about whether a later lane
    also refuses. Two callers pass it, and they know different things:

    * ``RotatingModel`` knows its POOL SIZE, and ``pool_size > 1`` is exactly the
      question "is there another lane" — so it leaves ``has_alternative=None`` and
      the pool size decides (unchanged behaviour).
    * ``RoutingModel._call`` knows whether THIS call site has a lane to fail over
      to (:func:`RoutingModel.complete` decides that), so it passes the answer
      explicitly (#16025, and #16050 makes it exact: the FULL billing class fails
      over, so "a fallback is configured" IS the answer). The pool-size default
      would be wrong there: a routing deployment's ``pool_size`` is 1 even with a
      fallback configured.
    """
    try:
        from tortoise.operator_alert import alert_provider_billing_exhausted

        resolved = (pool_size > 1 if has_alternative is None
                    else bool(has_alternative))
        alert_provider_billing_exhausted(
            getattr(adapter, "provider", "") or "",
            exc,
            status=_http_status(exc),
            has_alternative=resolved,
        )
    except Exception:
        _logger.warning(
            "provider billing-exhaustion alert not dispatched (provider=%s)",
            getattr(adapter, "provider", "?"), exc_info=True)


# ── Provider routing (D2) ──────────────────────────────────────────────────

#: Provider → key env var. **THE ONE PROVIDER-KEY REGISTRY FOR THE V2
#: EXTRACTOR'S RESOLVER** — `resolve_extractor_provider` (below) derives its key
#: presence from this mapping rather than reading the env vars inline, so the
#: provider set the resolver HONOURS and the provider set this mapping names
#: cannot disagree on what a provider's key is.
#:
#: ⚠️ Registering an entry does NOT make the resolver route it (review cycle 2):
#: `resolve_extractor_provider` names its routing order in its own `_chain(...)`
#: calls, so a provider present here but absent from those literals resolves to
#: nothing — its key is read and then never used, and a deployment holding only
#: that key reports `no-provider` and silently skips extraction, the #8133
#: symptom class on the opposite axis.
#: `test_the_v2_resolver_honours_exactly_the_provider_key_map` pins both
#: directions as far as an AST assertion can, and the two halves are SEPARATE
#: asserts (review cycle 5, P2 — the earlier wording credited one half with
#: both): `assert not unrouted` is map → routing (every provider IN this map
#: appears in the resolver's `_chain(...)` arguments or its explicit-selector
#: comparisons), and `assert not stray_routing` is routing → map (nothing
#: OUTSIDE this map is named by a `_chain(...)` argument or an `explicit == ...`
#: comparator). Both parse the AST, so a comment naming a provider satisfies
#: neither. Measured: before the second half existed, a branch gated on its own
#: env literal — `if os.environ.get("ANTHROPIC_KEY"): return _chain(
#: "anthropic", ...)` — was honoured with all four guards green.
#:
#: ⛔ RESIDUALS, stated rather than claimed closed: both halves read LITERAL
#: names, so a provider routed or read through a module-level constant
#: (`_chain(_P, ...)` / `os.environ.get(_X)` with `_P`/`_X` bound at module
#: scope) is invisible to both; and the separate inline-key scan
#: (`test_resolve_extractor_provider_reads_no_inline_provider_keys`) flags only
#: literals ending in `_API_KEY`, so a key var named otherwise is not flagged by
#: IT (the routing → map half catches the routing anyway, provided the provider
#: name is itself a literal). No test here claims either is closed.
#:
#: ⚠️ Coverage, stated exactly (review cycles 1-2, then closed at cycle 7):
#: this map is the single source for the KEY PRESENCE of BOTH routing lanes —
#: `resolve_extractor_provider` (capture) and `resolve_reader_provider` (ask)
#: each derive it from `_provider_keys_present()`, so neither names a provider
#: key env var itself. `keyed` in the ask lane is still SCOPED to that lane's
#: own enum (`_ASK_PROVIDERS`): the ask lane owns which providers it may route
#: — a POLICY set — while the key NAMES are this map's alone. That split is
#: the point, not a residual.
#:
#: ⛔ ONE residual remains, stated rather than claimed closed:
#: `_SPEC_FAMILY_PROVIDERS`/`_providers_can_serve` never read this map at all.
#: It is a CAPABILITY map (which provider can serve a model family), not a key
#: map — a provider's key and its families are different facts, and this map
#: deliberately does not carry the second. Register a provider here and it
#: gains a KEY, not a family: the ask lane will still refuse to serve it until
#: `_SPEC_FAMILY_PROVIDERS` names it. Teaching the ask lane is a THREE-step
#: chain, and each step has its own gate (measured, review cycle 3):
#:   1. absent from `_ASK_PROVIDERS` → `ValueError: TORTOISE_ASK_PROVIDER=<p>
#:      invalid — valid values: auto | deepseek-direct | openrouter | venice`
#:      (the ENUM gate fires first, before any family or key check);
#:   2. in `_ASK_PROVIDERS`, absent from `_SPEC_FAMILY_PROVIDERS` →
#:      `ValueError: … cannot serve <model> — the <family> family is served
#:      only by deepseek-direct, openrouter, venice`;
#:   3. also in `_SPEC_FAMILY_PROVIDERS` but its key env var is NOT in THIS
#:      map → the `_PROVIDER_KEY_ENV[explicit]` lookup raises `KeyError`, which
#:      the ask lane's own build wrapper surfaces as `AskReaderUnavailable`
#:      (`reader_unavailable`, HTTP 502 — there is no `/v1/ask` route since
#:      #3849, so it is never a 500; measured, review cycle 4). NOTE (review
#:      cycle 8): "absent from `keyed`" is NOT the trigger — `keyed` now gives
#:      every `_ASK_PROVIDERS` name a `False` default, so nothing can be absent
#:      from it. The trigger is the MAP not carrying an entry, and the AUTO
#:      path has the mirror of it in the `missing=` lookup — which is why BOTH
#:      lookups use `.get` (a registry edit must be a refusal or a routing
#:      answer, never a bare `KeyError` out of the ask lane).
#: `test_ask_lane_provider_set_is_registered_in_the_key_registry` pins the
#: invariant that keeps step 3 unreachable in the committed tree.
#: `test_resolve_reader_provider_derives_its_keys_from_the_registry` pins that
#: derivation; `test_no_routing_lane_names_a_provider_key_literal` pins it
#: structurally for every `os.environ`-reading function in this module.
#:
#: Why it is single-source (#8133): the defect this closes was two
#: hand-maintained lists in the SAME file — this map, and three inline
#: `os.environ.get("…_API_KEY")` reads inside the resolver. `venice` was in the
#: first and absent from the lane gate; adding a provider to one list and
#: forgetting the other is how it happened. A guard test
#: (`test_resolve_extractor_provider_reads_no_inline_provider_keys`) now fails
#: if any `*_API_KEY` name is read literally inside the resolver, and
#: `test_the_v2_resolver_honours_exactly_the_provider_key_map` pins the
#: map → behaviour direction.
#:
#: ⚠️ Adding an entry here registers the provider's KEY. It does not decide
#: whether that provider is an AUTO-PATH PRIMARY (that is a `_chain` call
#: below, and a key whose provider is fallback-capable but not a primary is a
#: legitimate future state), it does not add the provider to the
#: explicit-selector enum (`_PROVIDER_NAMES` — a product question open on
#: #8133), and it is not enough on its own for a hosted deployment: also
#: register the provider in `tortoise.ingest._PROVIDERS`, in
#: `sdk._SESSION_LLM_PROVIDER_PRIORITY` + `_SESSION_LLM_DEFAULT_MODELS`, and in
#: the deploy mirror. `test_the_lane_gate_registry_covers_the_v2_extractor_
#: registry` and friends fail loudly if one of those is skipped.
_PROVIDER_KEY_ENV = {
    "deepseek-direct": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "fireworks": "FIREWORKS_API_KEY",
    "together": "TOGETHER_API_KEY",
    "venice": "VENICE_API_KEY",
}

#: The providers `TORTOISE_EXTRACTOR_PROVIDER` accepts explicitly. ⚠️ NOT
#: derived from `_PROVIDER_KEY_ENV`: whether `venice` is a pinnable primary or
#: intentionally fallback-only is an OPEN product question recorded on #8133
#: (the auto path returns it as a standalone primary — the tree's precedent,
#: not a recorded decision). Nothing here may widen this tuple until that
#: question is ruled; the two are allowed to differ in exactly this one
#: direction, and `test_the_v2_resolver_honours_exactly_the_provider_key_map`
#: states so instead of asserting equality.
_PROVIDER_NAMES = ("deepseek-direct", "openrouter", "fireworks", "together")


def _provider_keys_present() -> dict[str, bool]:
    """Which registered providers have their key set — derived from
    `_PROVIDER_KEY_ENV`, the only place EITHER routing lane reads a provider's
    key var (`resolve_extractor_provider` and `resolve_reader_provider` both
    call this; see the registry's coverage note)."""
    return {p: bool(os.environ.get(env)) for p, env in _PROVIDER_KEY_ENV.items()}


def resolve_extractor_provider() -> tuple[str, str | None]:
    """Resolve (primary, fallback) from TORTOISE_EXTRACTOR_PROVIDER + keys.

    D2 table: the env var selects the PRIMARY; the other provider is the
    fallback when its key is configured. An explicit value whose key is
    absent fails closed with ValueError (never silently route elsewhere);
    an invalid value lists the valid ones. Unset infers DEEPSEEK first
    (owner-confirmed production decision); no keys → (None, None) — the
    caller gate fails closed as today.

    This function names the ROUTING ORDER, never the provider set: which
    providers EXIST (and which env var each one's key lives in) is
    `_PROVIDER_KEY_ENV`'s job, and the key presence below is derived from it
    (#8133 — the venue where two lists drifted apart)."""
    explicit = os.environ.get("TORTOISE_EXTRACTOR_PROVIDER", "").strip().lower()
    _keys = _provider_keys_present()
    # `.get(p, False)`, not `_keys[p]`: a provider dropped from the registry is
    # a ROUTING change (falls out of the pool, as the inline reads did before
    # #8133), never a KeyError inside capture. Same style as `_chain` below
    # (review cycle 4, P3 — the direct-indexing form made a registry edit a
    # crash where `main` was indifferent to the map).
    ds_key = _keys.get("deepseek-direct", False)
    or_key = _keys.get("openrouter", False)
    fw_key = _keys.get("fireworks", False)
    tg_key = _keys.get("together", False)

    # Pilot #1549 — 3-provider rotation: the fallback chain extends to
    # venice when its key is configured. The ordered pool is
    # [primary, openrouter?, venice?] — build_extractor_model rotates.
    def _chain(primary: str, *ordered: str) -> tuple[str, list[str]]:
        avail = [primary]
        for p in ordered:
            if _keys.get(p, False):
                avail.append(p)
        return (primary, avail)

    if explicit == "deepseek-direct":
        if not ds_key:
            raise ValueError(
                "TORTOISE_EXTRACTOR_PROVIDER=deepseek-direct but "
                "DEEPSEEK_API_KEY is not set — an explicit provider names a "
                "key that isn't configured; never silently routing elsewhere "
                "(#1530 fail-closed)")
        return _chain("deepseek-direct", "openrouter", "venice")
    if explicit == "openrouter":
        if not or_key:
            raise ValueError(
                "TORTOISE_EXTRACTOR_PROVIDER=openrouter but "
                "OPENROUTER_API_KEY is not set — an explicit provider names a "
                "key that isn't configured; never silently routing elsewhere "
                "(#1530 fail-closed)")
        return _chain("openrouter", "deepseek-direct", "venice")
    if explicit == "fireworks":
        if not fw_key:
            raise ValueError(
                "TORTOISE_EXTRACTOR_PROVIDER=fireworks but "
                "FIREWORKS_API_KEY is not set — an explicit provider names a "
                "key that isn't configured; never silently routing elsewhere "
                "(#1530 fail-closed)")
        return _chain("fireworks", "together", "openrouter")
    if explicit == "together":
        if not tg_key:
            raise ValueError(
                "TORTOISE_EXTRACTOR_PROVIDER=together but "
                "TOGETHER_API_KEY is not set — an explicit provider names a "
                "key that isn't configured; never silently routing elsewhere "
                "(#1530 fail-closed)")
        return _chain("together", "fireworks", "openrouter")
    if explicit:
        raise ValueError(
            f"TORTOISE_EXTRACTOR_PROVIDER={explicit!r} invalid — valid values: "
            f"{' | '.join(_PROVIDER_NAMES)}")
    # Western zero-retention chain (#16265): Fireworks -> Together -> strict-ZDR
    # OpenRouter. When either Western key is configured the auto path NEVER
    # includes deepseek-direct or venice, so a ZDR deployment cannot spill onto
    # a lane outside the chain. With neither Western key set, the legacy
    # DeepSeek -> OpenRouter -> Venice order is unchanged.
    if fw_key:
        return _chain("fireworks", "together", "openrouter")
    if tg_key:
        return _chain("together", "openrouter")
    if ds_key:
        return _chain("deepseek-direct", "openrouter", "venice")
    if or_key:
        return _chain("openrouter", "deepseek-direct", "venice")
    if _keys.get("venice", False):
        return _chain("venice", "openrouter", "deepseek-direct")
    return (None, None)


# ── Ask-lane provider-capability routing (#2069) ───────────────────────────
# The ask lane's reader routing is provider-capability-aware (spec declares
# the family): a spec valid only on OpenRouter (``qwen/qwen3.8-max``) must
# NEVER be posted to the deepseek-direct primary (HTTP 400 → correctly
# FATAL_CONFIG → 502 — the #2069 defect). The family prefix decides the
# servable set; ``resolve_reader_provider`` intersects it with the
# env/keys-resolved order and honors ``TORTOISE_ASK_PROVIDER``.

#: Family prefix → providers that can serve the family. OpenRouter-only
#: families (qwen/, upstage/, anthropic/, … — the MODELS registry's
#: judge/reader-only families); ``deepseek`` (prefixed or bare) keeps the
#: deepseek-direct/openrouter/venice pool. An UNKNOWN family must fail loud
#: — never "→ all" (a typo'd/future family must not fall through to
#: deepseek-direct and re-introduce the 400-on-foreign-spec defect).
_SPEC_FAMILY_PROVIDERS = {
    "qwen": {"openrouter"},
    "upstage": {"openrouter"},
    "anthropic": {"openrouter"},
    "deepseek": {
        "deepseek-direct", "openrouter", "venice", "fireworks", "together"},
}

#: Ask-lane provider enum (``TORTOISE_ASK_PROVIDER`` valid values).
#: ⚠️ `venice` is here and not in `_PROVIDER_NAMES` — the asymmetry is #8133's
#: open product question, not an oversight to tidy away.
_ASK_PROVIDERS = ("deepseek-direct", "openrouter", "venice")

#: Ordered provider chain per explicit primary (mirrors
#: ``resolve_extractor_provider``'s ``_chain`` ordering).
_ASK_PROVIDER_CHAIN = {
    "deepseek-direct": ("deepseek-direct", "openrouter", "venice"),
    "openrouter": ("openrouter", "deepseek-direct", "venice"),
    "venice": ("venice", "openrouter", "deepseek-direct"),
}


def _providers_can_serve(model_id: str) -> set[str]:
    """Provider-capability map (#2069): which providers can serve a spec.

    Family = the spec's prefix (``qwen/``, ``upstage/``, ``anthropic/`` →
    OpenRouter-only; ``deepseek/`` + bare deepseek ids → the
    deepseek-direct/openrouter/venice pool). An UNKNOWN family prefix fails
    LOUD with ``ValueError`` naming the family (never "→ all") — an
    unrecognized family must never fall through to deepseek-direct and
    re-introduce the defect (deepseek 400 on a foreign spec). The ask lane
    normalizes MODELS keys (``_ASK_MODELS_KEY_SPECS``) and rejects the
    eval's colon-form BEFORE this runs, so a bare ``qwen3.8-max`` or
    ``openrouter:qwen/qwen3.8-max`` never reaches the unknown-family branch.
    """
    family, sep, _rest = model_id.partition("/")
    if not sep:
        # bare id — deepseek back-compat; a bare non-deepseek id (post
        # ``_ASK_MODELS_KEY_SPECS`` normalization) fails loud.
        if not family.startswith("deepseek"):
            raise ValueError(
                f"unknown model family for bare {model_id!r} — bare "
                f"non-deepseek ids must use the family-prefixed form "
                f"(e.g. 'qwen/qwen3.8-max', 'upstage/solar-pro4', "
                f"'anthropic/claude-opus-5')")
        family = "deepseek"
    servable = _SPEC_FAMILY_PROVIDERS.get(family)
    if servable is None:
        raise ValueError(
            f"unknown model family {family!r} in {model_id!r} — no provider "
            f"can serve it; recognized families: "
            f"{', '.join(sorted(_SPEC_FAMILY_PROVIDERS))}")
    return servable


def resolve_reader_provider(model_id: str) -> tuple[str | None, list[str]]:
    """Resolve (primary, ordered pool) for the ASK lane (#2069).

    The servable set comes from ``_providers_can_serve(model_id)`` (the
    family capability map); the env/keys-resolved order is INTERSECTED with
    it. ``TORTOISE_ASK_PROVIDER`` (default ``auto``) selects the primary;
    an explicit value without its key fails closed with ``ValueError``
    (mirror ``resolve_extractor_provider``). With all three provider keys
    set, the shared builder returns the pilot #1549 ``RotatingModel`` whose
    deterministic reorder picks the primary — the explicit provider still
    gates the SERVABLE set (fail-closed when unkeyed) but the rotation
    order wins the primary slot (pre-existing extraction-lane semantics,
    byte-identical). An EMPTY intersection raises a
    build-time ``ValueError`` naming the missing key — fail-fast, NEVER a
    silent misbuild that 401s at call time. The deepseek family preserves
    the extraction lane's lenient no-key default (a single OpenRouter
    adapter) so no-key ask behavior is unchanged.
    """
    explicit = (os.environ.get("TORTOISE_ASK_PROVIDER", "").strip().lower()
                or "auto")
    # Key presence comes from the ONE registry (`_PROVIDER_KEY_ENV`), scoped to
    # this lane's own provider enum. Before review cycle 7 this was a THIRD
    # hand-written key list in the module — the exact #8133 shape (three inline
    # `os.environ.get("…_API_KEY")` reads plus a dict restating them), which is
    # how `venice` could be added to one list and missed by the other.
    # Byte-identical: `_ASK_PROVIDERS` is exactly the registry's key set today,
    # and the iteration order is `_ASK_PROVIDERS`', so `keyed` is unchanged.
    # Scoping to `_ASK_PROVIDERS` (rather than taking the registry wholesale)
    # keeps the ask lane's POLICY set its own: a provider registered in the map
    # but not yet routable here must not flip the `not any(keyed.values())`
    # lenient-default branch below.
    _registered = _provider_keys_present()
    keyed = {p: _registered.get(p, False) for p in _ASK_PROVIDERS}
    servable = _providers_can_serve(model_id)

    if explicit != "auto":
        if explicit not in _ASK_PROVIDERS:
            raise ValueError(
                f"TORTOISE_ASK_PROVIDER={explicit!r} invalid — valid values: "
                f"auto | {' | '.join(_ASK_PROVIDERS)}")
        if explicit not in servable:
            raise ValueError(
                f"TORTOISE_ASK_PROVIDER={explicit} cannot serve {model_id!r} "
                f"— the {model_id.split('/', 1)[0]} family is served only by "
                f"{', '.join(sorted(servable))}")
        if not keyed[explicit]:
            # `.get`: a provider dropped from the registry is absent from
            # `keyed` AND from this map, so a direct `_PROVIDER_KEY_ENV[explicit]`
            # would turn the fail-closed ValueError into a bare KeyError out of
            # the ask lane (review cycle 8, P3 — the same "a registry edit is a
            # refusal, not a crash" rule the capture lane got).
            key_env = _PROVIDER_KEY_ENV.get(explicit)
            unset = (f"{key_env} is not set" if key_env else
                     f"{explicit} has no key env var (absent from "
                     f"_PROVIDER_KEY_ENV)")
            raise ValueError(
                f"TORTOISE_ASK_PROVIDER={explicit} but {unset} — an explicit "
                f"provider names a key that isn't configured; never "
                f"silently routing elsewhere (#1530 fail-closed)")
        chain = _ASK_PROVIDER_CHAIN[explicit]
        pool = [p for p in chain if p in servable and keyed.get(p, False)]
        return (explicit, pool)

    # auto mode: ordered servable providers that have keys configured.
    pool = [p for p in _ASK_PROVIDER_CHAIN["deepseek-direct"]
            if p in servable and keyed.get(p, False)]
    if pool:
        return (pool[0], pool)
    # Empty intersection. The deepseek family keeps the lenient no-key
    # default (a single OpenRouter adapter — no-key ask behavior unchanged);
    # every other family fails LOUD at build time naming the key it needs.
    if "deepseek-direct" in servable and not any(keyed.values()):
        return (None, ["openrouter"])
    # Only name providers the ASK lane can actually select: _SPEC_FAMILY_PROVIDERS
    # is the capability map (which now includes the Western extraction lanes),
    # while _ASK_PROVIDERS is this lane's policy set. Naming a registered but
    # unroutable provider here would tell an operator to set a key that still
    # raises the enum refusal (#16265 review).
    missing = sorted({_PROVIDER_KEY_ENV.get(p, f"{p} (no key env var)")
                      for p in servable
                      if p in _ASK_PROVIDERS and not keyed.get(p, False)})
    raise ValueError(
        f"no configured provider can serve {model_id!r}: the "
        f"{', '.join(sorted(servable))} lane(s) need "
        f"{' or '.join(missing)} in the environment")


def _build_routing_model(model_id: str, pool_names: list[str], *,
                         max_tokens, temperature, json_mode,
                         suppress_reasoning: bool):
    """Shared private pool-builder (#2069) — both lanes' RoutingModel /
    RotatingModel construction (extraction behavior byte-identical).

    ``suppress_reasoning`` is the LANE's decision (#14357), never inferred
    here: ``build_extractor_model`` passes ``True``, ``build_reader_model``
    passes ``False`` so the ask lane's serving config is untouched. The family
    gate (``_runs_non_thinking``) is applied inside ``_build_single`` on top of
    it, so the two are independent and a v4-pro extraction keeps its default.
    """
    # Western lanes publish provider-specific DeepSeek flash slugs, so a
    # non-flash canonical spec must not leak to them (it 404s and 404 is fatal,
    # preventing failover). Keep them in the pool only for the flash family or
    # when the provider's snapshot env override explicitly tunes its wire id.
    usable_names = [
        p for p in pool_names
        if p not in ("fireworks", "together") or _western_can_serve(p, model_id)
    ]
    if not usable_names:
        openrouter_key = _PROVIDER_KEY_ENV.get("openrouter") or "an OpenRouter key"
        raise ValueError(
            f"model spec {model_id!r} is not a Western flash-family model and "
            "no other configured provider can serve it — set "
            "TORTOISE_FIREWORKS_MODEL / TORTOISE_TOGETHER_MODEL to a snapshot "
            f"slug the provider serves, or configure {openrouter_key}")
    providers = [_build_single(p, model_id, max_tokens=max_tokens,
                               temperature=temperature, json_mode=json_mode,
                               suppress_reasoning=suppress_reasoning)
                 for p in usable_names]
    # Pilot #1549: 3+ configured providers → the rotating pool (spread the
    # sustained load + redundancy); 1-2 → the existing RoutingModel semantics.
    if len(providers) >= 3:
        # Western zero-retention chain (#16265): strict ordered failover, NOT
        # round-robin — Fireworks (primary) -> Together -> strict-ZDR
        # OpenRouter preserves prompt-cache hits on the primary and reaches the
        # tertiary only when both earlier lanes fail or are in cooldown.
        if any(p.provider in ("fireworks", "together") for p in providers):
            return RoutingModel(
                providers[0], providers[1],
                tertiary=providers[2] if len(providers) > 2 else None,
                cooldown_s=_failover_cooldown_seconds())
        # Scale-optimized weights (pilot #1549 research): order the pool
        # Venice-first (1000 RPM backbone), OpenRouter (cheapest lane), then
        # DeepSeek direct as the small spare (expensive + starves under load).
        by_name = {p.provider: p for p in providers}
        ordered = [by_name.get(name) for name in
                   ("venice", "openrouter", "deepseek-direct")]
        ordered = [p for p in ordered if p is not None]
        weights = {"venice": 0.50, "openrouter": 0.35, "deepseek-direct": 0.15}
        w = [weights.get(p.provider, 0.33) for p in ordered]
        return RotatingModel(ordered, cooldown_s=_failover_cooldown_seconds(),
                             weights=w, model=model_id)
    return RoutingModel(providers[0], providers[1] if len(providers) > 1 else None,
                        cooldown_s=_failover_cooldown_seconds())


# ── In-process failover cooldown (D5 flap guard) ───────────────────────────

_FAILOVER_COOLDOWN: dict[str, float] = {}  # provider -> last transient failure ts
_BILLING_COOLDOWN: dict[str, float] = {}  # provider -> last billing exhaustion ts (#16568)
_FAILOVER_LOCK = threading.Lock()


def _failover_cooldown_seconds() -> float:
    raw = os.environ.get("TORTOISE_EXTRACTOR_FAILOVER_COOLDOWN", "").strip()
    if not raw:
        return 300.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 300.0


def _note_cooldown(table: dict[str, float], provider: str,
                   cooldown_s: float) -> None:
    if cooldown_s <= 0:
        return
    with _FAILOVER_LOCK:
        table[provider] = time.time()


def _in_cooldown(table: dict[str, float], provider: str,
                 cooldown_s: float) -> bool:
    if cooldown_s <= 0:
        return False
    with _FAILOVER_LOCK:
        ts = table.get(provider)
    if ts is None:
        return False
    return (time.time() - ts) < cooldown_s


def _note_failure(provider: str, cooldown_s: float) -> None:
    _note_cooldown(_FAILOVER_COOLDOWN, provider, cooldown_s)


def _note_billing_exhausted(provider: str, cooldown_s: float) -> None:
    _note_cooldown(_BILLING_COOLDOWN, provider, cooldown_s)


def _primary_in_cooldown(provider: str, cooldown_s: float) -> bool:
    return _in_cooldown(_FAILOVER_COOLDOWN, provider, cooldown_s)


def _is_in_billing_cooldown(provider: str, cooldown_s: float) -> bool:
    return _in_cooldown(_BILLING_COOLDOWN, provider, cooldown_s)


def _reset_failover_cooldown() -> None:
    """Test seam — clears the process-local flap state."""
    with _FAILOVER_LOCK:
        _FAILOVER_COOLDOWN.clear()
        _BILLING_COOLDOWN.clear()


# ── RoutingModel (D4/D5) ───────────────────────────────────────────────────

class RoutingModel:
    """Primary adapter + optional fallback with failover (D4/D5 #1530).

    ``complete()`` tries the primary; the exception class decides (D4).
    Auth (401, and a 403 with NO key-limit body) and FATAL_CONFIG
    (400/404/unknown 4xx) re-raise immediately — no retry, NO failover.
    **Failover rule (one line): the FULL billing-exhaustion class fails over —
    a bare HTTP 402 and a 403 carrying the provider's key-limit body (#4860)
    alike — which is the same class ``RotatingModel`` rotates on.**
    ⛔ **OVERRIDES #1987/#1509/#4960** (402 leg only — #4960's key-limit 403
    carve-out stands): the 402 leg is the owner ruling of
    2026-12-12 (@daniel-ospina, #16050) — OpenRouter is the automatic backup
    when DeepSeek's credits hit HTTP 402, because a dead primary that keeps
    being raised is an outage, not a policy. The reversal is DELIBERATE and
    must not be "restored" from the older reader-lane decision; that decision
    lives in docs/plans/2026-08-29-1987-ask-reader.md and #1509's E2E-8 (both
    carry a SUPERSEDED note), and #16050 is where it was reopened and reversed
    in front of the owner.
    With no fallback configured it still raises (fail loud, mirrors the
    rotation pool's n==1 guard); TRANSIENT/UNKNOWN fails over to the fallback
    when configured. Stickiness (D5): once an in-complete call
    fails over, ``last_route``/``route`` flip to the fallback and STAY there
    for the rest of this extraction (forward-only, never back
    mid-extraction). The DEADLINE-abort path (``note_stall``) is separate:
    circuit-breaker semantics (#2384 option A) — a first deadline abort only
    cools the provider, a SECOND consecutive stall trips the sticky
    ``_failed_over``, and a half-open probe (fallback itself cooled + the
    primary's cooldown lapsed) may return the session to the primary
    (clearing the sticky on success). A primary in the process-local
    cooldown window is skipped outright (fallback used directly) — the
    #1350 flap protection — UNLESS the fallback is in billing cooldown while
    the primary is not (#16568), so a transient primary glitch cannot trap
    subsequent calls on a 402-exhausted fallback.

    Exposes the capture meta contract (D8): ``provider`` (the configured
    primary), ``route``/``last_route`` (the active / most-recent route),
    ``failover_used``, ``errors`` (classified exception traces).

    #16025: a billing exhaustion observed HERE (402 / key-limit 403) also
    dispatches the ``PROVIDER_BILLING_EXHAUSTED`` operator alert — from
    :meth:`_call`, once, so a failover cannot double-alert. This is the path
    hosted production actually runs (2 configured keys ⇒ ``RoutingModel``, not
    ``RotatingModel``), and it made the #3873 record unreachable in production.
    The alert is advisory only: it never changes a request's outcome, and it
    reports truthfully whether a lane remained (``has_alternative``). #16050
    kept the alert and changed the ROUTING: a 402 now fails over, so the
    operator is told the primary is out of credits while the call continues on
    the backup lane."""
    def __init__(self, primary, fallback=None, tertiary=None, *,
                 cooldown_s: float = 300.0):
        self.primary = primary
        self.fallback = fallback
        self.tertiary = tertiary
        self.cooldown_s = cooldown_s
        self.provider = primary.provider
        self.route = primary.provider     # active route (flips on failover, forward-only)
        self.last_route: str | None = None  # route of the most recent call
        self.failover_used = False
        self.errors: list[str] = []
        self._failed_over = False
        # #2384 option A: per-provider CONSECUTIVE deadline-abort strikes.
        # Only the PRIMARY's count is consumed (the trip below) — a
        # fallback-served stall must never flip (that would lock the session
        # onto the wedged fallback forward-only). A primary success between
        # stalls resets its count in ``_call``, so two stalls only trip when
        # no primary success intervened (circuit breaker: never trip on one).
        self._stall_strikes: dict[str, int] = {}
        # Ordered 3-tier chain (#16265): a lane that stalled twice consecutively
        # is skipped for the session while another lane is available (half-open
        # probing is left to the cooldown window).
        self._downed: set[str] = set()
        # M3 (#1524, GATE-2): surfaced from the inner adapter after each call.
        self.last_finish_reason: str | None = None
        # #1987 Task 3: the RESOLVED SPEC (the wire id the serving adapter
        # carries — ``_direct_wire_id`` strips the family prefix on the direct
        # lane; the full spec on the OpenRouter lane) + per-call usage
        # forwards, mirrored from the serving adapter after each call (same
        # pattern as ``last_finish_reason``). The ask response's ``model``
        # field and per-call token capture read these.
        self.model: str = getattr(primary, "id", "")
        self.last_prompt_tokens: int = 0
        self.last_completion_tokens: int = 0
        # #14277: the cached portion of ``last_prompt_tokens`` (0 when the
        # serving route reports no cache dimension). Forwarded like the two
        # counts above — a wrapper that drops it hides the cache lever from
        # every cost row that reads through the wrapper.
        self.last_cache_hit_tokens: int = 0
        # #2906: provider-reported charge for the last call — forwarded from
        # the serving adapter (None when it did not report one).
        self.last_cost_usd: float | None = None
        # #2339: the adapter CURRENTLY being called (set in _call before
        # adapter.complete, cleared on success). An external deadline abort
        # kills the worker thread while this is set — note_stall() reads it
        # to attribute the stall to the WEDGED adapter, never to the last
        # successful one (stale ``route``).
        self._in_flight = None
        # #16050: the provider of the adapter whose call RAISED most recently
        # (None after a success). ``route`` only flips on a SUCCESSFUL call, so
        # without this a refusal from the fallback is invisible: every identity
        # field still names the configured primary, and an operator reading the
        # failure would re-key the wrong lane. Consumed by the eval pre-flight
        # probe (`tools/longmem_eval/preflight.py`); nothing else reads it.
        self.last_error_provider: str | None = None

    def _call_fallback(self, *, system: str, user: str,
                       max_tokens: int | None = None) -> str:
        """Invoke the fallback lane and record its billing/transient cooldown on failure."""
        try:
            return self._call(self.fallback, system, user, failover=True,
                              max_tokens=max_tokens)
        except Exception as fb_exc:  # noqa: BLE001, RUF100 — record fallback failure
            self.errors.append(f"{type(fb_exc).__name__}: {fb_exc}")
            fb_billing = is_billing_exhausted(fb_exc)
            if fb_billing:
                _note_billing_exhausted(self.fallback.provider, self.cooldown_s)
                _note_failure(self.fallback.provider, self.cooldown_s)
            elif not is_fatal(fb_exc):
                _note_failure(self.fallback.provider, self.cooldown_s)
            raise

    def _lanes(self) -> tuple:
        return tuple(a for a in (self.primary, self.fallback, self.tertiary)
                     if a is not None)

    def _complete_ordered(self, *, system: str, user: str,
                          max_tokens: int | None = None) -> str:
        """Strict ordered failover for a 3-tier chain (#16265).

        Always prefers the primary while healthy (prompt-cache hits), falls to
        the secondary on a transient/429/402/stall cooldown, and reaches the
        tertiary only when both earlier lanes failed or are in cooldown."""
        lanes = list(self._lanes())

        def usable(adapter) -> bool:
            return not (
                _primary_in_cooldown(adapter.provider, self.cooldown_s)
                or _is_in_billing_cooldown(adapter.provider, self.cooldown_s)
            )

        candidates = [a for a in lanes
                      if usable(a) and a.provider not in self._downed]
        if not candidates:
            candidates = [a for a in lanes if a.provider not in self._downed]
        if not candidates:
            candidates = lanes

        last_exc: BaseException | None = None
        for idx, adapter in enumerate(candidates):
            has_later = idx < len(candidates) - 1
            try:
                out = self._call(adapter, system, user,
                                 failover=(adapter is not self.primary),
                                 max_tokens=max_tokens,
                                 can_failover=has_later)
            except Exception as e:  # noqa: BLE001, RUF100 — classify first
                self.errors.append(f"{type(e).__name__}: {e}")
                billing = is_billing_exhausted(e)
                if is_fatal(e) and not billing:
                    raise
                if billing:
                    _note_billing_exhausted(adapter.provider, self.cooldown_s)
                _note_failure(adapter.provider, self.cooldown_s)
                last_exc = e
                continue
            self._stall_strikes[adapter.provider] = 0
            self._downed.discard(adapter.provider)
            self.route = adapter.provider
            if adapter is not self.primary:
                self.failover_used = True
            return out
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("no eligible provider to serve this call")

    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        if self.tertiary is not None:
            return self._complete_ordered(system=system, user=user,
                                          max_tokens=max_tokens)
        # #16568: never strand calls on a billing-exhausted fallback while the
        # primary is not itself billing-exhausted (e.g. a transient primary
        # timeout/stall followed by HTTP 402 on an un-funded fallback key).
        fallback_in_billing = (
            self.fallback is not None
            and _is_in_billing_cooldown(self.fallback.provider, self.cooldown_s)
        )
        fallback_billing_dead = (
            fallback_in_billing
            and not _is_in_billing_cooldown(self.primary.provider, self.cooldown_s)
        )
        if self.fallback is not None and not fallback_billing_dead and (
                self._failed_over
                or _primary_in_cooldown(self.primary.provider, self.cooldown_s)):
            # R2 + half-open (#2384): a sticky _failed_over must not strand
            # the session on a FALLBACK that note_stall itself cooled (its
            # own deadline abort) — with the primary healthy again, a single
            # probe may return the session to it (option A: ``_call`` clears
            # the sticky on a probe success). Both-cooled stays on the
            # fallback (no healthy option exists).
            if (self._failed_over
                    and not _primary_in_cooldown(self.primary.provider,
                                                 self.cooldown_s)
                    and _primary_in_cooldown(self.fallback.provider,
                                             self.cooldown_s)):
                # #16050 SITE 1 — the half-open probe. This branch reaches a
                # primary that was ALSO refused (billing) or stalled before, so
                # its failure must be CLASSIFIED here instead of escaping raw:
                # a billing exhaustion re-cools the primary and falls through to
                # Site 2, while a non-billing fatal (401, signature-less 403,
                # config 4xx) re-raises untouched. Do NOT narrow this gate to
                # billing-only: every NON-fatal error (TRANSIENT/UNKNOWN) also
                # FALLS THROUGH to Site 2, exactly as at Site 3 — suppressing it
                # would strand the session on a refused primary over a transient
                # blip (`test_half_open_probe_transient_also_falls_through`). The
                # fallback is NOT "healthy"
                # here — it is cooling from its own abort, which is why the
                # probe was attempted — it is simply the ONLY lane left.
                #
                # `except Exception`, never `BaseException`: a
                # KeyboardInterrupt/SystemExit/CancelledError must propagate, not
                # be classified as a provider fault and swallowed into a fallback
                # call. The enclosing branch guarantees `self.fallback is not
                # None`, so a lane to continue on always exists here.
                try:
                    return self._call(self.primary, system, user,
                                      failover=False, max_tokens=max_tokens,
                                      can_failover=True)
                except Exception as e:  # noqa: BLE001, RUF100 — classify first
                    self.errors.append(f"{type(e).__name__}: {e}")
                    probe_billing = is_billing_exhausted(e)
                    if is_fatal(e) and not probe_billing:
                        raise
                    if probe_billing:
                        _note_billing_exhausted(self.primary.provider,
                                                self.cooldown_s)
                    _note_failure(self.primary.provider, self.cooldown_s)
                    # Fall THROUGH to Site 2 — same shape as Site 3's failover,
                    # so a probe that fails on billing ends on the fallback
                    # rather than stranding the call on the refused primary.
            return self._call_fallback(system=system, user=user,
                                       max_tokens=max_tokens)
        fallback_billing_ready = (
            self.fallback is not None and not fallback_in_billing
        )
        try:
            return self._call(self.primary, system, user, failover=False,
                              max_tokens=max_tokens,
                              # #16025/#16050/#16568: THIS site decides whether
                              # a usable alternative lane exists for the call
                              # (a billing-exhausted fallback is not usable).
                              can_failover=fallback_billing_ready)
        except Exception as e:  # noqa: BLE001, RUF100 — classify first
            self.errors.append(f"{type(e).__name__}: {e}")
            # #16050, SITE 3 — the normal primary call. The gate is the FULL
            # `is_billing_exhausted` (402 + key-limit 403), which is
            # ⛔ **OVERRIDES #1987/#1509/#4960**: per the owner ruling of
            # 2026-12-12 (@daniel-ospina, #16050) OpenRouter is the automatic
            # backup when DeepSeek answers HTTP 402, because raising a dead
            # primary is an outage while a configured backup is right there.
            # The older reader-lane decision (docs/plans/2026-08-29-1987-ask-
            # reader.md; E2E-8 in #1509) said "402 → no failover"; that
            # decision was REOPENED and reversed in its own home, on the issue
            # — do not re-read the retirement as an accident of history.
            #
            # What did NOT move: `FATAL_STATUS_CODES`/`is_fatal` are untouched,
            # so 402 still CLASSIFIES fatal for M2/M3 — and a single-lane
            # preflight probe still aborts on it. What that does not keep: a
            # consumer probing THROUGH this wrapper never OBSERVES the 402 once a
            # backup is configured (`tools/longmem_eval/preflight.py` now reports
            # ok + the serving `route`). And a 401, a 403 with
            # no key-limit body, and the config 4xx set still re-raise with no
            # failover — the bug there is the same on every leg.
            #
            # `except Exception`, never `BaseException` (same reason as Site 1):
            # a KeyboardInterrupt/SystemExit/CancelledError must PROPAGATE rather
            # than be classified as a provider fault and turned into a backup
            # call.
            primary_billing = is_billing_exhausted(e)
            if (is_fatal(e) and not primary_billing) or self.fallback is None:
                # Auth (401, signature-less 403), config 4xx, or no fallback —
                # raise untouched without side effects on process-local state.
                raise
            if primary_billing:
                _note_billing_exhausted(self.primary.provider, self.cooldown_s)
                _note_failure(self.primary.provider, self.cooldown_s)
            if not fallback_billing_ready:
                # Fallback already known billing-exhausted (#16568): re-raise
                # without turning a retryable primary transient error into 402.
                raise
            out = self._call_fallback(system=system, user=user,
                                      max_tokens=max_tokens)
            if not primary_billing:
                _note_failure(self.primary.provider, self.cooldown_s)
            self._failed_over = True
            return out

    def _call(self, adapter, system: str, user: str, *, failover: bool,
              max_tokens: int | None = None,
              can_failover: bool = False) -> str:
        self._in_flight = adapter  # #2339: who is serving right now
        self.last_error_provider = None   # #16050: cleared per call, set on raise
        try:
            out = adapter.complete(system=system, user=user,
                                   max_tokens=max_tokens)
        except BaseException as e:  # noqa: BLE001, RUF100 — classify, then re-raise
            # #16050: WHO refused. `route` cannot answer this — it only flips on
            # a successful failover — so a refusal from the fallback would
            # otherwise be attributed to the configured primary.
            self.last_error_provider = getattr(adapter, "provider", None)
            # #16025: the ONE alert site for this wrapper. Before it, the #3873
            # record was reachable only from ``RotatingModel`` — which needs >= 3
            # providers, while the Fly deployment configures 2 and therefore runs
            # RoutingModel. So production's actual path filed ZERO incidents on the
            # cliff it was built to report. One site (here) rather than four (one
            # per caller) is what keeps a failover from double-alerting.
            #
            # The alert is ADVISORY and changes nothing: the exception is re-raised
            # untouched, so the ROUTING decisions stay in ``complete()``.
            #
            # #16050: `has_alternative` is now exactly "was a lane available to
            # continue on" — the whole block already sits inside
            # ``is_billing_exhausted``, and the FULL billing class (402 + key-limit
            # 403) fails over, so no second predicate is needed here. (Before
            # #16050 this read ``can_failover and is_key_limit_403(e)``, which
            # reported ``False`` on a bare 402 the older gate refused to fail
            # over.) ⛔ **OVERRIDES #1987/#1509/#4960.**
            if is_billing_exhausted(e):
                _alert_provider_billing_exhausted(
                    adapter, e, has_alternative=bool(can_failover))
            raise
        finally:
            self._in_flight = None
        with _FAILOVER_LOCK:
            _FAILOVER_COOLDOWN.pop(adapter.provider, None)
            _BILLING_COOLDOWN.pop(adapter.provider, None)
        if adapter is self.primary:
            # #2384 option A: a successful primary call proves the lane
            # healthy — reset its consecutive-stall count (a success between
            # stalls is never a trip) and, on a half-open probe success,
            # clear the sticky _failed_over so the session stays on the
            # recovered primary (#16568).
            self._stall_strikes[self.primary.provider] = 0
            self._failed_over = False
        self.last_route = adapter.provider
        self.last_finish_reason = getattr(adapter, "last_finish_reason", None)
        # #1987 Task 3: per-call usage + resolved-spec forwards.
        self.last_prompt_tokens = getattr(adapter, "last_prompt_tokens", 0)
        self.last_completion_tokens = getattr(adapter, "last_completion_tokens", 0)
        self.last_cache_hit_tokens = getattr(adapter, "last_cache_hit_tokens", 0)
        self.last_cost_usd = getattr(adapter, "last_cost_usd", None)
        self.model = getattr(adapter, "id", self.model)
        if failover:
            self.route = adapter.provider
            self.failover_used = True
        return out

    def close(self) -> None:
        """Close the inner adapters (deadline interrupt — mirrors
        RotatingModel.close; RoutingModel was missed by the #1655 fix)."""
        for adapter in self._lanes():
            if adapter is None:
                continue
            close = getattr(adapter, "close", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    close()

    def note_stall(self, provider: str | None = None) -> None:
        """Provider-level stall signal from an EXTERNAL deadline abort.

        The extractor's per-call deadline kills a hung read in a worker
        thread and raises TimeoutError OUTSIDE ``complete()`` — so the
        normal in-complete failover path (and its cooldown) never fires and
        every retry would re-hit the stalled provider. ``note_stall``
        records the failure for the WEDGED adapter (the one ``_in_flight``
        when the worker was killed — never the stale ``route`` from the
        last success) and interrupts only that adapter's session. The next
        ``complete()`` then routes to the healthy alternative. Two-strike
        trip (#2384 option A): the FIRST stall only cools the provider (a
        scaled-deadline straggler is NOT evidence of provider distress) —
        only a SECOND consecutive stall of the primary flips the sticky
        ``_failed_over``; a primary success in between resets the count.
        Best-effort: never raises (the deadline path calls it
        fire-and-forget).
        """
        target = None
        if provider is not None:
            for adapter in self._lanes():
                if adapter is not None and adapter.provider == provider:
                    target = adapter
                    break
        else:
            target = self._in_flight or self.primary
        if target is None:
            return
        _note_failure(target.provider, self.cooldown_s)
        self.errors.append(f"{target.provider}: stalled (deadline abort)")
        # Two-strike trip (#2384 option A): count the stall per provider; the
        # SECOND consecutive stall of the PRIMARY trips the sticky
        # _failed_over. A fallback-served stall still must NOT flip (that
        # would lock the session onto the wedged fallback forward-only).
        self._stall_strikes[target.provider] = (
            self._stall_strikes.get(target.provider, 0) + 1)
        if self.tertiary is not None:
            if self._stall_strikes[target.provider] >= 2:
                self._downed.add(target.provider)
        elif (self.fallback is not None and target is self.primary
                and self._stall_strikes[target.provider] >= 2):
            self._failed_over = True
        close = getattr(target, "close", None)
        if close is not None:
            with contextlib.suppress(Exception):
                close()


def _prompt_requests_json(system: str | None, user: str | None) -> bool:
    """True when a prompt asks for JSON output (the S2/S4 extractor prompts
    say "JSON object" + the OUTPUT_CONTRACT example).

    A bare substring match — "json" appearing anywhere in the combined
    system+user text, case-insensitive (matches "JSON", "non-json",
    "JSONL", "jsonify", ...). #1782: DeepSeek returns HTTP 400 when
    "response_format": {"type": "json_object"} is sent but the prompt
    lacks the text "json". Non-JSON calls — the preflight billing probe,
    ping, reader/judge prompts — must NOT carry the mode. This is the
    documented DeepSeek contract, not a heuristic: json_object mode requires
    the model to see "json" in the prompt to know the expected output
    shape.
    """
    hay = f"{system or ''} {user or ''}".lower()
    return "json" in hay


_plain_text_response: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "tortoise_plain_text_response", default=False)


@contextlib.contextmanager
def plain_text_response():
    """Suppress ``response_format: json_object`` for the enclosed call scope.

    Used by grounded closed-choice calls whose quoted source passage may contain
    the substring ``"json"`` while the prompt demands a bare label or name.
    Restores the prior ContextVar value on exit or exception.
    """
    token = _plain_text_response.set(True)
    try:
        yield
    finally:
        _plain_text_response.reset(token)


def _should_send_json_mode(system: str | None, user: str | None) -> bool:
    """Single-source gate for ``response_format: {"type": "json_object"}``
    (#1782) — shared by OpenRouterModel.complete and
    DeepSeekDirectModel.complete so the two bodies can never drift.

    True only when ``plain_text_response()`` is inactive, TORTOISE_JSON_MODE is
    enabled (default "1", read per call — the toggle can flip mid-run) AND the
    prompt requests JSON (delegated to ``_prompt_requests_json``).

    #4097: the env read goes through the declared truthy contract, so
    ``TORTOISE_JSON_MODE=true``/``yes``/``on`` now enables it — previously the
    exact ``== "1"`` match made those spellings silently DISABLE a default-ON
    mode."""
    return (not _plain_text_response.get()
            and is_truthy(os.environ.get("TORTOISE_JSON_MODE", "1"))
            and _prompt_requests_json(system, user))


def _strip_family_prefix(model_id: str) -> str:
    """Direct-route wire normalization (D6): ``deepseek/deepseek-v4-flash`` →
    ``deepseek-v4-flash``. Intermediate step feeding ``_direct_wire_id`` (the
    direct lane's bare-id normalization)."""
    return model_id.rsplit("/", 1)[-1] if "/" in model_id else model_id


def _direct_wire_id(model_id: str) -> str:
    """Direct-API wire id (D6 + #1790): the direct lane sends BARE ids —
    ``deepseek/deepseek-v4-flash`` → ``deepseek-v4-flash`` (the OpenRouter
    lane keeps the family prefix). The flash family keeps its current
    documented id ``deepseek-v4-flash``; non-reasoning behavior is achieved
    by explicitly disabling thinking in ``DeepSeekDirectModel.complete``
    (the legacy alias — routing to v4-flash non-thinking — was
    retired upstream 2026-07-24 (still served during transition),
    #1790). ``deepseek-v4-pro`` is
    unchanged (no collapse evidence — out of scope pending verification)."""
    return _strip_family_prefix(model_id)


def _build_single(provider: str, model_id: str, *, max_tokens, temperature,
                  json_mode: bool | None = None,
                  suppress_reasoning: bool):
    """One pool member. ``suppress_reasoning`` is REQUIRED and keyword-only on
    purpose: it is the calling lane's decision, and a default would let the
    next caller silently land back on the thinking-on body #14357 fixed."""
    if provider == "deepseek-direct":
        return DeepSeekDirectModel(
            _direct_wire_id(model_id),
            max_tokens=max_tokens, temperature=temperature,
            json_mode=json_mode)
    # #14357: on the EXTRACTION lane, EVERY non-deepseek-direct pool member gets
    # the SAME suppression the direct member hardcodes. Two gates, one place:
    #
    #   * ``suppress_reasoning`` — the LANE's decision. ``build_extractor_model``
    #     passes True; ``build_reader_model`` passes False, so the ask lane's two
    #     HOP members keep the wire body they had before this change (its scope
    #     was never #14357's, and a 500-token reader with thinking on is a
    #     separate, unmeasured product question — not a side effect of this fix).
    #     ⛔ That sentence is about the hop members only: the ``deepseek-direct``
    #     member returns above this point and is NOT governed by this flag, and
    #     its own gate was widened by this same change (it now suppresses for the
    #     whole flash FAMILY — intended, #4129). ⛔ The ids that NEWLY match are
    #     the family-prefixed and tailed spellings: ``deepseek/deepseek-flash``, a
    #     dated build (``deepseek-v4-flash-0731``), an OpenRouter ``:free`` tail.
    #     ⛔ NOT the bare registry key ``deepseek-flash``: BOTH lanes remap it
    #     through ``_REGISTRY_KEY_TO_ID`` to ``deepseek/deepseek-v4-flash`` BEFORE
    #     this member is built, so the pre-#14357 literal gate already suppressed
    #     it and that spec gains nothing here. Measured on this head — an ask spec
    #     ``deepseek-flash`` normalizes to ``deepseek/deepseek-v4-flash``, its
    #     direct wire id is ``deepseek-v4-flash``, and the OLD literal gate matches
    #     it. Saying it "newly gains the field" was a false claim, caught by
    #     review in this very block.
    #   * ``_runs_non_thinking(model_id)`` — the FAMILY gate, so a v4-pro
    #     extraction still keeps its default on all three (#1790).
    #
    # The class default is ``disable_reasoning=False`` — which is exactly where
    # this rotted: a bare ``OpenRouterModel(...)`` in this branch sent NO
    # reasoning field, so a failed-over extraction ran thinking-on and collapsed
    # to ``finish_reason=length`` with zero content (the failure mode this module
    # records at ``MODELS`` below).
    suppress = suppress_reasoning and _runs_non_thinking(model_id)
    if provider == "venice":
        # Venice's catalog serves the documented flash id: ``GET /models``
        # lists ``deepseek-v4-flash`` (DeepSeek V4 Flash 0423) with
        # ``supportsReasoning: true`` — verified live 2026-11-21 (#4129: the
        # id is confirmed SERVED before its wire shape is asserted). A wrong
        # id fails LOUD via preflight (config-4xx → fatal gate), never
        # silently (#1549).
        return VeniceModel(
            _strip_family_prefix(model_id),
            max_tokens=max_tokens, temperature=temperature,
            disable_reasoning=suppress, json_mode=json_mode)
    if provider == "fireworks":
        return FireworksModel(
            model_id, max_tokens=max_tokens, temperature=temperature,
            disable_reasoning=suppress, json_mode=json_mode)
    if provider == "together":
        return TogetherModel(
            model_id, max_tokens=max_tokens, temperature=temperature,
            disable_reasoning=suppress, json_mode=json_mode)
    return OpenRouterModel(model_id, max_tokens=max_tokens,
                           temperature=temperature,
                           disable_reasoning=suppress, json_mode=json_mode)


# #4992: eligibility reason kinds returned by
# ``RotatingModel._lane_ineligible_reason``. Named constants so the
# exhaustion-message branch cannot drift from the reason text it classifies on.
_COOLDOWN_REASON = "in cooldown"
_DOWNED_SKIP_REASON = "session-downed (a healthy lane is preferred)"


class RotatingModel:
    """3-provider pool with round-robin rotation + per-provider cooldown
    (pilot #1549 — the DeepSeek direct API degrades to 15-90s/call under
    sustained load; three independent GPU farms with uncorrelated
    reliability spread the load AND give redundancy).

    ``complete()`` routes each call to the next healthy provider in the
    rotation; a transient failure puts that provider in cooldown (skipped
    for ``cooldown_s``) and the next provider is tried. Auth (401/403) and
    config 4xx (P2 taxonomy) re-raise immediately — no rotation on
    credential/request-shape bugs. HTTP 402 (billing exhausted) is
    rotation-eligible (#1951): cooldown THAT provider and continue on an
    alternative — the run proceeds slower, not dead — raising only when
    there is no alternative provider (fail loud, no infinite loop). Exposes
    the capture-meta contract:
    ``provider``/``route`` (active provider), ``errors``, ``last_finish_reason``
    (the truncation signal — read from the serving adapter), ``close()``
    (interrupt a hung read — the #1655 fix, applied to the active adapter).

    Deadline-abort stalls (#2384 option A): ``note_stall`` cools the wedged
    lane on the FIRST abort (a straggler is not distress evidence); a SECOND
    CONSECUTIVE stall of the SAME lane (per-provider count, reset by a
    success on that lane) takes the lane out of rotation for the session
    (``_downed``) — the pool stops burning deadline probes against a
    twice-stalled lane. A downed lane returns only via the half-open probe
    in ``complete`` (when no healthy lane remains and its cooldown lapsed)
    — a probe success restores it. Different lanes never compound: each
    lane's count is its own."""
    def __init__(self, providers: list, *, cooldown_s: float = 300.0,
                 weights: list[float] | None = None, model: str | None = None):
        self.providers = providers
        self.cooldown_s = cooldown_s
        # Pilot #1549 (scale research): weighted rotation — each provider's
        # share of traffic ∝ its weight. Venice 1000 RPM = throughput
        # backbone; OpenRouter = cheapest lane ($0.056/$0.112 vs $0.14+);
        # DeepSeek direct = expensive ($0.22/$0.66) + starves under load →
        # keep it a small spare. Weights default to equal round-robin.
        self.weights = weights or [1.0 / len(providers)] * len(providers)
        self._rr = 0
        self._cooldowns: dict[str, float] = {}
        self.errors: list[str] = []
        self.last_finish_reason: str | None = None
        self.route = providers[0].provider if providers else None
        # #1987 Task 3: the resolved-spec + per-call usage forwards (mirrored
        # from the serving adapter; ``model`` is the serving lane's wire id —
        # NOT the raw model_id spec, so RoutingModel and RotatingModel report
        # the SAME format).
        self.model: str = (getattr(providers[0], "id", "")
                           if providers else (model or ""))
        self.last_prompt_tokens: int = 0
        self.last_completion_tokens: int = 0
        # #14277: the cached portion of ``last_prompt_tokens`` — forwarded like
        # the two counts above (see RoutingModel's note).
        self.last_cache_hit_tokens: int = 0
        # #2906: provider-reported charge for the last call — forwarded from
        # the serving adapter (None when it did not report one).
        self.last_cost_usd: float | None = None
        # #2339: the adapter currently being called (set before p.complete in
        # the rotation loop, cleared on success). A deadline abort kills the
        # worker mid-call with this set — note_stall() cools THIS adapter,
        # never the stale ``route`` (last success).
        self._in_flight = None
        # #2384 option A: per-provider CONSECUTIVE deadline-abort strikes +
        # the session-downed set they trip (the rotation analog of
        # RoutingModel's two-strike _failed_over). One stall only cools;
        # strikes[provider] >= 2 downs the lane for the session; a success on
        # the lane (in complete) resets its count and restores it. _cooldowns
        # stays per-wrapper (pre-existing); _downed lanes are excluded even
        # after their cooldown lapses unless the half-open probe fires.
        self._stall_strikes: dict[str, int] = {}
        self._downed: set[str] = set()

    @property
    def provider(self) -> str:
        return self.route or (self.providers[0].provider if self.providers else "none")

    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str | None:
        import time
        now = time.time()
        n = len(self.providers)
        if n == 0:
            raise RuntimeError("RotatingModel with no providers")
        last_err: Exception | None = None

        def _attempt(p) -> tuple[bool, str | None]:
            """Call one admitted lane. Returns ``(True, output)`` when the lane
            answered — ``output`` may legitimately be None (a provider can
            return a null/empty completion) — or ``(False, None)`` after a
            rotation-eligible failure, having recorded the lane's cooldown and
            ``last_err``. Auth/config-4xx faults re-raise here, before any
            cooldown write (#1951)."""
            nonlocal last_err
            try:
                self._in_flight = p
                out = p.complete(system=system, user=user, max_tokens=max_tokens)
                self._in_flight = None
                self.route = p.provider
                # #2384 option A: a success on the lane resets its
                # consecutive-stall count and (if it was a half-open probe)
                # restores it to the pool.
                self._stall_strikes[p.provider] = 0
                self._downed.discard(p.provider)
                self.last_finish_reason = getattr(p, "last_finish_reason", None)
                # #1987 Task 3: per-call usage + resolved-spec forwards.
                self.last_prompt_tokens = getattr(p, "last_prompt_tokens", 0)
                self.last_completion_tokens = getattr(p, "last_completion_tokens", 0)
                self.last_cache_hit_tokens = getattr(p, "last_cache_hit_tokens", 0)
                self.last_cost_usd = getattr(p, "last_cost_usd", None)
                self.model = getattr(p, "id", self.model)
                return True, out
            except Exception as e:
                last_err = e
                self._in_flight = None  # no longer mid-call on this adapter
                billing = is_billing_exhausted(e)
                if billing:
                    # #3873: the refusal that makes us rotate is ALSO the
                    # operator's only signal that the provider budget is
                    # spent — record it before the raise paths below, so the
                    # no-alternative case (n == 1) alerts too. Best-effort:
                    # this can never affect the outcome.
                    _alert_provider_billing_exhausted(p, e, n)
                if is_fatal(e) and not billing:
                    raise  # auth (401/403) + config 4xx — never rotate (#1951)
                if billing and n == 1:
                    raise  # no alternative provider — fail loud, no infinite loop
                self._cooldowns[p.provider] = now + self.cooldown_s
                self.errors.append(f"{p.provider}: {type(e).__name__}: {e}")
                return False, None

        # Phase 1 — weighted rotation within the bounded budget. The bound is a
        # BUDGET, not a coverage guarantee: a draw that lands on a skipped lane
        # spends an attempt without advancing the rotation to another lane.
        for _ in range(n * 3):  # bounded draws: each provider ~3x per call
            p = self.providers[self._pick()]
            if not self._admit(p, now):
                continue
            ok, out = _attempt(p)
            if ok:
                return out

        # Phase 2 — deterministic reachability pass (#4992). The random budget
        # above has NO progress property, so it can spend every draw on a
        # skipped lane and never reach one the eligibility test admits; the
        # half-open-probe lane was exactly that case (measured: 6/500 seeds
        # raised "all 2 providers in cooldown" about a lane that was NOT
        # cooled). Walk the pool in declaration order AND re-scan after every
        # failed attempt: eligibility is state-dependent — a lane skipped as
        # "downed while a healthy lane exists" becomes admissible the moment
        # that healthy lane is cooldowned — so a single forward pass can still
        # miss it (measured 1.5% on the issue's 2-lane shape before the
        # re-scan). ``attempted`` bounds the pass: it grows by >=1 lane per
        # round and is capped by the pool size, so Phase 2 makes at most n real
        # calls (Phase 1 + Phase 2 <= 4n) and never re-tries a lane WITHIN the
        # pass. (With cooldown_s <= 0 a lane Phase 1 failed is never actually
        # cooled, so the pass may try it once more — the 4n ceiling still holds.)
        attempted: set[str] = set()
        while True:
            progressed = False
            for p in self.providers:
                if p.provider in attempted:
                    continue
                if not self._admit(p, now):
                    continue
                attempted.add(p.provider)
                progressed = True
                ok, out = _attempt(p)
                if ok:
                    return out
            if not progressed:
                break

        # Nothing was served. last_err set => every eligible lane was tried and
        # failed (re-raise that lane-specific error). last_err is None => no
        # lane was eligible at all; the message is DERIVED from the eligibility
        # evaluation, never asserted (#4992).
        raise last_err if last_err is not None else RuntimeError(
            self._no_eligible_message(now))

    def _lane_ineligible_reason(self, p, now: float) -> str | None:
        """Why ``p`` cannot serve this call, or None when it can (#4992).

        The single source of truth for eligibility — shared by the weighted
        rotation loop, the deterministic reachability pass, and the exhaustion
        message — so the message can only state a reason this test actually
        established. It mirrors the two skip branches: a cooled lane, and a
        session-downed lane while a healthy alternative exists. A downed lane
        with NO healthy alternative is eligible (the #2384 half-open probe)."""
        if self._cooldowns.get(p.provider, 0.0) > now:
            return _COOLDOWN_REASON
        if p.provider in self._downed and any(
                q.provider not in self._downed
                and self._cooldowns.get(q.provider, 0.0) <= now
                for q in self.providers):
            return _DOWNED_SKIP_REASON
        return None

    def _admit(self, p, now: float) -> bool:
        """Eligibility gate for ``complete``: False for a lane that must be
        skipped; True for a lane to attempt — re-admitting a probe-eligible
        downed lane (the #2384 half-open probe) as a side effect."""
        if self._lane_ineligible_reason(p, now) is not None:
            return False
        if p.provider in self._downed:
            self._downed.discard(p.provider)
        return True

    def _no_eligible_message(self, now: float) -> str:
        """The exhaustion message (#4992), derived from the eligibility test.

        "all N providers in cooldown" is claimed ONLY when every lane is
        genuinely cooled; any lane excluded for a different reason is named as
        such, because "wait out the cooldown" and "restore/probe the downed
        lane" are different remedies. The pre-fix code ASSERTED cooldown in the
        half-open-probe case, where the uncooled lane was merely one the random
        budget never drew.

        Reached from ``complete`` only when ``last_err is None`` — and the
        reachability pass makes that exactly "every lane cooled", since any
        uncooled lane is admissible (directly, or as the #2384 half-open probe).
        The per-lane form below is therefore a direct-call defense: the message
        must be able to name a non-cooldown exclusion without inventing one, and
        it must never label a lane with a reason the eligibility test did not
        return."""
        reasons = [(p.provider, self._lane_ineligible_reason(p, now))
                   for p in self.providers]
        if all(reason == _COOLDOWN_REASON for _name, reason in reasons):
            return f"all {len(self.providers)} providers {_COOLDOWN_REASON}"
        detail = "; ".join(f"{name}: {reason}"
                           for name, reason in reasons if reason is not None)
        return f"no eligible provider to serve this call: {detail}"

    def _pick(self) -> int:
        """Weighted round-robin: pick the next provider by cumulative weight
        from the advancing cursor (deterministic, proportional to weights)."""
        import random
        total = sum(self.weights)
        r = (self._rr + random.random()) % total  # advance by a random offset
        self._rr = (self._rr + 1) % total
        acc = 0.0
        for i, w in enumerate(self.weights):
            acc += w
            if r < acc:
                return i
        return 0

    def close(self) -> None:
        for p in self.providers:
            close = getattr(p, "close", None)
            if close is not None:
                try:  # noqa: SIM105
                    close()
                except Exception:
                    pass

    def note_stall(self, provider: str | None = None) -> None:
        """Cooldown the WEDGED provider after an external deadline abort
        (mirrors RoutingModel.note_stall) + interrupt only its session.
        Attribution uses the caller's snapshot when given (the extractor
        samples the in-flight adapter BEFORE close() unblocks the worker —
        #2384), else the in-flight adapter, else the stale ``route`` — so a
        persistent wedge cools the right farm and the next ``complete()``
        rotates onto the healthy ones. A single stalled GPU farm no longer
        sinks a whole session. Two-strike trip (#2384 option A): a SECOND
        CONSECUTIVE stall of the SAME lane (counted per provider; a success
        on that lane in between resets its count in ``complete``) takes the
        lane out of rotation for the session (``_downed``) — one stall only
        cools. A downed lane is re-admitted only by the half-open probe
        (``complete`` when no healthy lane remains)."""
        target = None
        if provider is not None:
            for p in self.providers:
                if p.provider == provider:
                    target = p
                    break
        if target is None:
            target = self._in_flight
        if target is None:
            for p in self.providers:
                if p.provider == self.route:
                    target = p
                    break
        if target is None:
            return
        self._cooldowns[target.provider] = time.time() + self.cooldown_s
        # #2384 option A: count the stall per provider; the SECOND consecutive
        # stall of the SAME lane downs it for the session (excluded from
        # rotation until the half-open probe re-admits it). One stall only
        # cools — a scaled-deadline straggler is not distress evidence. A
        # success on the lane (in complete) resets its count.
        self._stall_strikes[target.provider] = (
            self._stall_strikes.get(target.provider, 0) + 1)
        if self._stall_strikes[target.provider] >= 2:
            self._downed.add(target.provider)
            self.errors.append(
                f"{target.provider}: downed (2 consecutive deadline aborts)")
        self.errors.append(f"{target.provider}: stalled (deadline abort)")
        close = getattr(target, "close", None)
        if close is not None:
            try:  # noqa: SIM105
                close()
            except Exception:
                pass


# Eval CLI extractor-registry keys (MODELS) → the real DeepSeek/OpenRouter
# model ids. The eval passes 'deepseek-flash-direct' etc. (the legacy run.py
# MODELS keys); build_extractor_model treats model_id as a raw API spec, so
# extractor registry keys must be normalized here — otherwise the suffix
# reaches the API as the model name (pilot #1549: HTTP 400 'you passed
# deepseek-flash-direct' on every S1 call → zero extraction). Only the
# extractor-relevant DeepSeek keys are mapped; other MODELS keys (qwen3.8-max,
# solar-pro4, claude-opus-5, ...) are judge/reader-only and intentionally
# pass through — they are not valid extractor specs on either provider.
_REGISTRY_KEY_TO_ID = {
    "deepseek-flash": "deepseek/deepseek-v4-flash",
    # Pilot #1549 (2026-08-25) + #1790: the DIRECT-API flash wire id is the
    # current documented id ``deepseek-v4-flash``; non-reasoning behavior is
    # achieved by disabling thinking explicitly in ``DeepSeekDirectModel.complete``
    # (the legacy alias was retired upstream 2026-07-24 (still served
    # during transition), #1790 — v4-flash reasons by default and burns
    # the max_tokens budget on
    # hidden reasoning for non-trivial prompts: 1500/1500 reasoning tokens
    # observed, finish_reason=length, ZERO content — S1 collapses to an empty
    # story and extraction silently produces no points). The key maps to the
    # FAMILY-PREFIXED id so every route gets a valid wire id: the direct lane
    # strips to the bare flash id (``_direct_wire_id``), the OpenRouter lane
    # keeps the valid prefixed id, and the venice lane serves its documented
    # catalog id. ``deepseek-v4-pro-direct`` is unchanged (no collapse
    # evidence for v4-pro — pending verification). The v4-pro keys are ALSO
    # family-prefixed so the OpenRouter pool lane gets a valid id (bare ids
    # 404 there → fatal → pool-kill, #1549 class).
    "deepseek-flash-direct": "deepseek/deepseek-v4-flash",
    "deepseek-v4-pro-direct": "deepseek/deepseek-v4-pro",
    "deepseek-v4-pro": "deepseek/deepseek-v4-pro",
    "deepseek-v4-pro-noreason": "deepseek/deepseek-v4-pro",
    "deepseek-r1-xhigh": "deepseek/deepseek-r1-0528",
    "deepseek-v4-pro-xhigh": "deepseek/deepseek-v4-pro",
}


# Public alias — the eval harness (tools/longmem_eval/run.py) imports the
# registry-key remap as a stable contract; keep this name public.
REGISTRY_KEY_TO_ID = _REGISTRY_KEY_TO_ID


# #2069: ASK-lane MODELS-key normalization — bare non-deepseek MODELS
# registry keys (qwen3.8-max, solar-pro4, claude-opus-5 — passed through
# unmapped by ``_REGISTRY_KEY_TO_ID`` above, which maps deepseek-* keys
# only) are NOT deepseek-family and must never route to deepseek-direct.
# Resolve BEFORE the family parse: the bare key → its family-prefixed
# spec (derived from the MODELS registry's target slugs — verified:
# qwen3.8-max → qwen/qwen3.8-max, solar-pro4 → upstage/solar-pro4,
# claude-opus-5 → anthropic/claude-opus-5). A bare key absent from this
# map with a non-deepseek name fails loud in ``_providers_can_serve``.
_ASK_MODELS_KEY_SPECS = {
    "qwen3.8-max": "qwen/qwen3.8-max",
    "solar-pro4": "upstage/solar-pro4",
    "claude-opus-5": "anthropic/claude-opus-5",
}


def _normalize_ask_model_spec(model_id: str) -> str:
    """Ask-lane spec normalization (#2069) — runs BEFORE the family parse:
    (1) the eval registry-key remap (``_REGISTRY_KEY_TO_ID``, deepseek keys
    only — back-compat); (2) colon-form REJECTION — the eval lane's
    ``provider:model`` format (the documented ``TORTOISE_LME_READER_MODEL``
    value) is NOT the product format, and ``openrouter:qwen/qwen3.8-max``
    must not fall into unknown-prefix handling (it would 400 on
    deepseek-direct → 502); the ask lane accepts ``family/model`` ONLY and
    raises pointing at the family-prefixed form; (3) bare MODELS keys via
    ``_ASK_MODELS_KEY_SPECS`` so a bare non-deepseek registry key never
    routes to deepseek-direct."""
    model_id = _REGISTRY_KEY_TO_ID.get(model_id, model_id)
    if ":" in model_id:
        raise ValueError(
            f"ask-lane model spec {model_id!r} uses the eval's colon-form "
            f"('provider:model') — the ask lane accepts the family-prefixed "
            f"product form only (e.g. 'qwen/qwen3.8-max'); drop the provider "
            f"prefix")
    if "/" not in model_id:
        model_id = _ASK_MODELS_KEY_SPECS.get(model_id, model_id)
    return model_id


def build_extractor_model(model_id: str | None = None, *,
                          max_tokens: int | None = 4000,
                          temperature: float = 0.0,
                          json_mode: bool | None = None) -> RoutingModel:
    """Production entry — build the routing extractor model (D7).

    Resolves (primary, fallback) via ``resolve_extractor_provider()`` and
    wraps them in a ``RoutingModel``. ``model_id`` defaults to
    ``TORTOISE_EXTRACT_MODEL`` (or ``deepseek/deepseek-v4-flash``; the
    default's direct route sends ``deepseek-v4-flash`` with thinking
    disabled on the wire — pilot #1549/#1790). Builds
    leniently — with NO keys at all it degrades to a single OpenRouter
    adapter (back-compat for direct callers / ``TestModelAdapterBounds``);
    fail-closed is enforced at the pipeline gates, not here. An explicit
    ``TORTOISE_EXTRACTOR_PROVIDER`` whose key is absent raises ValueError
    (config error, everywhere).

    ``json_mode`` (#1987 Task 3): threaded to every built adapter — None
    keeps the extraction lane's content-heuristic behavior unchanged;
    False structurally disables ``response_format`` on the ask lane;
    True always sends it when the prompt requests JSON.
    """
    if model_id is None:
        model_id = (os.environ.get("TORTOISE_EXTRACT_MODEL", "").strip()
                    or "deepseek/deepseek-v4-flash")
    # Registry-key normalization (pilot #1549 fix) — unknown strings pass
    # through untouched (raw specs stay valid).
    model_id = _REGISTRY_KEY_TO_ID.get(model_id, model_id)
    primary_name, pool_names = resolve_extractor_provider()  # noqa: RUF059
    if not pool_names:
        pool_names = ["openrouter"]  # lenient no-key default (D3)
    return _build_routing_model(model_id, pool_names, max_tokens=max_tokens,
                                temperature=temperature, json_mode=json_mode,
                                suppress_reasoning=True)


def build_reader_model(model_id: str | None = None, *,
                       max_tokens: int = 500,
                       temperature: float = 0.0) -> RoutingModel:
    """Build the ask-lane reader model (#1987 Task 3, #2069).

    ``model_id=None`` resolves ``TORTOISE_ASK_MODEL`` (mirroring
    ``build_extractor_model``'s ``TORTOISE_EXTRACT_MODEL`` fallback),
    hardcoded ``deepseek/deepseek-v4-flash`` as the final fallback.
    The ask lane pins ``json_mode=False`` structurally — retrieved memory
    can mention "json" and ``_should_send_json_mode`` must never fire
    ``response_format`` on a free-text answer (the eval lane was immune via
    ``response_format=None``).

    #2069 provider-capability routing: the pool is built ONLY from
    providers that can serve the spec's family (``resolve_reader_provider``
    — ``qwen/qwen3.8-max`` → OpenRouter-only; the deepseek-direct primary
    is structurally ABSENT from non-deepseek pools, so a deepseek-direct
    "400 on a foreign spec" is impossible). ``TORTOISE_ASK_PROVIDER``
    (default ``auto``) selects the primary; an empty intersection (e.g. a
    qwen spec with no ``OPENROUTER_API_KEY``) raises a build-time
    ``ValueError`` naming the missing key. Official reader call shape:
    temperature 0, bounded ``max_tokens`` (default 500).
    """
    if model_id is None:
        model_id = (os.environ.get("TORTOISE_ASK_MODEL", "").strip()
                    or "deepseek/deepseek-v4-flash")
    # #2069: registry-key remap + MODELS-key normalization + colon-form
    # rejection BEFORE the family parse (a bare non-deepseek MODELS key or
    # the eval's ``provider:model`` colon-form must never reach
    # ``_providers_can_serve``'s unknown-family branch).
    model_id = _normalize_ask_model_spec(model_id)
    _primary_name, pool_names = resolve_reader_provider(model_id)
    return _build_routing_model(model_id, pool_names, max_tokens=max_tokens,
                                temperature=temperature, json_mode=False,
                                # #14357 is scoped to the EXTRACTOR: the ask
                                # lane's two HOP members keep the wire body they
                                # had before this change, and suppressing them
                                # would be a real product change on a lane the
                                # issue never names — its own measured decision,
                                # not a side effect of the extraction fix.
                                # ⛔ Its ``deepseek-direct`` member is NOT a hop
                                # member and is not governed by this flag: it
                                # hardcodes ``thinking: disabled``, and the gate
                                # that decides WHICH ids get it was widened here
                                # to the whole flash family (#4129), so a spec
                                # naming the family-prefixed form or a dated build
                                # newly gains the field. ⛔ NOT an OpenRouter
                                # ``:free`` tail on THIS lane —
                                # ``_normalize_ask_model_spec`` rejects any
                                # colon-form spec above, so no ask-lane spec can
                                # carry one; that id gains the field on the
                                # EXTRACTOR lane only, which performs no colon
                                # check.
                                # ⛔ NOT the bare registry key ``deepseek-flash``:
                                # both lanes remap it to
                                # ``deepseek/deepseek-v4-flash``
                                # (``_REGISTRY_KEY_TO_ID``) before this member is
                                # built, so the pre-#14357 literal gate already
                                # suppressed it — that spec gains nothing here.
                                suppress_reasoning=False)
