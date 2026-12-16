"""BYO-LLM auto-detection for the self-host daemon (#15905 Slice 1).

At boot, detect which LLM provider a self-hoster can use WITHOUT requiring
mandatory ``.env`` edits, and report it in ONE structured line — the selected
provider + model id, or an actionable hint when nothing is found. Detection
order (first match wins):

  1. ``ANTHROPIC_API_KEY`` — Anthropic's hosted API (key presence only; no call)
  2. ``OPENAI_API_KEY``    — OpenAI's hosted API (key presence only; no call)
  3. local Ollama          — ``OLLAMA_HOST``, else ``host.docker.internal:11434``,
                             else ``127.0.0.1:11434``; verified by ``GET /api/tags``
                             returning a JSON ``models`` list (the structured-JSON
                             capability check — a JSON-capable tags response is the
                             "tool/JSON check"; Ollama ≥0.3 serves tool calls)
  4. LM Studio             — ``LM_STUDIO_URL`` (an OpenAI-compatible ``/v1`` base,
                             else ``http://localhost:1234/v1``); verified by
                             ``GET /v1/models`` returning a JSON ``data`` list

Every network probe is bounded (1.5 s), catches every transport/parse error, and
never raises: detection DEGRADES to "none" rather than failing boot. No secret
value is ever logged — only the provider name and, where a local server exposes
one, the model id.

The ``agent-host`` pattern (a CLI-subscription proxy through the operator's
local Claude Code / Codex login) is deliberately EXCLUDED: it would route the
daemon's traffic through a subscription whose ToS binds the CLI to ONE human
operator, and API-key + Ollama/LM Studio covers the BYO-LLM surface cleanly.
The decision is recorded in ``docs/quickstart-selfhosted.md``.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.request

_logger = logging.getLogger(__name__)

PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_OPENAI = "openai"
PROVIDER_OLLAMA = "ollama"
PROVIDER_LM_STUDIO = "lmstudio"

#: Bound on each local-server probe. With no `OLLAMA_HOST` set a self-hoster
#: with no local server pays at most 3 × this at startup (two Ollama candidates
#: + one LM Studio); WITH `OLLAMA_HOST` set it is 4 × this (the explicit URL +
#: the two defaults + LM Studio) — max 6 s, and only when no API key is set. The
#: common cases (a key, or a listening localhost server) resolve in milliseconds.
_DETECT_TIMEOUT_S = 1.5

_ANTHROPIC_KEY_ENV = "ANTHROPIC_API_KEY"
_OPENAI_KEY_ENV = "OPENAI_API_KEY"
_OLLAMA_HOST_ENV = "OLLAMA_HOST"
_LM_STUDIO_URL_ENV = "LM_STUDIO_URL"

_OLLAMA_DEFAULT_BASES = (
    "http://host.docker.internal:11434",
    "http://127.0.0.1:11434",
)
_LM_STUDIO_DEFAULT_BASE = "http://localhost:1234/v1"


def _http_get_json(url: str, timeout: float):
    """GET ``url`` and parse the body as JSON (raises on any failure).

    The single network seam: callers pass ``http_get=`` to stub it in tests,
    so detection is exercised without touching the network.
    """
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def detect_anthropic(env: dict | None = None) -> dict | None:
    """Anthropic API — key presence only (no probe; a key cannot be validated
    without a billable call)."""
    e = os.environ if env is None else env
    if (e.get(_ANTHROPIC_KEY_ENV) or "").strip():
        return {"provider": PROVIDER_ANTHROPIC, "model": None,
                "source": _ANTHROPIC_KEY_ENV}
    return None


def detect_openai(env: dict | None = None) -> dict | None:
    """OpenAI API — key presence only (same rationale as Anthropic)."""
    e = os.environ if env is None else env
    if (e.get(_OPENAI_KEY_ENV) or "").strip():
        return {"provider": PROVIDER_OPENAI, "model": None,
                "source": _OPENAI_KEY_ENV}
    return None


def ollama_base_urls(env: dict | None = None) -> list[str]:
    """The Ollama base URLs to probe, in order.

    ``OLLAMA_HOST`` (normalized to carry a scheme) is probed FIRST — it is the
    operator's explicit pointer (e.g. ``http://ollama:11434`` for the optional
    compose profile service) — then the two in-container reachability defaults.
    Deduplicated, order preserved.
    """
    e = os.environ if env is None else env
    urls: list[str] = []
    host = (e.get(_OLLAMA_HOST_ENV) or "").strip()
    if host:
        urls.append(host if "://" in host else f"http://{host}")
    urls.extend(_OLLAMA_DEFAULT_BASES)
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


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


def lm_studio_base_url(env: dict | None = None) -> str:
    """The OpenAI-compatible ``/v1`` base for LM Studio.

    ``LM_STUDIO_URL`` is the operator's explicit base (expected to be the
    ``/v1`` base; documented in the quickstart). Default is the standard
    localhost LM Studio port.
    """
    e = os.environ if env is None else env
    return (e.get(_LM_STUDIO_URL_ENV) or _LM_STUDIO_DEFAULT_BASE).strip().rstrip("/")


def detect_lm_studio(env: dict | None = None, *,
                     timeout: float = _DETECT_TIMEOUT_S,
                     http_get=None) -> dict | None:
    """Detect an LM Studio OpenAI-compatible server via ``GET /v1/models``.

    A valid JSON dict whose ``data`` is a list (the OpenAI ``models`` shape)
    is the capability check; the first model id is reported.
    """
    http_get = http_get or _http_get_json
    base = lm_studio_base_url(env)
    url = base.rstrip("/") + "/models"
    try:
        data = http_get(url, timeout)
    except Exception:
        return None
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        model = None
        items = data["data"]
        if items and isinstance(items[0], dict):
            model = items[0].get("id")
        return {"provider": PROVIDER_LM_STUDIO, "model": model, "source": base}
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
    result = (detect_anthropic(env)
              or detect_openai(env)
              or detect_ollama(env, timeout=timeout, http_get=http_get)
              or detect_lm_studio(env, timeout=timeout, http_get=http_get))
    if result is not None:
        return result
    return {"provider": None, "model": None, "source": None}


def byo_llm_signal(result: dict | None = None) -> str:
    """The one-line startup signal for a resolved detection result.

    Names the provider and (where a local server exposes one) the model id, or
    an actionable hint. Never contains a secret value — ``source`` carries an
    env-var NAME (for key-based providers) or a base URL, never a key.
    """
    result = detect_byo_llm() if result is None else result
    provider = result.get("provider")
    model = result.get("model")
    source = result.get("source") or ""

    if provider == PROVIDER_ANTHROPIC:
        return ("BYO-LLM: anthropic detected (ANTHROPIC_API_KEY set) — "
                "pin a model with TORTOISE_ASK_MODEL.")
    if provider == PROVIDER_OPENAI:
        return ("BYO-LLM: openai detected (OPENAI_API_KEY set) — "
                "pin a model with TORTOISE_ASK_MODEL.")
    if provider == PROVIDER_OLLAMA:
        if model:
            return f"BYO-LLM: ollama detected at {source} — model '{model}'."
        return (f"BYO-LLM: ollama detected at {source} — no models pulled yet "
                "(run `ollama pull <model>`).")
    if provider == PROVIDER_LM_STUDIO:
        if model:
            return f"BYO-LLM: lmstudio detected at {source} — model '{model}'."
        return (f"BYO-LLM: lmstudio detected at {source} — no models loaded.")
    return (
        "BYO-LLM: none detected — set ANTHROPIC_API_KEY or OPENAI_API_KEY, or "
        "run a local Ollama / LM Studio server (see docs/quickstart-selfhosted.md); "
        "the daemon still boots and serves."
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
    except Exception as exc:  # noqa: BLE001 — a boot signal must never fail boot
        result = {"provider": None, "model": None, "source": None}
        _logger.warning("selfhost BYO-LLM detection failed: %s", exc)
    message = byo_llm_signal(result)
    print(f"tortoise selfhost: {message}", file=sys.stderr)
    _logger.info("selfhost %s", message)
    return result
