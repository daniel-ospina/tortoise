"""Telegram push notifications — dual-channel alert sink (human-facing leg).

Standalone module: sends Telegram Bot API messages. Callers inject
bot_token + chat_id explicitly — no implicit env reads or global state. The
module is alert-kind-agnostic: any system (DR/backup, deploy health, CI
failures) can reuse it by calling ``send_message`` directly.

Per the Telegram Bot API:
- sendMessage auth via bot token in URL path
- Rate limit: 30 msg/s (irrelevant at our volume)
- chat_id is the target (private chat with the bot, group, or channel)

TWO TRANSPORTS, ONE CONTRACT (#16025). ``httpx`` when it is importable (the
hosted runtime), and a stdlib ``urllib.request`` leg when it is not — the
out-of-band provider-balance monitor runs under `python3 -m
tortoise.provider_balance` on a bare GitHub Actions runner, which installs no
packages, so an unconditional ``import httpx`` would make the ONE leg that must
never be deaf (the page that says hosted credits are gone) the one leg that
cannot start. The guard is an optional import, not a removal: ``httpx`` stays the
default path, so the hosted runtime's behaviour and every existing caller are
unchanged.

Both legs share the same response validation (HTTP 2xx **and** JSON
``{"ok": true}`` — a 200 carrying ``ok: false`` is a refusal, not a send) and the
same error scrubbing (the bot token is a credential, and a raised message must not
carry it into a log).

Integration pattern (from hosted_api.py):
    from tortoise.telegram_push import send_message
    def push_telegram(text: str) -> None:
        send_message(cfg.telegram_bot_token, cfg.telegram_chat_id, text)
"""

from __future__ import annotations

import http.client
import json
import logging
import urllib.error
import urllib.request

try:  # pragma: no cover - the import itself is the only branch
    import httpx
except ModuleNotFoundError:  # pragma: no cover - exercised by the stdlib-leg tests
    httpx = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"

#: The Telegram Bot API segment that carries the bot token. A raised message may
#: quote the URL it failed on, so it is scrubbed from BOTH legs' errors.
_BOT_PATH_SENTINEL = "/bot"

#: Minimum token length scrubbed as a LITERAL. Below this a value is
#: indistinguishable from prose — the test suite passes ``"tok"`` and every
#: sentence containing ``tok`` would be rewritten.
_MIN_TOKEN_SCRUB_LEN = 8

#: Resend-free, dependency-free UA. Cloudflare-fronted APIs in this fleet reject
#: the default ``Python-urllib/x.y`` agent (HTTP 403 / error 1010); one constant,
#: so both legs send the identity the vendor documents.
USER_AGENT = "tortoise-api/0.1"


class TelegramPushError(RuntimeError):
    """Telegram API call failed — caller should handle (best-effort push)."""


def _scrub(text: str, bot_token: str) -> str:
    """Remove the bot token from ``text`` — as a URL segment AND as a literal.

    Both halves matter: a URL-shaped message leaks the token between two slashes,
    while a transport error (``... /bot123:ABC/ ...`` echoed by a proxy, or an
    ``OSError`` naming the resolved path) can carry it bare.
    """
    out = text
    marker = f"{_BOT_PATH_SENTINEL}{bot_token}"
    if bot_token and marker in out:
        out = out.replace(marker, f"{_BOT_PATH_SENTINEL}[redacted]")
    if bot_token and len(bot_token) >= _MIN_TOKEN_SCRUB_LEN and bot_token in out:
        out = out.replace(bot_token, "[redacted]")
    return out


def _validate_body(body: object, bot_token: str) -> dict:
    """Assert the Bot API's own success marker; return the parsed dict.

    ``ok`` must be present and ``True``: Telegram answers 2xx with
    ``{"ok": false, "description": ...}`` for a refused send (bad chat id, bot
    blocked), and treating that as success is the silent-drop this check exists
    to remove. A body that is not an object at all is the same failure one layer
    down (a proxy's HTML error page), so it is a ``TelegramPushError`` too.
    """
    if not isinstance(body, dict):
        raise TelegramPushError(
            _scrub(f"telegram api returned a non-object body: {type(body).__name__}",
                   bot_token))
    if body.get("ok") is not True:
        description = body.get("description", "unknown")
        raise TelegramPushError(_scrub(
            f"telegram api returned ok=false: {description}", bot_token))
    return body


def _send_httpx(url: str, payload: dict, bot_token: str, timeout: float) -> dict:
    """The hosted path — unchanged call shape (``post(url, json=, timeout=)``)."""
    try:
        response = httpx.post(url, json=payload, timeout=timeout)
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError as e:
            raise TelegramPushError(_scrub(
                f"telegram api returned an unparseable body: {e}", bot_token)) from e
        return _validate_body(body, bot_token)
    except httpx.HTTPStatusError as e:
        raise TelegramPushError(_scrub(
            f"telegram api {e.response.status_code}: {e.response.text[:300]}",
            bot_token)) from e
    except httpx.RequestError as e:
        raise TelegramPushError(_scrub(
            f"telegram request failed: {e}", bot_token)) from e


def _send_urllib(url: str, payload: dict, bot_token: str, timeout: float) -> dict:
    """The dependency-free path (GitHub Actions runners install no packages)."""
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as e:
        # HTTPError is file-like; read it inside a guard so a body that cannot be
        # drained cannot mask the STATUS — which is the diagnostic that matters.
        detail = ""
        with e:
            try:
                detail = e.read()[:300].decode("utf-8", "replace")
            except Exception:
                detail = ""
        raise TelegramPushError(_scrub(
            f"telegram api {e.code}: {detail}", bot_token)) from e
    except (urllib.error.URLError, TimeoutError, OSError,
            http.client.HTTPException) as e:
        # TimeoutError/socket.timeout/OSError are NOT URLError subclasses, and a
        # truncated response raises http.client.HTTPException — all three are the
        # same "the request failed" class to this caller.
        raise TelegramPushError(_scrub(
            f"telegram request failed: {e}", bot_token)) from e
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as e:
        raise TelegramPushError(_scrub(
            f"telegram api returned an unparseable body: {e}", bot_token)) from e
    return _validate_body(body, bot_token)


def send_message(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    timeout: float = 15.0,
) -> dict:
    """Send a Telegram message via Bot API sendMessage.

    Args:
        bot_token: Telegram bot token (from @BotFather).
        chat_id: Target chat ID (private chat, group, or channel).
        text: Message text (plain text — no markdown escaping).
        timeout: HTTP request timeout in seconds.

    Returns:
        Parsed JSON response dict from Telegram.

    Raises:
        TelegramPushError: On any HTTP or API error.
    """
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/sendMessage"
    payload: dict[str, str] = {"chat_id": str(chat_id), "text": text}
    if httpx is not None:
        return _send_httpx(url, payload, bot_token, timeout)
    return _send_urllib(url, payload, bot_token, timeout)
