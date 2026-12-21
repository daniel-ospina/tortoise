"""Provider routing unit tests (#1530 P2).

Pins the D2 resolution table (TORTOISE_EXTRACTOR_PROVIDER + key inference,
explicit-keyless fail-closed, invalid value), the D6 model-id wire
normalization (direct = bare id, openrouter = family-prefixed), and the
RoutingModel failover contract (D4/D5): failover on transient AND on the full
billing-exhaustion class (bare 402 + key-limit 403, #16050), NO failover on
auth/config 4xx, sticky forward-only per extraction, in-process cooldown flap
guard.
"""
from __future__ import annotations

import contextlib
import json
import urllib.error

import pytest
import requests

from tortoise.model_adapters import (
    MODELS,
    RotatingModel,
    RoutingModel,
    _note_failure,
    _primary_in_cooldown,
    _reset_failover_cooldown,
    build_extractor_model,
    resolve_extractor_provider,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    _reset_failover_cooldown()
    for k in ("TORTOISE_EXTRACTOR_PROVIDER", "DEEPSEEK_API_KEY",
              "OPENROUTER_API_KEY", "VENICE_API_KEY",
              "FIREWORKS_API_KEY", "TOGETHER_API_KEY",
              "TORTOISE_FIREWORKS_MODEL", "TORTOISE_TOGETHER_MODEL",
              "TORTOISE_EXTRACT_MODEL",
              "TORTOISE_EXTRACTOR_FAILOVER_COOLDOWN",
              "TORTOISE_ASK_MODEL", "TORTOISE_ASK_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    yield
    _reset_failover_cooldown()


# ── resolve_extractor_provider — the full D2 table ─────────────────────────

def test_resolve_deepseek_direct_with_both_keys(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "deepseek-direct")
    assert resolve_extractor_provider() == ("deepseek-direct", ["deepseek-direct", "openrouter"])


def test_resolve_openrouter_with_both_keys(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "openrouter")
    assert resolve_extractor_provider() == ("openrouter", ["openrouter", "deepseek-direct"])


def test_resolve_deepseek_direct_without_fallback(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "deepseek-direct")
    assert resolve_extractor_provider() == ("deepseek-direct", ["deepseek-direct"])


def test_resolve_openrouter_without_fallback(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "openrouter")
    assert resolve_extractor_provider() == ("openrouter", ["openrouter"])


def test_resolve_explicit_deepseek_missing_key_fails_closed(monkeypatch):
    """Explicit provider names a key that isn't set → ValueError, never
    silently route elsewhere."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")  # wrong key present
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "deepseek-direct")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        resolve_extractor_provider()


def test_resolve_explicit_openrouter_missing_key_fails_closed(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")  # wrong key present
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "openrouter")
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        resolve_extractor_provider()


def test_resolve_invalid_value_lists_valid(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "anthropic")
    with pytest.raises(ValueError, match="deepseek-direct \\| openrouter"):
        resolve_extractor_provider()


def test_resolve_unset_infers_deepseek_primary(monkeypatch):
    """Unset TORTOISE_EXTRACTOR_PROVIDER + both keys → deepseek-direct primary
    (owner-confirmed production decision, epic #1509 00-scope item 6)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    assert resolve_extractor_provider() == ("deepseek-direct", ["deepseek-direct", "openrouter"])


def test_resolve_unset_deepseek_only(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    assert resolve_extractor_provider() == ("deepseek-direct", ["deepseek-direct"])


def test_resolve_unset_openrouter_only(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    assert resolve_extractor_provider() == ("openrouter", ["openrouter"])


def test_resolve_unset_no_keys(monkeypatch):
    """No keys → (None, None) — the caller gate fails closed as today."""
    assert resolve_extractor_provider() == (None, None)


def test_resolve_case_insensitive(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "DeepSeek-Direct")
    assert resolve_extractor_provider()[0] == "deepseek-direct"


# ── model-id wire normalization (D6) ────────────────────────────────────────

def _fake_post_logger():
    """Monkeypatches requests.post; returns the call log [(url, body)]."""
    log = []

    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    def _fake_post(self_or_url, *args, **kwargs):
        if args:  # noqa: SIM108
            url = args[0]
        else:
            url = self_or_url
        log.append((url, kwargs.get("json", {})))
        return _FakeResp()

    return log, _fake_post


def test_direct_route_sends_nonreasoning_model_id(monkeypatch):
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    model = build_extractor_model("deepseek/deepseek-v4-flash",
                                  max_tokens=4000, temperature=0.0)
    out = model.complete(system="s", user="u")
    assert out == "ok"
    url, body = log[0]
    assert url == "https://api.deepseek.com/v1/chat/completions"
    # #1790: the direct route sends the current documented flash id with
    # thinking explicitly disabled — 'deepseek-v4-flash' reasons by DEFAULT
    # (thinking: high) and collapses to empty output; the legacy
    # non-reasoning alias was retired upstream 2026-07-24 (still served
    # during the transition).
    assert body["model"] == "deepseek-v4-flash"
    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == 4000


def test_direct_v4pro_does_not_disable_thinking(monkeypatch):
    """#1790 scope guard: the thinking-disable is flash-family only —
    'deepseek-v4-pro' keeps its default (no collapse evidence, pending
    verification)."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    model = build_extractor_model("deepseek-v4-pro-direct")
    model.complete(system="s", user="u")
    body = log[0][1]
    assert body["model"] == "deepseek-v4-pro"
    assert "thinking" not in body


def test_flash_direct_registry_model_disables_thinking(monkeypatch):
    """#1790 drift catch: the REGISTRY ``deepseek-flash-direct`` entry (the
    eval harness' actual production path) must reach the thinking-disable
    gate. A future id rename in MODELS without updating the gate fails this
    — prefixed ids (e.g. "deepseek/deepseek-v4-flash") must not bypass it.
    The v4-pro sibling must NOT carry thinking (flash-family only)."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    model = MODELS["deepseek-flash-direct"]()
    out = model.complete(system="s", user="u")
    assert out == "ok"
    body = log[0][1]
    assert body["model"] == "deepseek-v4-flash"
    assert body["thinking"] == {"type": "disabled"}

    # v4-pro sibling: flash-family only — no thinking key.
    log2, fake2 = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake2)
    MODELS["deepseek-v4-pro-direct"]().complete(system="s", user="u")
    body2 = log2[0][1]
    assert body2["model"] == "deepseek-v4-pro"
    assert "thinking" not in body2

    # prefixed direct construction must reach the same gate (the router
    # strips prefixes at _build_single, but a directly-built adapter with a
    # prefixed id must not bypass it) — this assertion fails under a
    # literal `self.id == "deepseek-v4-flash"` gate (mutation-verified).
    from tortoise.model_adapters import DeepSeekDirectModel
    log3, fake3 = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake3)
    prefixed = DeepSeekDirectModel("deepseek/deepseek-v4-flash")
    prefixed.complete(system="s", user="u")
    body3 = log3[0][1]
    assert body3["thinking"] == {"type": "disabled"}


def test_deepseek_direct_json_mode_default_on(monkeypatch):
    """#1746 (D6): JSON-mode parity on the direct path — the request body
    carries ``response_format`` under the default TORTOISE_JSON_MODE=1
    WHEN the prompt requests JSON (the S2/S4 extractor prompts say
    "JSON object" — #1782 gates on this: DeepSeek 400s otherwise)."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.delenv("TORTOISE_JSON_MODE", raising=False)
    model = build_extractor_model("deepseek/deepseek-v4-flash")
    model.complete(system="Return a JSON object per the contract", user="u")
    assert log[0][1]["response_format"] == {"type": "json_object"}


def test_json_mode_omitted_for_non_json_prompt(monkeypatch):
    """#1782: json_object mode is NOT sent when the prompt doesn't contain
    the text "json" — DeepSeek returns HTTP 400 for that combination (the
    preflight billing probe / ping prompts have no "json"). The mode must be
    prompt-gated, not unconditional under TORTOISE_JSON_MODE=1."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.delenv("TORTOISE_JSON_MODE", raising=False)
    model = build_extractor_model("deepseek/deepseek-v4-flash")
    model.complete(system="You are a story summarizer.", user="Tell me a story.")
    assert "response_format" not in log[0][1]


def test_json_mode_gate_case_insensitive(monkeypatch):
    """#1782: the gate is case-insensitive — the S2/S4 prompts say
    "JSON object" (uppercase); the probe prompts omit it entirely."""
    from tortoise.model_adapters import _prompt_requests_json
    assert _prompt_requests_json("Return a JSON object", "u") is True
    assert _prompt_requests_json("json output expected", "u") is True
    assert _prompt_requests_json("You are a summarizer.", "Tell a story.") is False
    assert _prompt_requests_json(None, None) is False


def test_should_send_json_mode_env_gate(monkeypatch):
    """#1782: pin the env branch of the 2x2 gate matrix directly on
    ``_should_send_json_mode`` — prompt-requests-JSON x env-flag.
    env=0 alone must suppress the mode even when the prompt asks for
    JSON; env unset/1 must enable it; a non-JSON prompt never sends it."""
    from tortoise.model_adapters import _should_send_json_mode
    monkeypatch.setenv("TORTOISE_JSON_MODE", "0")
    assert _should_send_json_mode("Return a JSON object", "u") is False
    monkeypatch.setenv("TORTOISE_JSON_MODE", "1")
    assert _should_send_json_mode("Return a JSON object", "u") is True
    monkeypatch.delenv("TORTOISE_JSON_MODE", raising=False)
    assert _should_send_json_mode("Return a JSON object", "u") is True
    assert _should_send_json_mode("You are a summarizer.", "Tell a story.") is False


def test_deepseek_direct_json_mode_disabled(monkeypatch):
    """#1746 (D6): TORTOISE_JSON_MODE=0 omits ``response_format`` entirely
    (the documented escape hatch). The prompt REQUESTS JSON so the absence
    is attributable to the env toggle alone, not the prompt gate — mirrors
    test_deepseek_direct_json_mode_default_on (env is the only delta)."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("TORTOISE_JSON_MODE", "0")
    model = build_extractor_model("deepseek/deepseek-v4-flash")
    model.complete(system="Return a JSON object per the contract", user="u")
    assert "response_format" not in log[0][1]


def test_openrouter_route_sends_family_prefixed_model_id(monkeypatch):
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    model = build_extractor_model("deepseek/deepseek-v4-flash",
                                  max_tokens=None, temperature=0.0)
    model.complete(system="s", user="u")
    url, body = log[0]
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert body["model"] == "deepseek/deepseek-v4-flash"  # unchanged


def test_no_key_lenient_build_defaults_to_openrouter(monkeypatch):
    """D3: no keys → lenient single OpenRouter adapter (back-compat for
    direct callers / TestModelAdapterBounds)."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    model = build_extractor_model()
    assert model.provider == "openrouter"
    assert model.fallback is None
    model.complete(system="s", user="u")
    assert log[0][0] == "https://openrouter.ai/api/v1/chat/completions"


def test_openrouter_json_mode_default_on(monkeypatch):
    """#1782: the OpenRouter path carries ``response_format`` under the
    default TORTOISE_JSON_MODE=1 WHEN the prompt requests JSON — pins the
    gate on OpenRouterModel.complete itself (the DeepSeek-only tests would
    stay green if the OpenRouter gate were missing, and the RoutingModel
    preflight-probe failover would silently carry json_object on non-JSON
    prompts — the exact drift class #1782 repairs)."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")  # no DEEPSEEK key → OpenRouter primary
    monkeypatch.delenv("TORTOISE_JSON_MODE", raising=False)
    model = build_extractor_model("deepseek/deepseek-v4-flash")
    model.complete(system="Return a JSON object per the contract", user="u")
    assert log[0][0] == "https://openrouter.ai/api/v1/chat/completions"
    assert log[0][1]["response_format"] == {"type": "json_object"}


def test_openrouter_json_mode_omitted_for_non_json_prompt(monkeypatch):
    """#1782: the OpenRouter path omits ``response_format`` on probe-shaped
    non-JSON prompts (the preflight probe / ping) — json_object must not
    leak through the OpenRouter fallback lane either."""
    log, fake = _fake_post_logger()
    monkeypatch.setattr(requests.sessions.Session, "post", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.delenv("TORTOISE_JSON_MODE", raising=False)
    model = build_extractor_model("deepseek/deepseek-v4-flash")
    model.complete(system="You are a story summarizer.", user="Tell me a story.")
    assert log[0][0] == "https://openrouter.ai/api/v1/chat/completions"
    assert "response_format" not in log[0][1]


def test_default_model_id_from_env(monkeypatch):
    monkeypatch.setenv("TORTOISE_EXTRACT_MODEL", "deepseek/deepseek-v4-pro")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    model = build_extractor_model()
    assert model.primary.id == "deepseek-v4-pro"          # stripped for direct


# ── RoutingModel failover contract (D4/D5) ──────────────────────────────────

class _StubAdapter:
    """complete() stub with a call counter + scripted behavior."""
    def __init__(self, provider: str):
        self.provider = provider
        self.calls = 0
        self._exc = None

    def fail_with(self, exc: BaseException):
        self._exc = exc
        return self

    def complete(self, *, system, user, max_tokens: int | None = None):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return f"{self.provider}:{system}:{user}"


def test_failover_on_transient_uses_fallback(monkeypatch):
    _reset_failover_cooldown()
    primary = _StubAdapter("deepseek-direct").fail_with(requests.ConnectionError("down"))
    fallback = _StubAdapter("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=0)
    out = model.complete(system="s", user="u")
    assert out.startswith("openrouter:")
    assert primary.calls == 1
    assert fallback.calls == 1
    assert model.last_route == "openrouter"
    assert model.route == "openrouter"
    assert model.failover_used is True
    assert model.errors and "ConnectionError" in model.errors[0]


def test_fatal_4xx_no_failover(monkeypatch):
    """FATAL auth (401, and a 403 with no key-limit body) → the exception
    propagates and the fallback is NEVER called.

    402 is deliberately NOT in this loop: since #16050 the full billing class
    (bare 402 + key-limit 403) FAILS OVER — see
    ``test_routing_402_fails_over_to_openrouter_16050``. What stays fatal here
    is the class where the bug is the same on every lane.
    """
    for status in (401, 403):
        _reset_failover_cooldown()
        err = requests.HTTPError(f"HTTP {status}")
        err.response = type("R", (), {"status_code": status})()
        primary = _StubAdapter("deepseek-direct").fail_with(err)
        fallback = _StubAdapter("openrouter")
        model = RoutingModel(primary, fallback, cooldown_s=0)
        with pytest.raises(requests.HTTPError):
            model.complete(system="s", user="u")
        assert fallback.calls == 0, f"fallback must never run on {status}"
        assert model.failover_used is False


def test_billing_exhausted_fails_over_to_fallback(monkeypatch):
    """The FULL billing class fails over on the 1-2-provider ``RoutingModel``.

    Both legs are #16050's subject: the bare HTTP 402 (the owner ruling of
    2026-12-12 — OpenRouter is the automatic backup when DeepSeek's credits run
    out; ⛔ OVERRIDES #1987/#1509/#4960) and the 403 carrying the provider's
    key-limit body (#4960/#4860, unchanged). The issue's own scenario: keyed
    deepseek + openrouter, the deepseek leg's balance spent.

    REDs on pre-#16050 code for the 402 leg (the gate consulted only the narrow
    ``is_key_limit_403``, so the fallback was never tried)."""
    for status, body in ((402, None), (403, OR_KEY_LIMIT_BODY)):
        _reset_failover_cooldown()
        err = _http_error(status) if body is None else _http_error_body(status, body)
        primary = _StubAdapter("deepseek-direct").fail_with(err)
        fallback = _StubAdapter("openrouter")
        model = RoutingModel(primary, fallback, cooldown_s=0)
        out = model.complete(system="s", user="u")
        assert out.startswith("openrouter:"), (status, out)
        assert primary.calls == 1
        assert fallback.calls == 1, f"fallback must be called on {status}"
        assert model.last_route == "openrouter"
        assert model.route == "openrouter"
        assert model.failover_used is True


def test_routing_402_fails_over_to_openrouter_16050():
    """#16050 (⛔ OVERRIDES #1987/#1509/#4960): a bare HTTP 402 on the primary
    FAILS OVER to the configured fallback.

    Owner ruling 2026-12-12 (@daniel-ospina): hosted production provisions
    DEEPSEEK_API_KEY + OPENROUTER_API_KEY, so OpenRouter must act as the
    automatic backup when DeepSeek answers 402 (credits exhausted). Raising a
    dead primary while a funded backup sits configured is an outage, not
    policy.

    What did NOT widen, and is pinned elsewhere in this file: 401 and a
    signature-less 403 stay fatal with no failover
    (``test_fatal_credential_error_reraises_without_failover``), a 402 with NO
    fallback still raises (``test_failover_policy_pin``), and
    ``is_fatal(402)`` / ``FATAL_STATUS_CODES`` are untouched, so the M2/M3
    retry-abort TAXONOMY still classifies 402 as FATAL.

    ⛔ What that last clause does NOT buy, stated because the difference was
    measured in review: a consumer that probes THROUGH a failover-capable
    wrapper no longer OBSERVES the 402 — the wrapper serves it from the backup
    first. `tools/longmem_eval/preflight.py` is such a consumer, so its
    extractor probe now returns ok with `route` naming the serving lane rather
    than aborting; pinned by
    ``test_longmem_preflight.py::test_preflight_probe_through_the_router_absorbs_a_primary_402``.
    Preserving the taxonomy does not preserve a wrapper-grained contract."""
    from tortoise.model_adapters import is_fatal

    _reset_failover_cooldown()
    err = _http_error(402)
    primary = _StubAdapter("deepseek-direct").fail_with(err)
    fallback = _StubAdapter("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=0)
    out = model.complete(system="s", user="u")
    assert out.startswith("openrouter:"), out
    assert primary.calls == 1
    assert fallback.calls == 1, "a 402 must fail over to the backup lane (#16050)"
    assert model.failover_used is True
    assert model.route == "openrouter"
    # The taxonomy is NOT the routing gate: 402 still classifies FATAL for M2/M3.
    assert is_fatal(err) is True


def _half_open_probe_state(model, cooldown_s: float = 300.0) -> None:
    """Put ``model`` in Site 1's state — the half-open probe branch (#2384
    option A): sticky failover is set, the PRIMARY's cooldown has lapsed (it
    may be healthy again), and the FALLBACK is still cooling from its own
    deadline abort. Exactly one probe call may go back to the primary.
    """
    _reset_failover_cooldown()
    model._failed_over = True
    _note_failure(model.fallback.provider, cooldown_s)
    assert _primary_in_cooldown(model.primary.provider, cooldown_s) is False
    assert _primary_in_cooldown(model.fallback.provider, cooldown_s) is True


def test_half_open_probe_402_recools_primary_and_falls_back():
    """#16050 SITE 1: the half-open probe is a real call on a primary that has
    ALREADY failed once, so its failure must be CLASSIFIED rather than escape
    raw. A 402 on the probe re-cools the primary and falls through to Site 2.

    The fallback is NOT "healthy" in this branch — it is cooling from its own
    abort, which is why the probe was attempted at all — it is simply the only
    lane left.

    REDs on the pre-#16050 tree, where Site 1 had no ``try/except``: the 402
    escaped to the caller and ``fallback.calls`` stayed 0, stranding a session
    whose primary was demonstrably out of credits on a lane it never tried."""
    primary = _StubAdapter("deepseek-direct").fail_with(_http_error(402))
    fallback = _StubAdapter("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=300)
    _half_open_probe_state(model)

    out = model.complete(system="s", user="u")
    assert out.startswith("openrouter:"), out
    assert primary.calls == 1, "the probe must actually reach the primary"
    assert fallback.calls == 1, "a refused probe must fall through to Site 2"
    assert _primary_in_cooldown("deepseek-direct", 300) is True, (
        "a refused probe must RE-COOL the primary — otherwise every later "
        "call probes the same dead lane again")
    assert any("HTTPError" in e for e in model.errors), model.errors
    assert model.failover_used is True


def test_half_open_probe_fatal_401_raises_without_calling_fallback():
    """#16050 SITE 1: a non-billing FATAL re-raises; the call does not fail over.

    The classifier is ``is_fatal(e) and not is_billing_exhausted(e)``, so this
    branch suppresses EVERYTHING else — billing exhaustion AND the transient
    class (see ``test_half_open_probe_transient_also_falls_through``). A 401 on
    the probe means the primary's credential is wrong — the same bug would be
    the same on the fallback, so the exception re-raises untouched, the fallback
    is never called, and the primary is not re-cooled for a fault that is not a
    provider-load signal."""
    primary = _StubAdapter("deepseek-direct").fail_with(_http_error(401))
    fallback = _StubAdapter("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=300)
    _half_open_probe_state(model)

    with pytest.raises(requests.HTTPError):
        model.complete(system="s", user="u")
    assert primary.calls == 1
    assert fallback.calls == 0, "a 401 must never fail over"
    assert _primary_in_cooldown("deepseek-direct", 300) is False, (
        "a non-billing fatal is not a cooldown-worthy failure")
    assert any("HTTPError" in e for e in model.errors), model.errors


def test_half_open_probe_transient_also_falls_through():
    """#16050 SITE 1's OTHER arm, which the fatal-negative above does not cover:
    the classifier suppresses every non-billing error, not only billing ones.

    A transient on the probe (connection reset, 5xx, 429) must reach the
    fallback too — a maintainer who tightened the gate to billing-only would
    strand the session on a refused primary, which is the very defect Site 1's
    guard removes. REDs on that tightening (``fallback.calls`` stays 0)."""
    primary = _StubAdapter("deepseek-direct").fail_with(
        requests.ConnectionError("reset"))
    fallback = _StubAdapter("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=300)
    _half_open_probe_state(model)

    out = model.complete(system="s", user="u")
    assert out.startswith("openrouter:"), out
    assert primary.calls == 1
    assert fallback.calls == 1, "a transient probe failure must reach Site 2"
    assert _primary_in_cooldown("deepseek-direct", 300) is True


def test_fatal_credential_error_reraises_without_failover():
    """#4960 negative control: a genuinely fatal error — 401, and a 403 with
    NO key-limit signature (wrong credential, or an unreadable body) — must
    still re-raise and must NOT call the fallback. The billing carve-out
    must never widen to the credential class."""
    cases = [
        (401, None),
        (403, OR_BAD_CREDENTIAL_BODY),
        (403, None),                       # body-less 403 — no proof of the class
    ]
    for status, body in cases:
        _reset_failover_cooldown()
        err = _http_error(status) if body is None else _http_error_body(status, body)
        primary = _StubAdapter("deepseek-direct").fail_with(err)
        fallback = _StubAdapter("openrouter")
        model = RoutingModel(primary, fallback, cooldown_s=0)
        with pytest.raises(requests.HTTPError):
            model.complete(system="s", user="u")
        assert primary.calls == 1
        assert fallback.calls == 0, f"fallback must never run on {status}"
        assert model.failover_used is False


def test_fatal_config_4xx_no_failover(monkeypatch):
    """FATAL_CONFIG (400/404/unknown 4xx) → no retry, no failover."""
    for status in (400, 404, 422):
        _reset_failover_cooldown()
        err = requests.HTTPError(f"HTTP {status}")
        err.response = type("R", (), {"status_code": status})()
        primary = _StubAdapter("deepseek-direct").fail_with(err)
        fallback = _StubAdapter("openrouter")
        model = RoutingModel(primary, fallback, cooldown_s=0)
        with pytest.raises(requests.HTTPError):
            model.complete(system="s", user="u")
        assert fallback.calls == 0


def test_no_fallback_transient_reraised(monkeypatch):
    _reset_failover_cooldown()
    primary = _StubAdapter("openrouter").fail_with(requests.Timeout("slow"))
    model = RoutingModel(primary, fallback=None, cooldown_s=0)
    with pytest.raises(requests.Timeout):
        model.complete(system="s", user="u")


def test_sticky_forward_only_after_failover(monkeypatch):
    """D5: after failover, subsequent calls stay on the fallback — no primary
    re-try mid-extraction (no flip-flop)."""
    _reset_failover_cooldown()
    primary = _StubAdapter("deepseek-direct").fail_with(requests.ConnectionError("down"))
    fallback = _StubAdapter("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=0)
    model.complete(system="s", user="u")   # failover
    assert model.route == "openrouter"
    model.complete(system="s", user="u")   # must NOT go back to primary
    model.complete(system="s", user="u")
    assert primary.calls == 1, "primary must never be re-tried after failover"
    assert fallback.calls == 3


def test_cooldown_skips_primary(monkeypatch):
    """A primary in the process-local cooldown window is skipped (fallback
    used directly) — the #1350 flap protection."""
    _reset_failover_cooldown()
    primary = _StubAdapter("deepseek-direct").fail_with(requests.ConnectionError("down"))
    fallback = _StubAdapter("openrouter")
    # Transient failure + failover writes the cooldown note for the primary.
    model = RoutingModel(primary, fallback, cooldown_s=3600)
    model.complete(system="s", user="u")
    assert model.failover_used is True
    assert _primary_in_cooldown("deepseek-direct", 3600) is True
    # A NEW model in the same process skips the dead primary outright.
    fresh = _StubAdapter("deepseek-direct")
    model3 = RoutingModel(fresh, fallback, cooldown_s=3600)
    model3.complete(system="s", user="u")
    assert fresh.calls == 0, "primary in cooldown must be skipped"
    assert model3.route == "openrouter"


def test_cooldown_zero_disables(monkeypatch):
    """cooldown_s=0 disables the flap guard — the primary is always tried."""
    _reset_failover_cooldown()
    primary = _StubAdapter("deepseek-direct").fail_with(requests.ConnectionError("down"))
    fallback = _StubAdapter("openrouter")
    RoutingModel(primary, fallback, cooldown_s=0).complete(system="s", user="u")
    assert _primary_in_cooldown("deepseek-direct", 0) is False
    fresh = _StubAdapter("deepseek-direct")
    model = RoutingModel(fresh, fallback, cooldown_s=0)
    model.complete(system="s", user="u")
    assert fresh.calls == 1


def test_build_extractor_model_returns_routing_model(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    model = build_extractor_model()
    assert isinstance(model, RoutingModel)
    assert model.provider == "deepseek-direct"
    assert model.fallback is not None
    assert model.fallback.provider == "openrouter"


def test_registry_key_normalized_to_real_model_id(monkeypatch):
    """Pilot #1549: the eval CLI passes MODELS registry keys ('deepseek-flash-direct')
    to build_extractor_model; they must normalize to a real API model id or the
    suffix reaches DeepSeek as the model name (HTTP 400 on every S1 call)."""
    # Pilot #1549 (2026-08-25) + #1790: the direct-API flash wire id is the
    # current documented 'deepseek-v4-flash' with thinking explicitly
    # disabled (the legacy non-reasoning alias was retired upstream
    # 2026-07-24 — still served during the transition — but v4-flash
    # reasons by default and collapses to empty output on non-trivial S1
    # prompts otherwise: 1500/1500 reasoning tokens, finish=length, zero
    # content).
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")  # the pilot's direct route
    m = build_extractor_model("deepseek-flash-direct")
    # family-prefixed key → direct route strips → flash id on the wire
    assert m.primary.id == "deepseek-v4-flash"
    m2 = build_extractor_model("deepseek-v4-pro-direct")
    assert m2.primary.id == "deepseek-v4-pro"  # sibling direct entry unchanged
    # v4-pro keys are also family-prefixed: every pool lane gets a valid id
    # (bare ids 404 on the OpenRouter lane → fatal → pool-kill, #1549 class)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    pool = build_extractor_model("deepseek-v4-pro-direct")
    assert {p.provider: p.id for p in pool.providers} == {
        "venice": "deepseek-v4-pro",
        "openrouter": "deepseek/deepseek-v4-pro",
        "deepseek-direct": "deepseek-v4-pro",
    }


def test_default_build_uses_nonreasoning_direct_id(monkeypatch):
    """Pilot #1549 (P1) + #1790: the DEFAULT production path —
    TORTOISE_EXTRACT_MODEL unset → 'deepseek/deepseek-v4-flash' — must not
    collapse. The direct route sends 'deepseek-v4-flash' with thinking
    disabled on the wire (sdk._model_adapter and the eval CLI both land
    here; the legacy alias was retired upstream
    2026-07-24 — still served during the transition, #1790)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    model = build_extractor_model()
    assert model.provider == "deepseek-direct"
    assert model.primary.id == "deepseek-v4-flash"


def test_three_provider_rotation_pool(monkeypatch):
    """Pilot #1549: with a Venice key, build_extractor_model returns the
    RotatingModel pool [deepseek-direct, openrouter, venice]. Each lane gets a
    VALID wire id for its provider: venice serves its documented catalog id,
    openrouter needs the family-prefixed id, the direct lane sends the flash
    id with thinking disabled (#1790 — the legacy alias was
    retired upstream 2026-07-24, still served during the transition)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    m = build_extractor_model("deepseek-flash-direct")
    from tortoise.model_adapters import DeepSeekDirectModel, RotatingModel, VeniceModel
    assert isinstance(m, RotatingModel)
    # Scale-optimized order (pilot #1549 research): venice (1000 RPM backbone)
    # first, openrouter (cheapest lane), deepseek-direct (spare).
    assert [p.provider for p in m.providers] == ["venice", "openrouter", "deepseek-direct"]
    assert {p.provider: p.id for p in m.providers} == {
        "venice": "deepseek-v4-flash",            # documented venice catalog id
        "openrouter": "deepseek/deepseek-v4-flash",  # valid family-prefixed id (#1790)
        "deepseek-direct": "deepseek-v4-flash",      # flash id + thinking disabled (#1790)
    }
    assert isinstance(m.providers[2], DeepSeekDirectModel)
    assert isinstance(m.providers[0], VeniceModel)
    assert m.weights == [0.5, 0.35, 0.15]


def test_rotation_round_robin_and_cooldown(monkeypatch):
    """The pool rotates through providers and cooldowns a failing one."""
    from tortoise.model_adapters import RotatingModel

    class _P:
        def __init__(self, name, fail=False):
            self.provider = name; self.fail = fail; self.last_finish_reason = None  # noqa: E702
            self.calls = 0
        def complete(self, **kw):
            self.calls += 1
            if self.fail:
                raise RuntimeError("boom")
            return f"ok-{self.provider}"
        def close(self): pass

    a, b, c = _P("a"), _P("b"), _P("c")
    pool = RotatingModel([a, b, c], cooldown_s=0)  # weighted rotation
    served = set()
    # 48 rounds, not 12: _pick() is a weighted random draw, so a short
    # sequence can skip a bucket (~2.2% of the time with 12) — the tier-2
    # (b) leg hit it twice. 48 rounds keep the rotation intent while making
    # the all-providers-served assert deterministic (P(miss) ~1e-8).
    for _ in range(48):
        out = pool.complete(system="s", user="u")
        served.add(out)
    assert served == {"ok-a", "ok-b", "ok-c"}  # all providers get served
    # a failing provider is skipped + cooldowned. Epic #1647 (PR #1684
    # CI-fix): _pick() uses random.random() — with [bad, a] the failing
    # provider is only tried ~50% of the time, making the cooldown assert
    # flaky (pre-existing; surfaced by the docker lane). Force the order:
    # give bad the whole weight so it is ALWAYS picked first, fails, and is
    # cooldowned before a answers.
    bad = _P("bad", fail=True)
    # Epic #1647 (PR #1684 CI-fix): _pick() is random-weighted — the old
    # assert depended on bad being tried before a (~50% flaky). Force the
    # first pick to be bad deterministically: patch random to land in bad's
    # half (r<0.5 with the default [0.5,0.5] weights), then restore. bad
    # fails → cooldowned → a answers on the retry (r>=0.5 next).
    import random as _random
    _orig_random = _random.random
    try:
        # deterministic sequence: r<0.5 → bad picked first (fails, cooldown),
        # r>=0.5 → a answers on the retry
        _seq = iter([0.4, 0.9])
        _random.random = lambda: next(_seq)
        p2 = RotatingModel([bad, a], cooldown_s=10)
        assert p2.complete(system="s", user="u") == "ok-a"
    finally:
        _random.random = _orig_random
    assert bad.provider in p2._cooldowns
    # weighting: a 0.8-weighted provider dominates the share
    heavy = _P("heavy")
    p3 = RotatingModel([heavy, a], cooldown_s=0, weights=[0.8, 0.2])
    counts = {"ok-heavy": 0, "ok-a": 0}
    for _ in range(50):
        counts[pool3_out(p3)] += 1
    assert counts["ok-heavy"] > counts["ok-a"]


def pool3_out(pool):
    return pool.complete(system="s", user="u")


# ── RotatingModel 402-billing rotation (#1951) ──────────────────────────────

def _http_error(status: int) -> requests.HTTPError:
    """requests.HTTPError duck-carrying an HTTP status — the classifier's
    ``_http_status`` reads ``response.status_code``."""
    err = requests.HTTPError(f"HTTP {status}")
    err.response = type("R", (), {"status_code": status})()
    return err


# The provider's own exhausted-key-budget 403 body (#4860): OpenRouter reports
# a spent monthly key limit as 403, NOT the 402 its credits-out case uses.
OR_KEY_LIMIT_BODY = ('{"error":{"message":"Key limit exceeded (monthly '
                     'limit). Add more credits at https://openrouter.ai/settings/keys",'
                     '"code":403}}')
# A WRONG credential (also 403/401) carries no limit signature — must stay
# fatal, or rotation would retry the same bad key on every leg.
OR_BAD_CREDENTIAL_BODY = '{"error":{"message":"No auth credentials found","code":403}}'


def _http_error_body(status: int, body: str) -> requests.HTTPError:
    """A REAL ``requests.Response`` raised through ``raise_for_status()``.

    Built this way on purpose: it proves the response BODY reaches the
    classifier the same way production delivers it (``err.response.text``),
    rather than via a hand-set attribute a test could fabricate (#4860
    requirement 2 — the body must actually be readable)."""
    resp = requests.Response()
    resp.status_code = status
    resp.encoding = "utf-8"
    resp._content = body.encode("utf-8")
    resp.url = "https://openrouter.ai/api/v1/chat/completions"
    resp.request = requests.Request("POST", resp.url).prepare()
    try:
        resp.raise_for_status()
    except requests.HTTPError as err:
        return err
    raise AssertionError("raise_for_status did not raise")


# ── #4860: exhausted provider KEY (403 + limit body) rotates; rest fatal ────

def test_403_key_limit_body_is_billing_exhausted_not_credential_failure():
    """The body, not the status, is the discriminator: OpenRouter's exhausted
    key budget arrives as 403 with a limit body and must be treated as the
    provider-specific rotation class; a signature-less 403 is a credential
    failure and must NOT be."""
    from tortoise.model_adapters import is_billing_exhausted, is_fatal

    limit = _http_error_body(403, OR_KEY_LIMIT_BODY)
    assert is_billing_exhausted(limit) is True
    assert is_fatal(limit) is True          # taxonomy unchanged: still FATAL
    bad = _http_error_body(403, OR_BAD_CREDENTIAL_BODY)
    assert is_billing_exhausted(bad) is False
    assert is_fatal(bad) is True
    # a body-less 403 (the existing stub shape) stays a credential failure
    assert is_billing_exhausted(_http_error(403)) is False


def test_401_with_key_limit_like_body_stays_fatal():
    """The carve-out is STATUS-scoped: 401 is a credential failure even if a
    mislabelled body mentions a limit — rotating a bad credential would mask
    the bug on every leg."""
    from tortoise.model_adapters import is_billing_exhausted, is_fatal

    err = _http_error_body(401, OR_KEY_LIMIT_BODY)
    assert is_billing_exhausted(err) is False
    assert is_fatal(err) is True


def test_billing_exhausted_402_unchanged():
    """402 (Payment Required) rotates exactly as today (#1951)."""
    from tortoise.model_adapters import is_billing_exhausted

    assert is_billing_exhausted(_http_error(402)) is True
    assert is_billing_exhausted(_http_error_body(402, "")) is True


def _rotating_rng(monkeypatch, values):
    """Deterministically force ``RotatingModel._pick`` outcomes: patch
    ``random.random`` with a CYCLIC sequence so under-consumption (a pick
    that lands on a cooldowned provider → ``continue``, or an extra retry
    iteration) never raises ``StopIteration`` — a broken test then fails
    with a descriptive assertion, not a raw traceback. Restored by the
    caller's ``finally`` (the patched value is returned for that)."""
    import itertools
    import random as _random

    _orig = _random.random
    _cycle = itertools.cycle(values)
    monkeypatch.setattr(_random, "random", lambda: next(_cycle))
    return _orig


class _RotatingStub:
    """RotatingModel adapter stub: raises a scripted HTTP error for the
    first ``fails`` calls, then returns ``ok-<provider>`` (mirrors
    _StubAdapter's counter + scripted-exc shape). ``body`` attaches a REAL
    response body to the raised HTTP error (#4860)."""
    def __init__(self, provider: str, fail_status: int | None = None,
                 fails: int = 1, body: str | None = None):
        self.provider = provider
        self.fail_status = fail_status
        self.fails = fails
        self.body = body
        self.calls = 0
        self.last_finish_reason = None

    def complete(self, *, system, user, max_tokens: int | None = None):
        self.calls += 1
        if self.fail_status is not None and self.calls <= self.fails:
            if self.body is not None:
                raise _http_error_body(self.fail_status, self.body)
            raise _http_error(self.fail_status)
        return f"ok-{self.provider}"


def test_rotation_on_403_key_limit_cooldowns_and_uses_alternative(monkeypatch):
    """#4860 target: a 403 carrying the provider's key-limit body is cooldowned
    and rotation continues on the alternative — the exact bug where an
    exhausted OpenRouter leg 403'd and the chain never rotated. FAILS on the
    pre-fix code (403 was unconditionally fatal)."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    a = _RotatingStub("a", fail_status=403, body=OR_KEY_LIMIT_BODY)
    b = _RotatingStub("b")
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])  # A picked first → B answers
    try:
        pool = RotatingModel([a, b], cooldown_s=300)
        out = pool.complete(system="s", user="u")
    finally:
        _random.random = _orig
    assert out == "ok-b"
    assert a.calls == 1, "403ing provider must not be retried in cooldown"
    assert b.calls == 1
    assert "a" in pool._cooldowns, "403 key-limit must cooldown that provider"
    assert pool.route == "b"
    assert pool.errors and "HTTPError" in pool.errors[0]


def test_403_without_key_limit_signature_stays_fatal_no_rotation(monkeypatch):
    """#4860 owner constraint: a 403 whose body is a WRONG-CREDENTIAL report
    (no limit signature) must re-raise immediately — no rotation, no cooldown.
    Blanket-treating every 403 as rotatable would retry the same bad key on
    every leg and mask the real cause."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    _orig = _rotating_rng(monkeypatch, [0.1])
    try:
        for body in (None, "", OR_BAD_CREDENTIAL_BODY):
            a = _RotatingStub("a", fail_status=403, body=body)
            b = _RotatingStub("b")
            pool = RotatingModel([a, b], cooldown_s=300)
            with pytest.raises(requests.HTTPError):
                pool.complete(system="s", user="u")
            assert b.calls == 0, f"no rotation on a signature-less 403 ({body!r})"
            assert not pool._cooldowns, f"no cooldown on a signature-less 403 ({body!r})"
    finally:
        _random.random = _orig


def test_rotation_on_402_billing_cooldowns_and_uses_alternative(monkeypatch):
    """#1951 target 1: HTTP 402 (billing exhausted) on provider A → cooldown
    A and rotate to B; B's success is returned — the run continues, not
    dead. A is never re-tried while in its cooldown window."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    a = _RotatingStub("a", fail_status=402)
    b = _RotatingStub("b")
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])  # A picked first → B answers
    try:
        pool = RotatingModel([a, b], cooldown_s=300)
        out = pool.complete(system="s", user="u")
    finally:
        _random.random = _orig
    assert out == "ok-b"
    assert a.calls == 1, "402ing provider must not be retried in cooldown"
    assert b.calls == 1
    assert "a" in pool._cooldowns, "402 must cooldown that provider"
    assert pool.route == "b"
    assert pool.errors and "HTTPError" in pool.errors[0]


@pytest.mark.timeout(10)  # an unbounded-loop regression must fail fast, not hang CI
def test_402_cooldown_skips_provider_on_next_call(monkeypatch):
    """#1951: the cooldown written by a 402 is respected on a SUBSEQUENT
    call — the second call's first pick lands on A again (still inside the
    300s window) and the cooldown-skip branch fires: A is skipped outright
    and B keeps serving. Deleting the skip branch makes ``a.calls`` 2."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    a = _RotatingStub("a", fail_status=402)
    b = _RotatingStub("b")
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])  # picks: A(402)→B, then A(skip)→B
    try:
        pool = RotatingModel([a, b], cooldown_s=300)
        assert pool.complete(system="s", user="u") == "ok-b"   # A 402s → B
        assert pool.complete(system="s", user="u") == "ok-b"   # A in cooldown → B
    finally:
        _random.random = _orig
    assert a.calls == 1, "A must never be re-tried inside its 402 cooldown"
    assert b.calls == 2


def test_auth_and_config_4xx_still_fatal_no_rotation(monkeypatch):
    """#1951, narrowed by #4860: a SIGNATURE-LESS 401/403 (credentials) and
    config 4xx (400/404/422, request-shape bugs) stay fatal — re-raise
    immediately; the alternative provider is NEVER tried and no cooldown is
    written (rotation would retry the same bug on every lane). This stub
    sends a BODY-LESS 403, which carries no key-limit signature, so it stays
    fatal. A 403 whose body carries a provider key-limit signature IS
    rotation-eligible (#4860) — see
    ``test_rotation_on_403_key_limit_cooldowns_and_uses_alternative``; 402
    stays rotation-eligible per #1951."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    for status in (400, 401, 403, 404, 422):
        a = _RotatingStub("a", fail_status=status)
        b = _RotatingStub("b")
        _orig = _rotating_rng(monkeypatch, [0.1])  # A always picked first
        try:
            pool = RotatingModel([a, b], cooldown_s=300)
            with pytest.raises(requests.HTTPError):
                pool.complete(system="s", user="u")
        finally:
            _random.random = _orig
        assert b.calls == 0, f"no rotation on {status}"
        assert not pool._cooldowns, f"no cooldown written on {status}"


@pytest.mark.timeout(10)  # an unbounded-loop regression must fail fast, not hang CI
def test_402_single_provider_raises_loud(monkeypatch):
    """#1951 target 3: a 402 with NO alternative provider fails loudly —
    immediate raise, no cooldown written, no infinite rotation loop. The
    SECOND call must re-raise the HTTPError (the provider is tried again
    after the fail-fast), NOT the all-in-cooldown RuntimeError — pins the
    ``n == 1`` early raise (deleting the guard turns call 2 into
    ``RuntimeError`` and writes a cooldown on call 1)."""
    from tortoise.model_adapters import RotatingModel

    a = _RotatingStub("a", fail_status=402, fails=10)  # keeps 402ing across calls
    pool = RotatingModel([a], cooldown_s=300)
    with pytest.raises(requests.HTTPError):
        pool.complete(system="s", user="u")
    assert a.calls == 1, "single provider: one attempt, then raise — no retry loop"
    assert not pool._cooldowns, "fail-fast: no cooldown written on the immediate raise"
    with pytest.raises(requests.HTTPError):
        pool.complete(system="s", user="u")
    assert a.calls == 2, "a fresh call re-attempts the single provider (no stale cooldown)"


@pytest.mark.timeout(10)  # an unbounded-loop regression must fail fast, not hang CI
def test_402_all_providers_dead_raises_bounded(monkeypatch):
    """#1951 no-infinite-loop bound, n≥2: BOTH providers 402 → the bounded
    n*3 rotation budget cooldowns each once, and the #4992 reachability pass
    finds both already cooldowned and adds no calls, so the last 402 is
    re-raised loudly. Total real attempts = 2 (≤ the 4n = 8 ceiling) — no
    retry storm, no hang. A SECOND call with both lanes still cooldowned raises
    the all-in-cooldown RuntimeError (bounded, no hang) — the
    retry-continuity contract."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    a = _RotatingStub("a", fail_status=402)
    b = _RotatingStub("b", fail_status=402)
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])  # A(402)→B(402)→skips…
    try:
        pool = RotatingModel([a, b], cooldown_s=300)
        with pytest.raises(requests.HTTPError):
            pool.complete(system="s", user="u")
        with pytest.raises(RuntimeError, match="all 2 providers in cooldown"):
            pool.complete(system="s", user="u")
    finally:
        _random.random = _orig
    assert a.calls == 1, "each provider 402s at most once per call"
    assert b.calls == 1


def test_fatal_after_billing_rotation_preserves_cooldown(monkeypatch):
    """#1951 ordering invariant: once a 402 has cooldowned A and rotation
    lands on B, a FATAL error on B re-raises immediately — the fatal raise
    happens BEFORE any cooldown write, so B is not cooldowned, A's earlier
    cooldown is preserved, and only A's 402 is recorded (B's fatal adds no
    error entry). A regression that moved the cooldown write above the
    fatal check fails this."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    a = _RotatingStub("a", fail_status=402)
    b = _RotatingStub("b", fail_status=401)
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])  # A(402→cooldown), then B(401→fatal)
    try:
        pool = RotatingModel([a, b], cooldown_s=300)
        with pytest.raises(requests.HTTPError):
            pool.complete(system="s", user="u")
    finally:
        _random.random = _orig
    assert a.calls == 1 and b.calls == 1
    assert "a" in pool._cooldowns, "A's 402 cooldown survives the fatal raise"
    assert "b" not in pool._cooldowns, "fatal on B must not write a cooldown"
    assert len(pool.errors) == 1, "only A's 402 is recorded — fatal adds no entry"
    assert "a" in pool.errors[0]


def test_build_extractor_pool_survives_provider_402(monkeypatch):
    """#1951 integration: the production 3-provider pool (venice/openrouter/
    deepseek-direct) survives a 402 on one lane — the 402ing lane is
    cooldowned, a healthy lane answers, and the call RETURNS content. A
    SECOND call in the same run keeps serving the healthy lane (venice
    still in cooldown, never re-tried) — the run survives a mid-run 402.
    The pre-fix policy raised on the first 402 and killed the extraction
    run (reval3: 33/50 questions lost to fatal_402_billing)."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    venice_calls: list[str] = []

    class _Resp:
        def __init__(self, url):
            self._url = url

        def raise_for_status(self):
            if "venice" in self._url:
                venice_calls.append(self._url)
                raise _http_error(402)

        def json(self):
            return {"choices": [{"message": {"content": "ok-rotated"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    def _fake_post(session, url, *args, **kwargs):
        return _Resp(url)

    monkeypatch.setattr(requests.sessions.Session, "post", _fake_post)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    pool = build_extractor_model("deepseek-flash-direct")
    assert isinstance(pool, RotatingModel)
    assert [p.provider for p in pool.providers] == [
        "venice", "openrouter", "deepseek-direct"]
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])
    try:
        # venice (weight 0.5) picked first → 402 → cooldown; the retry lands
        # on deepseek-direct (weights 0.5/0.35/0.15, r=0.9 → lane 2). The
        # second call's first pick is venice again → cooldown-skip → the
        # healthy lane answers: same-run continuity through the real pool.
        out1 = pool.complete(system="s", user="u")
        out2 = pool.complete(system="s", user="u")
    finally:
        _random.random = _orig
    assert out1 == out2 == "ok-rotated"
    assert "venice" in pool._cooldowns
    assert pool.route == "deepseek-direct"
    assert len(venice_calls) == 1, "venice 402s once, then stays cooldowned"
    assert [p.provider for p in pool.providers] == [
        "venice", "openrouter", "deepseek-direct"]  # pool membership unchanged


def test_build_extractor_pool_fails_over_on_403_key_limit(monkeypatch):
    """#4860 integration: the PRODUCTION 3-provider pool falls through to the
    next configured leg when the OpenRouter leg answers 403 with its
    exhausted-key-budget body. The error is a REAL ``requests.Response``
    raised through ``raise_for_status()`` — the body reaches the classifier
    exactly as production delivers it, so this is not a synthetic-attr test.
    Pre-fix, the first 403 was fatal and the panel died on the exhausted leg.
    Both calls return the healthy leg's content (same-run continuity; the
    403ing lane is cooldowned and never re-tried)."""
    import random as _random

    from tortoise.model_adapters import RotatingModel

    or_calls: list[str] = []

    def _resp(url, body=None):
        r = requests.Response()
        r.url = url
        r.encoding = "utf-8"
        if body is not None:
            r.status_code = 403
            r._content = body.encode("utf-8")
        else:
            r.status_code = 200
            r._content = json.dumps({
                "choices": [{"message": {"content": "ok-rotated"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }).encode("utf-8")
        r.request = requests.Request("POST", url).prepare()
        return r

    def _fake_post(session, url, *args, **kwargs):
        if "openrouter.ai" in url:
            or_calls.append(url)
            return _resp(url, body=OR_KEY_LIMIT_BODY)
        return _resp(url)

    monkeypatch.setattr(requests.sessions.Session, "post", _fake_post)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    pool = build_extractor_model("deepseek-flash-direct")
    assert isinstance(pool, RotatingModel)
    assert [p.provider for p in pool.providers] == [
        "venice", "openrouter", "deepseek-direct"]
    # force: openrouter first (r=0.6 → lane 1), then venice (r=0.1 → lane 0)
    _orig = _rotating_rng(monkeypatch, [0.6, 0.1])
    try:
        out1 = pool.complete(system="s", user="u")
        out2 = pool.complete(system="s", user="u")
    finally:
        _random.random = _orig
    assert out1 == out2 == "ok-rotated"
    assert "openrouter" in pool._cooldowns
    assert pool.route == "venice"
    assert len(or_calls) == 1, "openrouter 403s once, then stays cooldowned"
    assert [p.provider for p in pool.providers] == [
        "venice", "openrouter", "deepseek-direct"]  # membership unchanged


# ── #1987 Task 3: json_mode structural pin + build_reader_model ────────────

def _body_capture(monkeypatch):
    """Monkeypatch requests.post; returns (log, fake_post) capturing request
    bodies so tests can assert on response_format presence."""
    log = []

    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [{"message": {"content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            }

    def _fake_post(self_or_url, *args, **kwargs):
        if args:  # noqa: SIM108
            url = args[0]
        else:
            url = self_or_url
        log.append((url, kwargs.get("json", {})))
        return _FakeResp()

    monkeypatch.setattr(requests.sessions.Session, "post", _fake_post)
    return log


_JSON_PROMPT = "Return a JSON object with the schedule."


def test_json_mode_pin_ask_lane_never_sends_response_format(monkeypatch):
    """(a) ask-lane model (json_mode=False) + prompt containing 'json' +
    TORTOISE_JSON_MODE=1 → NO response_format — the structural pin beats the
    content heuristic (the hazard class: retrieved memory mentioning 'json')."""
    monkeypatch.setenv("TORTOISE_JSON_MODE", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    log = _body_capture(monkeypatch)
    from tortoise.model_adapters import build_reader_model
    model = build_reader_model()
    model.complete(system=_JSON_PROMPT, user="memory mentions json parsing")
    bodies = [b for _, b in log]
    assert bodies, "a call must have been made"
    assert all("response_format" not in b for b in bodies)


def test_json_mode_pin_extraction_lane_unchanged(monkeypatch):
    """(b) extraction-lane model (default None) + same prompt →
    response_format present (default behavior unchanged)."""
    monkeypatch.setenv("TORTOISE_JSON_MODE", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    log = _body_capture(monkeypatch)
    model = build_extractor_model()
    model.complete(system=_JSON_PROMPT, user="extract JSON")
    bodies = [b for _, b in log]
    assert bodies
    assert any("response_format" in b for b in bodies)


def test_json_mode_true_always_sends(monkeypatch):
    """(c) json_mode=True → always sends when the prompt requests JSON
    (even with TORTOISE_JSON_MODE unset→default 1)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    log = _body_capture(monkeypatch)
    from tortoise.model_adapters import build_extractor_model
    model = build_extractor_model(json_mode=True)
    model.complete(system=_JSON_PROMPT, user="x")
    bodies = [b for _, b in log]
    assert bodies and all("response_format" in b for b in bodies)


def test_build_reader_model_resolves_env_and_reports_spec(monkeypatch):
    """(d) build_reader_model(model_id=None) resolves TORTOISE_ASK_MODEL
    (fallback deepseek/deepseek-v4-flash) and RoutingModel.model reports the
    resolved spec id."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    from tortoise.model_adapters import RoutingModel, build_reader_model
    # env override — the RESOLVED SPEC post-normalization is the bare wire
    # id on the direct lane (deepseek-direct primary when both keys set and
    # TORTOISE_EXTRACTOR_PROVIDER unset): ``model`` reports the serving
    # lane's wire id, NOT the family-prefixed input.
    monkeypatch.setenv("TORTOISE_ASK_MODEL", "deepseek/deepseek-v4-pro")
    m = build_reader_model()
    assert isinstance(m, RoutingModel)
    assert m.primary.id == "deepseek-v4-pro"  # direct lane bare wire id
    assert m.model == "deepseek-v4-pro"
    # fallback default
    monkeypatch.delenv("TORTOISE_ASK_MODEL")
    m2 = build_reader_model()
    assert m2.primary.id == "deepseek-v4-flash"
    assert m2.model == "deepseek-v4-flash"


# ── #2069: provider-capability ask-lane routing ────────────────────────────


def test_reader_pool_deepseek_spec_deepseek_primary(monkeypatch):
    """(#2069) A deepseek-family spec (default lane) keeps the
    deepseek-direct primary with both keys — the (b) smoke regression pin."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    from tortoise.model_adapters import RoutingModel, build_reader_model
    m = build_reader_model()
    assert isinstance(m, RoutingModel)
    assert m.primary.provider == "deepseek-direct"
    assert m.fallback is not None and m.fallback.provider == "openrouter"
    assert m.model == "deepseek-v4-flash"


def test_reader_pool_qwen_spec_openrouter_only(monkeypatch):
    """(#2069) A qwen-family spec builds an OpenRouter-ONLY pool — the
    deepseek-direct adapter is structurally absent (a deepseek-direct 400
    on the qwen spec becomes impossible), even with DEEPSEEK_API_KEY set."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    from tortoise.model_adapters import RoutingModel, build_reader_model
    m = build_reader_model("qwen/qwen3.8-max")
    assert isinstance(m, RoutingModel)
    assert m.primary.provider == "openrouter"
    assert m.fallback is None  # openrouter is the ONLY servable provider
    assert m.primary.id == "qwen/qwen3.8-max"
    assert m.model == "qwen/qwen3.8-max"


def test_reader_bare_qwen_registry_key_normalizes_to_openrouter(monkeypatch):
    """(#2069) A bare ``qwen3.8-max`` MODELS key (passed through unmapped by
    ``_REGISTRY_KEY_TO_ID``) normalizes via ``_ASK_MODELS_KEY_SPECS`` to
    ``qwen/qwen3.8-max`` BEFORE the family parse — the pool is
    OpenRouter-only, NEVER deepseek-direct."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    from tortoise.model_adapters import RoutingModel, build_reader_model
    m = build_reader_model("qwen3.8-max")
    assert isinstance(m, RoutingModel)
    assert m.primary.provider == "openrouter"
    assert m.fallback is None
    assert m.primary.id == "qwen/qwen3.8-max"
    assert m.model == "qwen/qwen3.8-max"


def test_reader_bare_upstage_and_anthropic_keys_normalize(monkeypatch):
    """(#2069) The other bare non-deepseek MODELS keys normalize to their
    family-prefixed specs (OpenRouter-only pools)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    from tortoise.model_adapters import RoutingModel, build_reader_model
    for bare, prefixed in [("solar-pro4", "upstage/solar-pro4"),
                           ("claude-opus-5", "anthropic/claude-opus-5")]:
        m = build_reader_model(bare)
        assert isinstance(m, RoutingModel)
        assert m.primary.provider == "openrouter"
        assert m.primary.id == prefixed
        assert m.model == prefixed


def test_reader_unknown_bare_non_deepseek_key_fails_loud(monkeypatch):
    """(#2069) A bare non-deepseek id absent from ``_ASK_MODELS_KEY_SPECS``
    fails LOUD naming the family-prefixed form — never silently routed to
    deepseek-direct."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    from tortoise.model_adapters import build_reader_model
    with pytest.raises(ValueError, match="family-prefixed form"):
        build_reader_model("some-fancy-model")


def test_reader_unknown_family_prefix_fails_loud(monkeypatch):
    """(#2069) An unknown family prefix (a typo'd family, a future family
    not yet mapped) → ValueError naming the family — NEVER "→ all" (it
    must not fall through to deepseek-direct and re-introduce the defect)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    from tortoise.model_adapters import build_reader_model
    with pytest.raises(ValueError, match="unknown model family 'mistral'"):
        build_reader_model("mistral/mistral-large")


def test_reader_colon_form_rejected(monkeypatch):
    """(#2069) The eval lane's ``provider:model`` colon form (the documented
    ``TORTOISE_LME_READER_MODEL`` value) is REJECTED on the ask lane with a
    ValueError pointing at the family-prefixed form — it must not fall into
    unknown-prefix handling (openrouter:qwen → deepseek 400 → 502)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    from tortoise.model_adapters import build_reader_model
    with pytest.raises(ValueError, match=r"family-prefixed.*product form"):
        build_reader_model("openrouter:qwen/qwen3.8-max")


def test_reader_registry_deepseek_key_backcompat(monkeypatch):
    """(#2069) ``deepseek-flash-direct`` (the eval harness registry key)
    normalizes to the deepseek family — back-compat preserved."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    from tortoise.model_adapters import RoutingModel, build_reader_model
    m = build_reader_model("deepseek-flash-direct")
    assert isinstance(m, RoutingModel)
    assert m.primary.provider == "deepseek-direct"
    assert m.primary.id == "deepseek-v4-flash"


def test_reader_empty_intersection_fails_loud_naming_key(monkeypatch):
    """(#2069) A qwen spec with NO OPENROUTER_API_KEY in auto mode →
    build-time ValueError naming the missing key (fail-fast, NOT a silent
    misbuild that 401s at call time)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")  # wrong key present
    from tortoise.model_adapters import build_reader_model
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        build_reader_model("qwen/qwen3.8-max")
    # bare qwen registry key takes the same path
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        build_reader_model("qwen3.8-max")


def test_reader_auto_no_keys_deepseek_lenient_openrouter(monkeypatch):
    """(#2069) The deepseek family preserves the extraction lane's lenient
    no-key default — a single OpenRouter adapter (no-key ask behavior
    unchanged)."""
    from tortoise.model_adapters import RoutingModel, build_reader_model
    m = build_reader_model()
    assert isinstance(m, RoutingModel)
    assert m.primary.provider == "openrouter"
    assert m.fallback is None
    assert m.primary.id == "deepseek/deepseek-v4-flash"


def test_ask_provider_openrouter_forces_deepseek_spec(monkeypatch):
    """(#2069) ``TORTOISE_ASK_PROVIDER=openrouter`` forces the OpenRouter
    primary even for deepseek-family specs."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("TORTOISE_ASK_PROVIDER", "openrouter")
    from tortoise.model_adapters import RoutingModel, build_reader_model
    m = build_reader_model()
    assert isinstance(m, RoutingModel)
    assert m.primary.provider == "openrouter"
    assert m.fallback is not None and m.fallback.provider == "deepseek-direct"
    assert m.primary.id == "deepseek/deepseek-v4-flash"


def test_ask_provider_explicit_without_key_fails_closed(monkeypatch):
    """(#2069) Explicit TORTOISE_ASK_PROVIDER whose key is absent →
    ValueError naming the key (fail-closed, mirror
    resolve_extractor_provider)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("TORTOISE_ASK_PROVIDER", "openrouter")
    from tortoise.model_adapters import build_reader_model
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        build_reader_model()


def test_ask_provider_invalid_value_lists_valid(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("TORTOISE_ASK_PROVIDER", "anthropic")
    from tortoise.model_adapters import build_reader_model
    with pytest.raises(ValueError, match="auto \\| deepseek-direct \\| openrouter \\| venice"):
        build_reader_model()


def test_ask_provider_capability_mismatch_fails_loud(monkeypatch):
    """(#2069) Explicit ``TORTOISE_ASK_PROVIDER=venice`` with a qwen spec —
    venice cannot serve the qwen family → empty-intersection ValueError
    (never a silent pool build)."""
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("TORTOISE_ASK_PROVIDER", "venice")
    from tortoise.model_adapters import build_reader_model
    with pytest.raises(ValueError, match=r"cannot serve 'qwen/qwen3.8-max'"):
        build_reader_model("qwen/qwen3.8-max")


def test_reader_qwen_request_hits_openrouter_wire(monkeypatch):
    """(#2069 real-factory fake-transport) TORTOISE_ASK_MODEL=qwen/
    qwen3.8-max → the request hits the OpenRouter base_url with
    ``model: qwen/qwen3.8-max``; exactly ONE complete(); the response
    ``model/provider/route`` report the openrouter lane."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("TORTOISE_ASK_MODEL", "qwen/qwen3.8-max")
    log = _body_capture(monkeypatch)
    from tortoise.model_adapters import RoutingModel, build_reader_model
    m = build_reader_model()
    assert isinstance(m, RoutingModel)
    out = m.complete(system="s", user="u")
    assert out == "ok"
    assert len(log) == 1  # exactly one complete() — no dead primary call
    url, body = log[0]
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert body["model"] == "qwen/qwen3.8-max"
    assert "response_format" not in body  # json_mode=False structural pin
    assert m.provider == "openrouter"
    assert m.route == "openrouter"
    assert m.model == "qwen/qwen3.8-max"


def test_extractor_lane_unchanged(monkeypatch):
    """(#2069) build_extractor_model is byte-identical: default path keeps
    the deepseek-direct primary with both keys; no-keys still degrades to a
    single OpenRouter adapter."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    from tortoise.model_adapters import RoutingModel, build_extractor_model
    m = build_extractor_model()
    assert isinstance(m, RoutingModel)
    assert m.primary.provider == "deepseek-direct"
    assert m.fallback is not None and m.fallback.provider == "openrouter"
    # no keys → lenient single OpenRouter adapter (unchanged D3 default)
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    m2 = build_extractor_model()
    assert m2.primary.provider == "openrouter"
    assert m2.fallback is None


class _TokensAdapter(_StubAdapter):
    """Stub adapter carrying the per-call usage + id attributes the wrapper
    forwards (mirrors the real adapters' complete()-written fields)."""

    def __init__(self, provider: str, wire_id: str):
        super().__init__(provider)
        self.id = wire_id
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0

    def complete(self, *, system, user, max_tokens: int | None = None):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        self.last_prompt_tokens = self.calls * 10
        self.last_completion_tokens = self.calls * 2
        return f"{self.provider}:ok"


def test_wrapper_forwards_usage_and_model(monkeypatch):
    """(e) BOTH RoutingModel and RotatingModel surface the serving adapter's
    per-call last_completion_tokens/last_prompt_tokens via forwards and
    model reports the RESOLVED SPEC id (not a raw serving-adapter identity)."""
    from tortoise.model_adapters import RotatingModel, RoutingModel
    # RoutingModel
    primary = _TokensAdapter("deepseek-direct", "deepseek-v4-flash")
    fallback = _TokensAdapter("openrouter", "deepseek/deepseek-v4-flash")
    m = RoutingModel(primary, fallback)
    m.complete(system="s", user="u")
    assert m.last_prompt_tokens == 10
    assert m.last_completion_tokens == 2
    assert m.model == "deepseek-v4-flash"
    m.complete(system="s", user="u")
    assert m.last_prompt_tokens == 20
    assert m.last_completion_tokens == 4
    # RotatingModel — fresh adapters with DISTINCT per-call token values so
    # the forward is assertable regardless of which lane the weighted
    # round-robin picks.
    rp = _TokensAdapter("deepseek-direct", "deepseek-v4-flash")
    rp.last_prompt_tokens = 0
    rf = _TokensAdapter("openrouter", "deepseek/deepseek-v4-flash")
    rf.last_prompt_tokens = 0
    r = RotatingModel([rp, rf])
    r.complete(system="s", user="u")
    assert r.last_prompt_tokens == 10 and r.last_completion_tokens == 2
    assert r.model in ("deepseek-v4-flash", "deepseek/deepseek-v4-flash")
    # the forward matches the serving lane's id (the resolved spec)
    serving = rp if rp.calls else rf
    assert r.model == serving.id


def _http_err(status: int):
    err = requests.HTTPError(f"HTTP {status}")
    err.response = type("R", (), {"status_code": status})()
    return err


def test_failover_policy_pin(monkeypatch):
    """(f) The whole failover policy in one place, post-#16050:

    * 402 on RoutingModel WITH a fallback → FAILS OVER (owner ruling
      2026-12-12; ⛔ OVERRIDES #1987/#1509/#4960);
    * 402 on RoutingModel with ``fallback=None`` → re-raised (nowhere to go:
      fail loud, mirrors the rotation pool's n==1 guard);
    * 403 + key-limit body on RoutingModel → FAILS OVER (the #4960/#4860
      carve-out, unchanged);
    * 402 on RotatingModel with >=2 providers → rotates (#1951);
    * 429 on RoutingModel WITH a fallback → FAILS OVER (transient);
    * 429 without fallback → re-raised."""
    from tortoise.model_adapters import RotatingModel, RoutingModel
    _reset_failover_cooldown()
    # 402 + a fallback → fail over (#16050)
    p402 = _StubAdapter("deepseek-direct").fail_with(_http_err(402))
    fb402 = _StubAdapter("openrouter")
    m402 = RoutingModel(p402, fb402, cooldown_s=0)
    assert m402.complete(system="s", user="u").startswith("openrouter:")
    assert fb402.calls == 1, "a 402 must fail over (#16050)"
    # 402 with NO fallback → re-raised (nothing to continue on)
    p402n = _StubAdapter("deepseek-direct").fail_with(_http_err(402))
    m402n = RoutingModel(p402n, None, cooldown_s=0)
    with pytest.raises(requests.HTTPError):
        m402n.complete(system="s", user="u")
    # 403 + key-limit body → failover (the #4960/#4860 carve-out)
    p403 = _StubAdapter("deepseek-direct").fail_with(
        _http_error_body(403, OR_KEY_LIMIT_BODY))
    fb403 = _StubAdapter("openrouter")
    m403 = RoutingModel(p403, fb403, cooldown_s=0)
    assert m403.complete(system="s", user="u").startswith("openrouter:")
    assert fb403.calls == 1, "key-limit 403 must fail over (#4960)"
    assert m403.failover_used is True
    # 402 on RotatingModel n>=2 rotates: the forced RNG picks venice first
    # (its 402 is consumed exactly once), cooldown 60s skips it on the retry
    # so the fallback answers deterministically.
    p1 = _StubAdapter("venice").fail_with(_http_err(402))
    p2 = _StubAdapter("openrouter")
    rm = RotatingModel([p1, p2], cooldown_s=60)
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])  # venice → openrouter
    try:
        assert rm.complete(system="s", user="u") == "openrouter:s:u"
    finally:
        _orig = _rotating_rng(monkeypatch, [])
        import random as _r
        _r.random = _orig
    assert p1.provider in rm._cooldowns
    assert rm.route == "openrouter"
    # 429 with fallback → failover
    p3 = _StubAdapter("deepseek-direct").fail_with(_http_err(429))
    m2 = RoutingModel(p3, _StubAdapter("openrouter"), cooldown_s=0)
    out = m2.complete(system="s", user="u")
    assert out.startswith("openrouter:")
    assert m2.route == "openrouter"
    # 429 without fallback → re-raised (surfaces as a reader failure → 502)
    p4 = _StubAdapter("openrouter").fail_with(_http_err(429))
    m3 = RoutingModel(p4, None, cooldown_s=0)
    with pytest.raises(requests.HTTPError):
        m3.complete(system="s", user="u")


def test_concurrent_rotation_state(monkeypatch):
    """(g) N threads calling complete() on a shared RotatingModel where the
    first K calls to one provider raise 402 → every call succeeds, the 402
    count is exactly K, and no call is lost (rotation handles the race)."""
    import threading

    from tortoise.model_adapters import RotatingModel

    class _BillingOnce(_TokensAdapter):
        def __init__(self, provider: str, wire_id: str, k: int):
            super().__init__(provider, wire_id)
            self.remaining = k
            self._lock = threading.Lock()

        def complete(self, *, system, user, max_tokens: int | None = None):
            with self._lock:
                if self.remaining > 0:
                    self.remaining -= 1
                    raise _http_err(402)
            self.calls += 1
            return "ok"

    p1 = _BillingOnce("venice", "deepseek-v4-flash", k=3)
    p2 = _TokensAdapter("openrouter", "deepseek/deepseek-v4-flash")
    rm = RotatingModel([p1, p2], cooldown_s=0)
    barrier = threading.Barrier(6)
    results: list[str] = []

    def _worker():
        barrier.wait()
        try:
            results.append(rm.complete(system="s", user="u"))
        except Exception as e:
            results.append(f"ERR:{e}")

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 6
    assert all(r == "ok" or r.endswith(":ok") for r in results), results
    # the 3 scripted 402s were consumed exactly once each (no skipped or
    # repeated provider state) and every thread got an answer
    assert p1.calls + p2.calls == 6, (p1.calls, p2.calls)


def test_rotation_recovery(monkeypatch):
    """(h) rotation-recovery: a provider fails → rotates → the NEXT ask
    succeeds (eventually on the primary again when it recovers)."""
    from tortoise.model_adapters import RotatingModel

    class _FailingOnce(_TokensAdapter):
        def __init__(self, provider: str, wire_id: str):
            super().__init__(provider, wire_id)
            self.failed = False

        def complete(self, *, system, user, max_tokens: int | None = None):
            if not self.failed:
                self.failed = True
                raise _http_err(402)
            return super().complete(system=system, user=user)

    p1 = _FailingOnce("venice", "deepseek-v4-flash")
    p2 = _TokensAdapter("openrouter", "deepseek/deepseek-v4-flash")
    rm = RotatingModel([p1, p2], cooldown_s=60)
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])
    try:
        out1 = rm.complete(system="s", user="u")
        # venice 402s once → cooldown 60s → openrouter answers.
        assert out1 == "openrouter:ok", out1
        assert p1.provider in rm._cooldowns
        # subsequent call: venice still cooldowned → fallback again (the
        # rotation window keeps the run moving while the lane recovers)
        out2 = rm.complete(system="s", user="u")
        assert out2 == "openrouter:ok", out2
        assert rm.last_prompt_tokens > 0  # usage forward read after recovery
    finally:
        import random as _r
        _r.random = _orig



# ── #2339: external deadline-abort → note_stall failover ────────────────
# The extractor's per-call deadline kills a hung read in a worker thread and
# raises TimeoutError OUTSIDE the wrapper's complete() — RoutingModel never
# sees an exception, so the normal in-complete failover never fired and every
# retry re-hit the stalled primary (whole sessions died empty). note_stall()
# is the wrapper-side signal the deadline path fires: cooldown + interrupt
# ONLY the stalled provider so the next complete() routes to the fallback.

class _ClosingStub:
    """_StubAdapter + a close() recorder (deadline interrupt semantics)."""
    def __init__(self, provider: str):
        self.provider = provider
        self.calls = 0
        self.close_calls = 0

    def complete(self, *, system, user, max_tokens: int | None = None):
        self.calls += 1
        return f"{self.provider}:{system}:{user}"

    def close(self):
        self.close_calls += 1


def test_deadline_stall_routes_next_call_to_fallback():
    """After an external note_stall on the primary, the NEXT complete() runs
    on the fallback and stays there (D5 forward-only) — the healthy provider
    carries the session."""
    _reset_failover_cooldown()
    primary = _ClosingStub("deepseek-direct")
    fallback = _ClosingStub("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=300)
    assert model.complete(system="s", user="u").startswith("deepseek-direct:")
    assert primary.calls == 1 and fallback.calls == 0
    # The extractor's deadline path calls note_stall() (fire-and-forget).
    model.note_stall()
    assert primary.close_calls == 1      # only the stalled provider interrupted
    assert fallback.close_calls == 0
    assert model.errors and "stalled" in model.errors[0]
    out = model.complete(system="s", user="u")
    assert out.startswith("openrouter:"), out
    assert primary.calls == 1            # primary never re-hit
    assert fallback.calls == 1
    assert model.route == "openrouter" and model.failover_used is True
    # Sticky: a later call still avoids the stalled primary.
    out2 = model.complete(system="s2", user="u2")
    assert out2.startswith("openrouter:")
    assert primary.calls == 1


def test_note_stall_no_fallback_keeps_primary():
    """Without a fallback, note_stall() must not raise and the primary is
    still retried (the pre-#2339 behavior for single-provider pools)."""
    _reset_failover_cooldown()
    primary = _ClosingStub("openrouter")
    model = RoutingModel(primary, fallback=None, cooldown_s=300)
    model.note_stall()  # must not raise
    assert model.complete(system="s", user="u").startswith("openrouter:")
    assert primary.calls == 1


def test_note_stall_targets_named_provider():
    """note_stall(provider=...) cools the NAMED adapter, not the primary —
    AND a fallback-targeted stall must NOT flip sticky failover (that would
    lock the session onto the wedged fallback forward-only)."""
    _reset_failover_cooldown()
    primary = _ClosingStub("deepseek-direct")
    fallback = _ClosingStub("openrouter")
    model = RoutingModel(primary, fallback, cooldown_s=300)
    # Fallback stall (post-failover edge): named note cools the fallback only.
    model.note_stall(provider="openrouter")
    assert fallback.close_calls == 1
    assert primary.close_calls == 0
    assert model._failed_over is False, "fallback stall must not flip failover"
    out = model.complete(system="s", user="u")  # primary still tried first
    assert out.startswith("deepseek-direct:"), out
    assert primary.calls == 1


def test_rotating_note_stall_cooldowns_active_provider(monkeypatch):
    """RotatingModel.note_stall() cools the WEDGED provider (the one
    in-flight when a deadline kills the worker) — never the stale ``route``
    from the last success. Scenario: b serves a call fine (route=b); the
    NEXT pick lands on a, which wedges; note_stall must cool a, not b."""
    import random as _random
    import threading
    import time as _time

    wedge = threading.Event()
    entered = threading.Event()

    class _Wedge:
        provider = "deepseek-direct"
        calls = 0
        close_calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            entered.set()      # deterministic: we are INSIDE the call now
            wedge.wait(5.0)    # wedged until released (deadline would kill us)
            return "deepseek-direct:late"

        def close(self):
            self.close_calls += 1

    a = _Wedge()
    b = _ClosingStub("openrouter")
    model = RotatingModel([a, b], cooldown_s=300)
    # 1) b serves a call fine (route=b, b is the last SUCCESS).
    monkeypatch.setattr(_random, "random", lambda: 0.9)  # picks b (idx 1)
    assert model.complete(system="s", user="u").startswith("openrouter:")
    assert model.route == "openrouter"
    # 2) next pick lands on a (idx 0), which wedges in a worker thread.
    monkeypatch.setattr(_random, "random", lambda: 0.1)  # picks a (idx 0)
    box = {}
    def _run():
        try:
            box["out"] = model.complete(system="s", user="u")
        except Exception as e:
            box["exc"] = e
    t = threading.Thread(target=_run)
    t.start()
    assert entered.wait(5.0), "worker must enter a.complete"
    _time.sleep(0.05)  # let the wrapper set _in_flight before note_stall
    assert model._in_flight is a, "a must be the in-flight adapter"
    # 3) the extractor's deadline path fires note_stall() from the caller
    #    thread while a is wedged.
    model.note_stall()
    assert a.close_calls == 1            # the WEDGED adapter interrupted
    assert b.close_calls == 0            # the healthy last-success untouched
    assert model._cooldowns.get("deepseek-direct", 0) > _time.time()
    assert "deepseek-direct" not in model._cooldowns or (
        model._cooldowns.get("openrouter", 0) <= _time.time())
    # 4) release the wedge; the in-flight call finishes late (returns a's
    #    content — the kill happened at the wrapper boundary in production).
    wedge.set()
    t.join(timeout=5)
    # 5) subsequent calls SKIP the cooled a (cooldown is unconditional) and
    #    rotate onto b: alternate picks — 0.1 selects a first (cooled →
    #    skipped → loop continues), then 0.9 selects b (serves).
    seq = iter([0.1, 0.9, 0.1, 0.9])
    monkeypatch.setattr(_random, "random", lambda: next(seq))
    out = model.complete(system="s", user="u")
    assert out.startswith("openrouter:"), out
    assert a.calls <= 1, "cooled provider must not be re-called after the stall"


# ── #3873: the billing exhaustion that rotates ALSO files an operator alert ──
#
# Before this, ``RotatingModel`` classified the provider's own refusal, cooled
# the lane, rotated and (with no alternative) raised — and told no operator. The
# beta's only cohort-aggregate spend bound is the provider credit balance, so the
# exhaustion arrived as an outage (every lane refusing at once) and was invisible
# from the repo. These tests pin the post-hoc record (analysis option C).

def test_rotating_model_alerts_operator_on_402_exhaustion(monkeypatch):
    """The refusal that makes us rotate is also the operator's record.

    REDs on: removing the ``_alert_provider_billing_exhausted`` call from
    ``_attempt`` (no dispatch — the pre-fix state), and on firing it without the
    classification (see the credential-403 negative control below).
    """
    import random as _random

    import tortoise.operator_alert as oa
    from tortoise.model_adapters import RotatingModel

    seen: list[tuple] = []
    monkeypatch.setattr(
        oa, "alert_operator",
        lambda kind, org_id, detail=None: seen.append((kind, org_id, detail)))

    a = _RotatingStub("a", fail_status=402)
    b = _RotatingStub("b")
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])  # A picked first → B answers
    try:
        out = RotatingModel([a, b], cooldown_s=300).complete(system="s", user="u")
    finally:
        _random.random = _orig

    assert out == "ok-b"
    assert seen == [(oa.PROVIDER_BILLING_EXHAUSTED_KIND, "a", {
        "provider": "a",
        "error_type": "HTTPError",
        "status": 402,
        "has_alternative": True,
    })], (
        f"the 402 that rotated was not recorded as an operator incident "
        f"(alerts seen: {seen}) — the aggregate spend bound stays invisible "
        "(#3873)"
    )


def test_rotating_model_alert_classification_ignores_credential_and_config_faults(
        monkeypatch):
    """The alert rides the SAME classification as the rotation: a key-limit 403
    (the provider's own budget) files the incident with status 403, while a
    signature-less 403 — a wrong credential — and a config 4xx file NOTHING
    (they are not billing events, and alerting on them would be a false spend
    signal).

    REDs on: alerting on every ``is_fatal`` fault instead of on
    ``is_billing_exhausted``.
    """
    import random as _random

    import tortoise.operator_alert as oa
    from tortoise.model_adapters import RotatingModel

    seen: list[tuple] = []
    monkeypatch.setattr(
        oa, "alert_operator",
        lambda kind, org_id, detail=None: seen.append((kind, org_id, detail)))

    # Positive: the key-limit 403 body rotates AND alerts (status 403).
    a = _RotatingStub("a", fail_status=403, body=OR_KEY_LIMIT_BODY)
    b = _RotatingStub("b")
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])
    try:
        out = RotatingModel([a, b], cooldown_s=300).complete(system="s", user="u")
    finally:
        _random.random = _orig
    assert out == "ok-b"
    assert seen == [(oa.PROVIDER_BILLING_EXHAUSTED_KIND, "a", {
        "provider": "a", "error_type": "HTTPError", "status": 403,
        "has_alternative": True})], seen

    # Negative: a wrong-credential 403 (no limit signature) re-raises without
    # alerting, and so does a config 4xx.
    for status, body in ((403, None), (403, OR_BAD_CREDENTIAL_BODY), (400, None)):
        seen.clear()
        c = _RotatingStub("a", fail_status=status, body=body)
        d = _RotatingStub("b")
        _orig = _rotating_rng(monkeypatch, [0.1])
        try:
            with pytest.raises(requests.HTTPError):
                RotatingModel([c, d], cooldown_s=300).complete(system="s", user="u")
        finally:
            _random.random = _orig
        assert seen == [], (
            f"a non-billing fault ({status}/{body!r}) filed a spend incident: "
            f"{seen} — the alert must ride is_billing_exhausted, not is_fatal"
        )


def test_rotating_model_alerts_before_the_no_alternative_raise(monkeypatch):
    """With NO alternative lane the refusal is RAISED — and the alert must have
    fired before it: that shape is the cliff itself (the provider refused and
    nothing could serve). ``has_alternative=False`` records that no alternative
    existed, so a triager can tell the two shapes apart.

    REDs on: moving the dispatch below the ``billing and n == 1`` raise.
    """
    import tortoise.operator_alert as oa
    from tortoise.model_adapters import RotatingModel

    seen: list[tuple] = []
    monkeypatch.setattr(
        oa, "alert_operator",
        lambda kind, org_id, detail=None: seen.append((kind, org_id, detail)))

    pool = RotatingModel([_RotatingStub("a", fail_status=402, fails=10)],
                         cooldown_s=300)
    with pytest.raises(requests.HTTPError):
        pool.complete(system="s", user="u")

    assert seen == [(oa.PROVIDER_BILLING_EXHAUSTED_KIND, "a", {
        "provider": "a", "error_type": "HTTPError", "status": 402,
        "has_alternative": False})], (
        f"the no-alternative cliff raised WITHOUT an operator alert "
        f"(alerts seen: {seen}) — that is the exact outage shape #3873 owns"
    )


def test_rotating_model_rotation_survives_an_alert_plane_failure(monkeypatch):
    """Best-effort (#3873 requirement): an alert failure must not change the
    request's outcome or turn a rotation into a 500.

    REDs on: letting the alert exception propagate (the request would raise
    instead of rotating onto the healthy lane).
    """
    import random as _random

    import tortoise.operator_alert as oa
    from tortoise.model_adapters import RotatingModel

    def _boom(kind, org_id, detail=None):
        raise RuntimeError("alert plane down")

    monkeypatch.setattr(oa, "alert_operator", _boom)

    a = _RotatingStub("a", fail_status=402)
    b = _RotatingStub("b")
    _orig = _rotating_rng(monkeypatch, [0.1, 0.9])
    try:
        out = RotatingModel([a, b], cooldown_s=300).complete(system="s", user="u")
    finally:
        _random.random = _orig

    assert out == "ok-b", (
        "a failing operator alert broke the rotation — the request's outcome "
        "must not depend on the alert plane (#3873)")


# ── #16025: RoutingModel post-hoc billing-exhaustion parity ──────────────────
#
# The #3873 record was reachable ONLY from ``RotatingModel``, which needs >= 3
# providers. Hosted production configures 2 keys and therefore runs
# ``RoutingModel``, so the one deployment the record was written for filed ZERO
# incidents on the cliff it was built to report. These pin the parity AND the
# truthful ``has_alternative`` on every call site — which, since #16050, means
# "was there a lane to CONTINUE ON" for the FULL billing class (the 402 leg
# fails over too; ⛔ OVERRIDES #1987/#1509/#4960).
#
# Patched at ``operator_alert.alert_operator`` (the same seam the RotatingModel
# tests above use) rather than ``model_adapters._alert_provider_billing_exhausted``:
# every call site is worth pinning END TO END — the wrapper's own
# classification and ``has_alternative`` decision are the subject.


def _urllib_http_error(status: int, body: str):
    """A ``urllib.error.HTTPError`` — the OTHER shape a lane can raise.

    It matters here for one reason: it is file-like, so ``.read()`` DRAINS it.
    The SAME exception is classified more than once on one pass — ``_call`` asks
    ``is_billing_exhausted`` (alert), then ``complete`` asks it again (routing
    gate), each asking ``is_key_limit_403`` for the 403 leg — and without the body
    cache in ``_http_response_body`` the later question sees no body.
    """
    import io
    import urllib.error

    return urllib.error.HTTPError(
        "https://api.deepseek.com/chat/completions", status, "err", {},
        io.BytesIO(body.encode("utf-8")))


def _capture_alerts(monkeypatch) -> list[tuple]:
    import tortoise.operator_alert as oa

    seen: list[tuple] = []
    monkeypatch.setattr(
        oa, "alert_operator",
        lambda kind, org_id, detail=None: seen.append((kind, org_id, detail)))
    return seen


def test_routing_model_alerts_on_every_site_with_a_truthful_has_alternative(
        monkeypatch):
    """Every ``_call`` site, one alert each, ``has_alternative`` correct.

    Truth table (the ONLY thing ``has_alternative`` may mean — "did another lane
    remain for this call"):

      * primary, bare 402, fallback configured → alert, ``True``, and the call
        CONTINUES on the fallback — #16050 made the 402 leg fail over too
        (⛔ OVERRIDES #1987/#1509/#4960), so it is no longer the end of the line.
      * primary, bare 402, NO fallback → alert, ``False`` — nothing to continue
        to; the refusal is raised.
      * primary, key-limit 403, fallback configured → alert, ``True`` — the
        #4960/#4860 carve-out, unchanged.
      * primary, key-limit 403, no fallback → alert, ``False``.
      * primary 402 → fallback 402 on Site 1's half-open probe → TWO alerts,
        ``True`` then ``False``: the probe had a lane to continue on, the lane it
        continued to did not.
      * the failover target itself refusing → alert, ``False`` — the end of the
        line (there is no third lane).
      * a cold/sticky route straight to the fallback that refuses → alert,
        ``False``.
    """
    from tortoise.model_adapters import RoutingModel
    from tortoise.operator_alert import PROVIDER_BILLING_EXHAUSTED_KIND

    def _alert(leg: str, status: int, has_alternative: bool) -> tuple:
        return (PROVIDER_BILLING_EXHAUSTED_KIND, leg, {
            "provider": leg, "error_type": "HTTPError",
            "status": status, "has_alternative": has_alternative})

    # 1. bare 402 with a fallback: alert, then FAIL OVER (True) — #16050.
    seen = _capture_alerts(monkeypatch)
    model = RoutingModel(_StubAdapter("deepseek-direct").fail_with(_http_err(402)),
                         _StubAdapter("openrouter"), cooldown_s=0)
    assert model.complete(system="s", user="u").startswith("openrouter:")
    assert model.failover_used is True, "a 402 must fail over (#16050)"
    assert seen == [_alert("deepseek-direct", 402, True)]

    # 2. bare 402 with NO fallback: alert, False (the cliff for this call).
    seen = _capture_alerts(monkeypatch)
    model = RoutingModel(_StubAdapter("deepseek-direct").fail_with(_http_err(402)))
    with pytest.raises(requests.HTTPError):
        model.complete(system="s", user="u")
    assert seen == [_alert("deepseek-direct", 402, False)]

    # 3. key-limit 403 with a fallback: alert, failover happens, True.
    seen = _capture_alerts(monkeypatch)
    model = RoutingModel(
        _StubAdapter("deepseek-direct").fail_with(
            _urllib_http_error(403, OR_KEY_LIMIT_BODY)),
        _StubAdapter("openrouter"), cooldown_s=0)
    assert model.complete(system="s", user="u").startswith("openrouter:")
    assert model.failover_used is True
    assert seen == [_alert("deepseek-direct", 403, True)]

    # 4. key-limit 403 with NO fallback: alert, False (the cliff).
    seen = _capture_alerts(monkeypatch)
    model = RoutingModel(_StubAdapter("deepseek-direct").fail_with(
        _urllib_http_error(403, OR_KEY_LIMIT_BODY)))
    with pytest.raises(urllib.error.HTTPError):
        model.complete(system="s", user="u")
    assert [entry[2]["has_alternative"] for entry in seen] == [False]

    # 5. Site 1's half-open probe: primary 402 → fallback 402 = TWO alerts,
    #    True then False. The probe had a lane to continue on; the lane it
    #    continued to did not.
    seen = _capture_alerts(monkeypatch)
    model = RoutingModel(
        _StubAdapter("deepseek-direct").fail_with(_http_err(402)),
        _StubAdapter("openrouter").fail_with(_http_err(402)), cooldown_s=300)
    model._failed_over = True                       # sticky failover
    _note_failure("openrouter", 300)                # fallback still cooling
    with pytest.raises(requests.HTTPError):
        model.complete(system="s", user="u")
    assert seen == [_alert("deepseek-direct", 402, True),
                    _alert("openrouter", 402, False)], seen

    # 6. the FAILOVER TARGET refuses: one alert (for the fallback lane only —
    #    the primary succeeded the transient it failed over on), False.
    _reset_failover_cooldown()
    seen = _capture_alerts(monkeypatch)
    model = RoutingModel(
        _StubAdapter("deepseek-direct").fail_with(requests.ConnectionError("down")),
        _StubAdapter("openrouter").fail_with(_http_err(402)), cooldown_s=0)
    with pytest.raises(requests.HTTPError):
        model.complete(system="s", user="u")
    assert seen == [_alert("openrouter", 402, False)]

    # 7. a route that goes STRAIGHT to the fallback (primary in cooldown) and is
    #    refused there: alert, False.
    _reset_failover_cooldown()
    _note_failure("deepseek-direct", 300)
    primary = _StubAdapter("deepseek-direct")
    model = RoutingModel(
        primary,
        _StubAdapter("openrouter").fail_with(_http_err(402)), cooldown_s=300)
    seen = _capture_alerts(monkeypatch)
    with pytest.raises(requests.HTTPError):          # starts cooled -> Site 2
        model.complete(system="s", user="u")
    assert primary.calls == 0
    assert seen == [_alert("openrouter", 402, False)]


def test_routing_model_alert_ignores_non_billing_errors(monkeypatch):
    """A credential 401 and a plain 429 are NOT the billing cliff.

    401 means the bug is the same on every lane (rotation would mask it) and a
    transient is not a spend event; firing the incident for either would page the
    operator about the wrong thing and leave the REAL exhaustion unprefiled.
    """
    from tortoise.model_adapters import RoutingModel

    for exc in (_http_err(401), _http_err(429), _http_err(500)):
        seen = _capture_alerts(monkeypatch)
        model = RoutingModel(_StubAdapter("deepseek-direct").fail_with(exc),
                             _StubAdapter("openrouter"), cooldown_s=0)
        # 401 is fatal (raised), 429/500 fail over — what matters is that NEITHER
        # outcome files a billing incident.
        with contextlib.suppress(Exception):
            model.complete(system="s", user="u")
        assert seen == [], f"non-billing error {exc} filed a billing incident"


def test_http_response_body_is_idempotent_across_the_two_predicates():
    """A drained ``urllib.error.HTTPError`` still answers every later question.

    ``_call`` asks ``is_billing_exhausted`` (for the operator alert) on a
    key-limit 403 and ``complete`` asks it again (for the routing gate), and
    ``HTTPError.read()`` empties the stream on the first read. Before the cache
    the second answer was ``False`` for a body the first had just read, which is
    how a failover ended up reported as ``has_alternative=False`` — and, since
    #16050 gates routing on the same predicate, how a key-limit 403 would be
    re-raised as FATAL instead of failing over.
    """
    from tortoise.model_adapters import _http_response_body, is_billing_exhausted, is_key_limit_403

    exc = _urllib_http_error(403, OR_KEY_LIMIT_BODY)
    assert is_billing_exhausted(exc) is True
    assert is_key_limit_403(exc) is True, (
        "the second predicate read an already-drained HTTPError — the body cache "
        "in _http_response_body is what keeps this True")
    assert _http_response_body(exc).strip()

    # A 402 needs no body at all; a signature-less 403 stays fatal.
    assert is_billing_exhausted(_urllib_http_error(402, "")) is True
    assert is_billing_exhausted(_urllib_http_error(403, '{"error":"forbidden"}')) \
        is False


def test_transient_primary_plus_402_fallback_does_not_strand_on_dead_fallback_16568(
        monkeypatch):
    """#16568: a transient primary timeout followed by an exhausted 402 fallback
    must NOT cool the healthy primary, trap subsequent calls onto the dead
    fallback, or convert later retryable primary errors into fatal 402 aborts."""
    from tortoise.model_adapters import (
        _is_in_billing_cooldown,
        _note_billing_exhausted,
    )
    from tortoise.operator_alert import PROVIDER_BILLING_EXHAUSTED_KIND

    class _ScriptedPrimary:
        def __init__(self, exc_seq: list[BaseException | None]):
            self.provider = "deepseek-direct"
            self.id = "deepseek-v4-flash"
            self.calls = 0
            self._exc_seq = list(exc_seq)

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            exc = self._exc_seq.pop(0) if self._exc_seq else None
            if exc is not None:
                raise exc
            return f"deepseek-direct:{user}"

    seen = _capture_alerts(monkeypatch)
    _reset_failover_cooldown()

    # (a) Transient primary timeout + 402 fallback leaves primary uncooled and
    # _failed_over=False. A subsequent transient primary error while fallback is
    # in billing cooldown raises the primary's retryable error directly without
    # calling the 402 fallback or re-firing billing alerts; next call succeeds.
    primary = _ScriptedPrimary([
        requests.Timeout("transient read timeout 1"),
        requests.Timeout("transient read timeout 2"),
    ])
    fallback = _StubAdapter("venice").fail_with(_http_err(402))
    model = RoutingModel(primary, fallback, cooldown_s=300)
    with pytest.raises(requests.HTTPError):
        model.complete(system="s", user="call-1")
    assert len(seen) == 1
    assert _primary_in_cooldown("deepseek-direct", 300) is False
    assert _is_in_billing_cooldown("venice", 300) is True
    assert model._failed_over is False
    fb_calls_before = fallback.calls
    with pytest.raises(requests.Timeout):
        model.complete(system="s", user="call-2-retryable")
    assert fallback.calls == fb_calls_before, (
        "must not re-hit a billing-cooled fallback on a transient primary blip")
    assert len(seen) == 1, "must not re-fire fallback billing alert while cooled"
    assert model.complete(system="s", user="call-3") == "deepseek-direct:call-3"

    fresh = RoutingModel(_StubAdapter("deepseek-direct"), fallback, cooldown_s=300)
    assert fresh.complete(system="s", user="call-4").startswith("deepseek-direct:")

    # (b) Sticky/cooled primary + 402 fallback raises & alerts once, then BOTH
    # a sticky instance and a fresh instance bypass Site 2 to primary and clear
    # _failed_over + primary cooldown on recovery.
    _reset_failover_cooldown()
    seen.clear()
    _note_failure("deepseek-direct", 300)
    sticky_fallback = _StubAdapter("venice").fail_with(_http_err(402))
    model_cooled = RoutingModel(_StubAdapter("deepseek-direct"), sticky_fallback,
                                cooldown_s=300)
    model_cooled._failed_over = True
    with pytest.raises(requests.HTTPError):
        model_cooled.complete(system="s", user="cooled-1")
    assert len(seen) == 1
    assert seen[0][:2] == (PROVIDER_BILLING_EXHAUSTED_KIND, "venice")
    assert seen[0][2]["has_alternative"] is False
    assert model_cooled.complete(system="s", user="cooled-recover").startswith(
        "deepseek-direct:")
    assert model_cooled._failed_over is False
    assert _primary_in_cooldown("deepseek-direct", 300) is False
    assert RoutingModel(_StubAdapter("deepseek-direct"), sticky_fallback,
                        cooldown_s=300).complete(system="s", user="fresh").startswith(
        "deepseek-direct:")

    # (c) Primary 402 + healthy fallback cools primary; primary 402 + fallback
    # 402 marks BOTH in billing cooldown so subsequent calls do not bounce back
    # to the 402 primary; primary 402 when fallback is already billing-cooled
    # alerts has_alternative=False without calling fallback.
    _reset_failover_cooldown()
    seen.clear()
    p402 = _StubAdapter("deepseek-direct").fail_with(_http_err(402))
    model_ok = RoutingModel(p402, _StubAdapter("openrouter"), cooldown_s=300)
    assert model_ok.complete(system="s", user="ok-fb").startswith("openrouter:")
    assert _primary_in_cooldown("deepseek-direct", 300) is True
    assert _is_in_billing_cooldown("deepseek-direct", 300) is True
    assert model_ok._failed_over is True

    _reset_failover_cooldown()
    seen.clear()
    p_both = _StubAdapter("deepseek-direct").fail_with(_http_err(402))
    fb_both = _StubAdapter("openrouter").fail_with(_http_err(402))
    model_both = RoutingModel(p_both, fb_both, cooldown_s=300)
    with pytest.raises(requests.HTTPError):
        model_both.complete(system="s", user="both-1")
    assert _is_in_billing_cooldown("deepseek-direct", 300) is True
    assert _is_in_billing_cooldown("openrouter", 300) is True
    assert [s[2]["has_alternative"] for s in seen] == [True, False]
    with pytest.raises(requests.HTTPError):
        model_both.complete(system="s", user="both-2")
    assert p_both.calls == 1, "both-402 must not bounce back to the 402 primary"

    _reset_failover_cooldown()
    seen.clear()
    _note_billing_exhausted("venice", 300)
    p_alone = _StubAdapter("deepseek-direct").fail_with(_http_err(402))
    fb_skipped = _StubAdapter("venice").fail_with(_http_err(402))
    model_alone = RoutingModel(p_alone, fb_skipped, cooldown_s=300)
    with pytest.raises(requests.HTTPError):
        model_alone.complete(system="s", user="alone")
    assert fb_skipped.calls == 0
    assert seen == [(PROVIDER_BILLING_EXHAUSTED_KIND, "deepseek-direct", {
        "provider": "deepseek-direct", "error_type": "HTTPError",
        "status": 402, "has_alternative": False,
    })]

    # (d) Transient primary + non-billing 401/403 or transient 429/Timeout
    # fallback leaves primary uncooled, fallback out of billing cooldown, and
    # _failed_over=False.
    for fb_exc in (_http_err(401), _http_err(403), _http_err(429),
                   requests.Timeout("fb timeout")):
        _reset_failover_cooldown()
        m_fb = RoutingModel(
            _StubAdapter("deepseek-direct").fail_with(requests.ConnectionError("p")),
            _StubAdapter("venice").fail_with(fb_exc), cooldown_s=300)
        with pytest.raises(type(fb_exc)):
            m_fb.complete(system="s", user="u")
        assert _primary_in_cooldown("deepseek-direct", 300) is False
        assert _is_in_billing_cooldown("venice", 300) is False
        assert m_fb._failed_over is False

    # (e) Successful Site-2 fallback call clears stale fallback cooldowns so a
    # later primary failure can still fail over after primary cooldown expiry.
    _reset_failover_cooldown()
    fb_recoverable = _StubAdapter("openrouter").fail_with(_http_err(402))
    m_rec = RoutingModel(
        _StubAdapter("deepseek-direct").fail_with(_http_err(402)),
        fb_recoverable, cooldown_s=300)
    with pytest.raises(requests.HTTPError):
        m_rec.complete(system="s", user="both-down")
    assert _is_in_billing_cooldown("openrouter", 300) is True
    fb_recoverable.fail_with(None)
    assert m_rec.complete(system="s", user="fb-topped-up").startswith("openrouter:")
    assert _is_in_billing_cooldown("openrouter", 300) is False
    assert _primary_in_cooldown("openrouter", 300) is False
