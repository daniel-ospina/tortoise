"""BYO-LLM auto-detection for the self-host daemon (#15905 Slice 1).

At boot, detect which LLM provider this self-hoster can ACTUALLY use, and
report it in ONE structured line — the selected provider, or an actionable
hint when nothing is found. Detection is DERIVED from the product's own
registries, never a second hand-written list:

  1. hosted provider keys — the session-extraction provider registry
     (``tortoise.ingest._PROVIDERS``: OPENROUTER_API_KEY → DEEPSEEK_API_KEY →
     OPENAI_API_KEY → GEMINI_API_KEY → VENICE_API_KEY). This is the same key
     set ``hosted_api._llm_provider_keys`` derives and the session-extraction
     lane routes, so a reported provider is one the daemon can really route.
     (``analyze._LLM_PROVIDERS`` is narrower — DEEPSEEK_API_KEY /
     OPENAI_API_KEY — so not every reported key arms classification.) First
     key present wins.
  2. local Ollama — ``OLLAMA_HOST`` when set, else ``http://localhost:11434``
     (the SAME single base ``OllamaModel`` dials for an ``ollama:<model>`` spec:
     ``tortoise-ingest --point-model ollama:<model>``, session_indexer), verified
     by ``GET /api/tags`` returning a JSON ``models`` list. No silent fallback
     to a different URL when the configured host is unreachable — detection
     reports only the base the consumer will actually dial.

Every network probe is bounded (1.5 s each), catches every transport/parse
error, and never raises: detection DEGRADES to "none" rather than failing
boot. No secret value is ever logged — only the provider name and, where a
local server exposes one, the model id.

⛔ What is deliberately NOT detected, and why:

* ``ANTHROPIC_API_KEY`` — no tortoise provider reads it, and
  ``hosted_api._llm_provider_keys`` records the decision (#722) that its
  presence from unrelated host tooling must not count as an available
  provider (it would fail a required gate open).
* LM Studio — no tortoise code path reads ``LM_STUDIO_URL`` or accepts a
  custom OpenAI-compatible base URL, so naming it as a detected provider
  would advertise something the daemon cannot route.

The ``agent-host`` pattern (a CLI-subscription proxy through the operator's
local Claude Code / Codex login) is deliberately EXCLUDED too: it would route
the daemon's traffic through a subscription whose ToS binds the CLI to ONE
human operator. API keys + local Ollama cover the BYO-LLM surface cleanly.
The decision is recorded in ``docs/quickstart-selfhosted.md``.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.request

_logger = logging.getLogger(__name__)

PROVIDER_OLLAMA = "ollama"

#: Bound on the single local-server probe (one ``OLLAMA_HOST`` / localhost
#: ``GET /api/tags`` call), paid only when no hosted provider key is set. The
#: common cases (a key, or a listening server) resolve in milliseconds.
_DETECT_TIMEOUT_S = 1.5

_OLLAMA_HOST_ENV = "OLLAMA_HOST"

_OLLAMA_DEFAULT_BASE = "http://localhost:11434"


def _http_get_json(url: str, timeout: float):
    """GET ``url`` and parse the body as JSON (raises on any failure).

    The single network seam: callers pass ``http_get=`` to stub it in tests,
    so detection is exercised without touching the network.
    """
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def hosted_providers() -> list[tuple[str, str]]:
    """``(provider_name, key_env_var)`` pairs the daemon can really route.

    Derived from ``tortoise.ingest._PROVIDERS`` (the session-extraction
    provider registry) in registration order, deduplicated — importing lazily
    so this module stays light for importers that only want the pure helpers.
    """
    from tortoise.ingest import _PROVIDERS

    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, (_base_url, key_env) in _PROVIDERS.items():
        if key_env and key_env not in seen:
            seen.add(key_env)
            out.append((name, key_env))
    return out


def detect_hosted_provider(env: dict | None = None) -> dict | None:
    """First hosted provider whose key env var is set (presence only).

    A key cannot be validated without a billable call, so detection is key
    presence — the same rule ``model_adapters._provider_keys_present`` /
    ``hosted_api._llm_provider_available`` / ``sdk._session_llm_provider`` use
    (raw env truthiness: a key is "set" when its value is non-empty).
    Never raises: a registry that cannot be imported means there is nothing
    to report (the caller's fail-open path still builds a message).
    """
    e = os.environ if env is None else env
    try:
        providers = hosted_providers()
    except Exception:
        _logger.warning("BYO-LLM: provider registry unavailable", exc_info=True)
        return None
    for name, key_env in providers:
        if e.get(key_env):
            return {"provider": name, "model": None, "source": key_env}
    return None


def ollama_base_urls(env: dict | None = None) -> list[str]:
    """The Ollama base to probe — the ONE base ``OllamaModel`` dials.

    ``OLLAMA_HOST`` (normalized to carry a scheme) when set (e.g.
    ``http://ollama:11434`` for the optional compose profile service), else
    ``http://localhost:11434``. A single-element list kept for the callers
    that iterate candidates: detection reports ONLY a URL the consumer
    resolves identically, so it never names a server ``ollama:<model>``
    cannot reach.
    """
    e = os.environ if env is None else env
    host = (e.get(_OLLAMA_HOST_ENV) or "").strip()
    if host:
        return [host if "://" in host else f"http://{host}"]
    return [_OLLAMA_DEFAULT_BASE]


def detect_ollama(env: dict | None = None, *,
                  timeout: float = _DETECT_TIMEOUT_S,
                  http_get=None) -> dict | None:
    """Detect a local Ollama serving the JSON API, returning its first model.

    Probes each candidate base with ``GET /api/tags``: a valid JSON dict whose
    ``models`` is a list is the capability check (the server answers a
    structured JSON API, which is what the "tool/JSON check" verifies). The
    first model name is reported; an empty list still counts as DETECTED (the
    server is there, the operator has not pulled a model yet).
    """
    http_get = http_get or _http_get_json
    for base in ollama_base_urls(env):
        url = base.rstrip("/") + "/api/tags"
        try:
            data = http_get(url, timeout)
        except Exception:
            continue
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            model = None
            models = data["models"]
            if models and isinstance(models[0], dict):
                model = models[0].get("name")
            return {"provider": PROVIDER_OLLAMA, "model": model, "source": base}
    return None


def detect_byo_llm(env: dict | None = None, *,
                   timeout: float = _DETECT_TIMEOUT_S,
                   http_get=None) -> dict:
    """Detect the first usable BYO-LLM provider, in the documented order.

    Never raises: every local probe catches its own transport/parse errors, so
    the caller (the boot signal) can always build a message. Returns
    ``{"provider": None, "model": None, "source": None}`` when nothing is
    detected — never ``None``, so a caller cannot trip on an absent result.
    """
    result = (detect_hosted_provider(env)
              or detect_ollama(env, timeout=timeout, http_get=http_get))
    if result is not None:
        return result
    return {"provider": None, "model": None, "source": None}


def byo_llm_signal(result: dict | None = None) -> str:
    """The one-line startup signal for a resolved detection result.

    Names the provider and (where a local server exposes one) the model id, or
    an actionable hint. Never contains a secret value — ``source`` carries an
    env-var NAME (for key-based providers) or a base URL, never a key.
    """
    if result is None:
        result = detect_byo_llm()
    provider = result.get("provider")
    model = result.get("model")
    source = result.get("source") or ""

    if provider == PROVIDER_OLLAMA:
        if model:
            return (f"BYO-LLM: ollama detected at {source} — model '{model}' "
                    "(use an `ollama:<model>` model spec).")
        return (f"BYO-LLM: ollama detected at {source} — no models pulled yet "
                "(run `ollama pull <model>`).")
    if provider:
        return (f"BYO-LLM: {provider} detected ({source} set) — configured for "
                "the daemon's session-extraction LLM lane.")
    try:
        keys = ", ".join(key for _name, key in hosted_providers())
        key_hint = f"set one of {keys}"
    except Exception:  # registry unavailable — still name the action
        key_hint = "set a hosted provider API key"
    return (
        f"BYO-LLM: none detected — {key_hint}, or run a local Ollama "
        "server (see docs/quickstart-selfhosted.md); the daemon still boots "
        "and serves."
    )


def emit_byo_llm_signal(env: dict | None = None) -> dict:
    """Emit the boot-time BYO-LLM signal; return the resolved result.

    Printed to stderr (the deploy ladder ``docker compose up`` shows) and
    logged, matching the off-box backup signal's seam. Fails open: an
    unexpected detection error degrades to the "none" hint rather than
    failing boot, and the value is never logged.
    """
    try:
        result = detect_byo_llm(env)
        message = byo_llm_signal(result)
    except Exception as exc:  # a boot signal must never fail boot
        # Includes a registry-import failure raised while BUILDING the "none"
        # message (e.g. hosted_providers()): build the fallback message without
        # touching the registry, so the fail-open path cannot raise.
        result = {"provider": None, "model": None, "source": None}
        message = ("BYO-LLM: detection unavailable (see logs) — the daemon "
                   "still boots and serves.")
        _logger.warning("selfhost BYO-LLM detection failed: %s", exc)
    print(f"tortoise selfhost: {message}", file=sys.stderr)
    # WARNING, not INFO: nothing sets a level for `tortoise.*` (uvicorn
    # configures only its own loggers) and the root default is WARNING, so an
    # INFO record would be dropped — the sibling boot signals
    # (`emit_off_box_backup_signal`, `report_effective_switches`) use WARNING
    # for the same reason.
    _logger.warning("selfhost %s", message)
    return result
