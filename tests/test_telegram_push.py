"""Tests for tortoise/telegram_push.py — standalone Telegram push module."""

from __future__ import annotations  # noqa: I001

import httpx
import pytest

from tortoise.telegram_push import (
    TelegramPushError,
    send_message,
)


# ── Unit tests ───────────────────────────────────────────────────────────────

def test_send_message_happy_path(monkeypatch):
    """send_message returns the Telegram response dict on success."""
    calls = []

    def mock_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        # Return a fake response-like object
        class FakeResponse:
            def raise_for_status(self):
                pass
            def json(self):
                return {"ok": True, "result": {"message_id": 42}}
        return FakeResponse()

    monkeypatch.setattr("tortoise.telegram_push.httpx.post", mock_post)
    result = send_message("tok123", "chat456", "hello")
    assert result == {"ok": True, "result": {"message_id": 42}}
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.telegram.org/bottok123/sendMessage"
    assert calls[0]["json"] == {"chat_id": "chat456", "text": "hello"}


def test_send_message_api_error(monkeypatch):
    """send_message raises TelegramPushError when Telegram returns ok=false."""

    def mock_post(url, json=None, timeout=None):
        class FakeResponse:
            def raise_for_status(self):
                pass
            def json(self):
                return {"ok": False, "description": "chat not found"}
        return FakeResponse()

    monkeypatch.setattr("tortoise.telegram_push.httpx.post", mock_post)
    with pytest.raises(TelegramPushError, match=r"ok=false.*chat not found"):
        send_message("tok", "bad", "hi")


def test_send_message_http_error(monkeypatch):
    """send_message raises TelegramPushError on HTTP 5xx."""

    def mock_post(url, json=None, timeout=None):
        class FakeResponse:
            def raise_for_status(self):
                raise httpx.HTTPStatusError(
                    "server error",
                    request=httpx.Request("POST", url),
                    response=httpx.Response(503, text="Service Unavailable"),
                )
        return FakeResponse()

    monkeypatch.setattr("tortoise.telegram_push.httpx.post", mock_post)
    with pytest.raises(TelegramPushError, match="telegram api 503"):
        send_message("tok", "chat", "hi")


def test_send_message_network_error(monkeypatch):
    """send_message raises TelegramPushError on connection failure."""

    def mock_post(url, json=None, timeout=None):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("tortoise.telegram_push.httpx.post", mock_post)
    with pytest.raises(TelegramPushError, match="connection refused"):
        send_message("tok", "chat", "hi")


def test_send_message_timeout(monkeypatch):
    """send_message raises TelegramPushError on request timeout."""

    def mock_post(url, json=None, timeout=None):
        raise httpx.TimeoutException("timed out")

    monkeypatch.setattr("tortoise.telegram_push.httpx.post", mock_post)
    with pytest.raises(TelegramPushError, match="timed out"):
        send_message("tok", "chat", "hi")


def test_chat_id_coerced_to_string(monkeypatch):
    """Integer chat_ids are converted to string for the JSON payload."""
    calls = []

    def mock_post(url, json=None, timeout=None):
        calls.append(json)
        class FakeResponse:
            def raise_for_status(self):
                pass
            def json(self):
                return {"ok": True, "result": {}}
        return FakeResponse()

    monkeypatch.setattr("tortoise.telegram_push.httpx.post", mock_post)
    send_message("tok", 123456, "hi")  # int chat_id
    assert calls[0]["chat_id"] == "123456"


# ── #16025: the stdlib leg (no httpx on a stock GitHub runner) ───────────────
#
# `python3 -m tortoise.provider_balance` runs on an `ubuntu-latest` runner that
# installs no packages, so the ONE leg that must never be deaf (the page saying
# hosted credits are gone) cannot depend on httpx being importable. These drive the
# `urllib.request` fallback with `telegram_push.httpx` set to None — the exact state
# a bare runner is in — and pin the same response contract on both legs.

import http.client  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import urllib.error  # noqa: E402


class _UrllibResponse:
    def __init__(self, payload, status=200):
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _urllib_leg(monkeypatch):
    monkeypatch.setattr("tortoise.telegram_push.httpx", None)
    seen: list = []

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        return _UrllibResponse({"ok": True, "result": {"message_id": 7}})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return seen


def test_stdlib_leg_sends_the_same_request(monkeypatch):
    """No httpx → urllib, with the body, UA and URL the Bot API expects."""
    seen = _urllib_leg(monkeypatch)
    assert send_message("bot-token-123", 42, "hello") == {
        "ok": True, "result": {"message_id": 7}}
    request = seen[0]
    assert request.full_url == "https://api.telegram.org/botbot-token-123/sendMessage"
    assert request.get_method() == "POST"
    assert request.get_header("User-agent") == "tortoise-api/0.1"
    assert json.loads(request.data) == {"chat_id": "42", "text": "hello"}


def test_stdlib_leg_classifies_every_failure_like_the_httpx_leg(monkeypatch):
    """HTTP status, transport fault, truncation and a refused send — all
    `TelegramPushError`, all with the token scrubbed out of the message.

    The tuple is the point: `TimeoutError`, `OSError` and
    `http.client.HTTPException` are NOT `URLError` subclasses, so a leg that caught
    only `URLError` would leak a raw `socket.timeout` out of an alert path.
    """
    monkeypatch.setattr("tortoise.telegram_push.httpx", None)

    def raise_instead(exc):
        return lambda request, timeout=None: (_ for _ in ()).throw(exc)

    cases = [
        (urllib.error.HTTPError("https://api.telegram.org/botsecret-token-xyz/sendMessage",
                                503, "err", {}, io.BytesIO(b"down")),
         "telegram api 503"),
        (urllib.error.URLError("no route"), "telegram request failed"),
        (TimeoutError("timed out"), "telegram request failed"),
        (OSError("connection reset"), "telegram request failed"),
        (http.client.IncompleteRead(b"x"), "telegram request failed"),
    ]
    for exc, expected in cases:
        monkeypatch.setattr("urllib.request.urlopen", raise_instead(exc))
        with pytest.raises(TelegramPushError) as err:
            send_message("secret-token-xyz", "chat", "hi")
        assert expected in str(err.value)
        assert "secret-token-xyz" not in str(err.value)

    # A 200 carrying `ok: false` is a REFUSAL, not a send.
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None:
                        _UrllibResponse({"ok": False, "description": "chat not found"}))
    with pytest.raises(TelegramPushError, match=r"ok=false.*chat not found"):
        send_message("tok", "chat", "hi")

    # …and so is a body that is not JSON at all (a proxy's HTML error page).
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None:
                        _UrllibResponse(b"<html>blocked</html>"))
    with pytest.raises(TelegramPushError, match="unparseable"):
        send_message("tok", "chat", "hi")

    # A non-object JSON body is the same failure one layer down.
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None:
                        _UrllibResponse([1, 2, 3]))
    with pytest.raises(TelegramPushError, match="non-object"):
        send_message("tok", "chat", "hi")
