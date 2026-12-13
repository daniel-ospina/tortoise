"""The hosted-provider credit-balance monitor (#16025).

Coarse-grained on purpose (AGENTS.md, "Tests prove the product works"): one test
per FUNCTIONALITY — the tier ratchet, channel independence, the Resend
classification, the balance parser's refusals, the R2 driver's absence semantics,
the loud failure paths, and the public-log discipline. NOT one assertion per
branch: the state machine's internals are free to change as long as a balance
walking down and back up still pages the right tier exactly once.
"""
from __future__ import annotations

import datetime
import io
import json
import shutil
import subprocess
import sys
import urllib.error
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from tortoise import provider_balance as pb

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Env vars that change this module's behaviour. Cleared for EVERY test so a
#: developer's shell (or a CI secret) cannot decide what the assertions mean.
_ENV_VARS = (
    "DEEPSEEK_API_KEY", "RESEND_API_KEY", "BILLING_NOTIFY_TO", "RESEND_FROM_EMAIL",
    "BILLING_FROM_EMAIL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET",
    pb.THRESHOLD_WARN_ENV, pb.THRESHOLD_URGENT_ENV, pb.THRESHOLD_CRITICAL_ENV,
    pb.HYSTERESIS_ENV, pb.CURRENCY_ENV, pb.DRY_RUN_ENV,
    "OPENROUTER_API_KEY", *pb.PROVIDER_THRESHOLD_ENVS[pb.PROVIDER_OPENROUTER].values(),
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _thresholds(**over):
    values = {"warn": Decimal("100"), "urgent": Decimal("50"),
              "critical": Decimal("0"), "hysteresis": Decimal("5"),
              "currency": "USD"}
    values |= over
    return pb.Thresholds(**values)


def _balance(amount, *, available=True, currency="USD"):
    return pb.ProviderBalance("deepseek", currency, Decimal(str(amount)), available)


class _Fetcher:
    """A DeepSeek fetcher double: returns one reading, or raises one error."""

    def __init__(self, reading=None, error=None):
        self.reading = reading
        self.error = error
        self.calls = 0

    def fetch(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.reading


class _Recorder:
    """A two-channel double: records calls, and each leg can be made to fail."""

    def __init__(self, *, ok=True, telegram_ok=None, email_ok=None, exc=None):
        self.ok = ok
        self.telegram_ok = ok if telegram_ok is None else telegram_ok
        self.email_ok = ok if email_ok is None else email_ok
        self.exc = exc
        self.calls: list[tuple] = []

    def telegram(self, text: str) -> dict:
        self.calls.append(("telegram", text))
        if self.exc is not None:
            raise self.exc
        return {"ok": True} if self.telegram_ok else {"ok": False}

    def email(self, subject: str, text: str, idempotency_key: str) -> dict:
        self.calls.append(("email", subject, text, idempotency_key))
        if self.exc is not None:
            raise self.exc
        return {"id": "msg_1"} if self.email_ok else {}


def _monitor(*, reading=None, error=None, storage=None, storage_error=None,
             telegram=None, email=None, dry_run=False, now=None):
    return pb.BalanceMonitor(
        thresholds=_thresholds(), fetcher=_Fetcher(reading, error),
        storage=storage, storage_error=storage_error,
        sender_telegram=telegram, sender_email=email, dry_run=dry_run, now=now)


def _memory_storage():
    from tortoise.hosted_backup import MemoryStorage

    return MemoryStorage()


# ── the DeepSeek reading ────────────────────────────────────────────────────


def test_parse_selects_the_configured_currency_and_never_coerces():
    """The documented body, read the way the API actually answers it.

    Three ways to get the number silently wrong, all refused: reading row 0 (the
    CNY row on a CNY account), coercing a currency (a CNY balance is not a USD
    balance), and treating `is_available: false` as "no reading" when it is the
    STRONGEST reading.
    """
    payload = {"is_available": True, "balance_infos": [
        {"currency": "CNY", "total_balance": "700.00"},
        {"currency": "USD", "total_balance": "110.55"},
    ]}
    usd = pb.parse_balance_payload(payload, currency="USD")
    assert (usd.total_balance, usd.currency, usd.is_available) == (
        Decimal("110.55"), "USD", True)
    assert pb.parse_balance_payload(payload, currency="CNY").total_balance == \
        Decimal("700.00")

    with pytest.raises(pb.BalanceCurrencyMismatchError):
        pb.parse_balance_payload(payload, currency="EUR")

    exhausted = pb.parse_balance_payload(
        {"is_available": False, "balance_infos": [{"currency": "CNY",
                                                  "total_balance": "5"}]},
        currency="USD")
    assert (exhausted.total_balance, exhausted.is_available) == (
        Decimal("0"), False)

    for broken in (
        {"balance_infos": []},                       # no is_available at all
        {"is_available": "true", "balance_infos": []},  # a string, not a bool
        {"is_available": True},                      # no balance_infos
        {"is_available": True, "balance_infos": [{"currency": "USD",
                                                  "total_balance": True}]},
        {"is_available": True, "balance_infos": [{"currency": "USD",
                                                  "total_balance": "NaN"}]},
        {"is_available": True, "balance_infos": [{"currency": "USD",
                                                  "total_balance": "nope"}]},
        ["not", "an", "object"],
    ):
        with pytest.raises(pb.BalanceFetchError):
            pb.parse_balance_payload(broken, currency="USD")


class _Response:
    def __init__(self, payload, status=200):
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code, body):
    return urllib.error.HTTPError("https://api.deepseek.com/user/balance", code,
                                  "boom", {}, io.BytesIO(body.encode()))


def test_fetcher_classifies_refusal_unreachable_and_unparseable(monkeypatch):
    """401/403 is a CREDENTIAL verdict; everything else is transient/parse.

    The split decides paging behaviour (an immediate page vs a 3-strike streak),
    so it is pinned here rather than left to the exception's text.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout=None: _Response({"is_available": True,
                                                "balance_infos": [
                                                    {"currency": "USD",
                                                     "total_balance": "12.5"}]}))
    assert pb.DeepSeekBalanceFetcher("sk-test-key").fetch().total_balance == \
        Decimal("12.5")

    for code in (401, 403):
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda request, timeout=None, code=code: (_ for _ in ()).throw(
                _http_error(code, '{"error":"bad key"}')))
        with pytest.raises(pb.BalanceAuthError):
            pb.DeepSeekBalanceFetcher("sk-test-key").fetch()

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout=None: (_ for _ in ()).throw(
            _http_error(500, "upstream down")))
    with pytest.raises(pb.BalanceFetchError) as transient:
        pb.DeepSeekBalanceFetcher("sk-test-key").fetch()
    assert not isinstance(transient.value, pb.BalanceAuthError)

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout=None: _Response(b"<html>not json</html>"))
    with pytest.raises(pb.BalanceFetchError):
        pb.DeepSeekBalanceFetcher("sk-test-key").fetch()

    with pytest.raises(pb.BalanceAuthError):
        pb.DeepSeekBalanceFetcher("").fetch()   # no key at all


def test_threshold_env_contract_defaults_and_refusals(monkeypatch):
    """Blank `${{ vars.* }}` means DEFAULT, and an unusable knob is REFUSED.

    GitHub expands an unset repository variable to the empty string, so
    `os.environ.get(name, default)` would hand back `""` and no default would
    ever apply. And an inverted or non-finite tier must refuse to run rather than
    compare a balance against a number nobody chose.
    """
    assert pb.Thresholds.from_env() == _thresholds()
    assert pb.Thresholds.from_env().hysteresis == Decimal("5")

    # `${{ vars.* }}` for an UNSET variable expands to "" — not to absent.
    for name in (pb.THRESHOLD_WARN_ENV, pb.THRESHOLD_URGENT_ENV,
                 pb.THRESHOLD_CRITICAL_ENV, pb.HYSTERESIS_ENV, pb.CURRENCY_ENV):
        monkeypatch.setenv(name, "")
    assert pb.Thresholds.from_env() == _thresholds()

    for broken in ({pb.THRESHOLD_WARN_ENV: "10"},           # warn < urgent
                   {pb.THRESHOLD_WARN_ENV: "50", pb.THRESHOLD_URGENT_ENV: "50"},
                   {pb.THRESHOLD_CRITICAL_ENV: "-1"},
                   {pb.HYSTERESIS_ENV: "NaN"},
                   {pb.THRESHOLD_WARN_ENV: "abc"}):
        with pytest.raises(pb.ConfigurationError), pytest.MonkeyPatch.context() as patch:
            for name, value in broken.items():
                patch.setenv(name, value)
            pb.Thresholds.from_env()

    with pytest.raises(pb.ConfigurationError):
        pb._to_decimal(True, "X")
    with pytest.raises(pb.ConfigurationError):
        pb._to_decimal("inf", "X")


# ── the tier ratchet ────────────────────────────────────────────────────────


def _walk(amounts, *, available=(True,) * 99):
    """Drive the ratchet through a balance walk, delivering every alert."""
    state = None
    fired: list[tuple[str, str]] = []
    for amount, avail in zip(amounts, available, strict=False):
        reading = _balance(amount, available=avail)
        decision = pb.evaluate(reading, _thresholds(), state)
        if decision.alert_tier:
            fired.append((decision.alert_tier, str(decision.alert_balance)))
            state = pb.record_delivery(
                decision.state, decision.alert_tier,
                {channel: True for channel in decision.channels})
        else:
            state = decision.state
    return fired, state


def test_tier_ratchet_pages_once_per_tier_and_rearms_per_tier():
    """The whole product behaviour, in one walk.

    down through every tier → one page per tier, no repeats; a PARTIAL top-up
    inside the warn band stays silent (the tier that was superseded must not fire
    late); a full recovery re-arms everything and the next descent pages again.
    """
    fired, state = _walk([150, 99, 40, 30, 0, 0, 0, 99.8, 105, 90])
    assert [tier for tier, _ in fired] == [
        "warn_100",     # 99 — first entry into the warn band
        "urgent_50",    # 40 — jump-skip: warn is superseded, not fired late
        "critical_0",   # 0
        "warn_100",     # 90 — after the full recovery at 105 re-armed everything
    ]
    assert fired[0][1] == "99"          # the reading that fired it…
    assert fired[2][1] == "0"
    assert state["episode"] == 3        # one increment per CLEARED tier


def test_tier_ratchet_cold_start_jump_skips_to_the_deepest_tier():
    """No state + a balance already inside a tier = page THAT tier immediately."""
    decision = pb.evaluate(_balance(40), _thresholds(), None)
    assert decision.cold_start is True
    assert decision.alert_tier == "urgent_50"
    assert decision.superseded == ("warn_100",)
    # is_available=False fires the critical tier whatever the rows say.
    assert pb.evaluate(
        _balance(0, available=False), _thresholds(), None).alert_tier == \
        "critical_0"


def test_partial_top_up_does_not_fire_a_superseded_tier():
    """The `$0 → $99.80` shape: silent, because warn was superseded at the drop."""
    _fired, state = _walk([0])
    decision = pb.evaluate(_balance("99.80"), _thresholds(), state)
    assert decision.alert_tier is None
    # …and the tier is still latched, so it does not re-fire on the next tick.
    assert pb.evaluate(_balance("99.50"), _thresholds(), decision.state).alert_tier \
        is None


def test_channel_independence_retries_only_the_failed_channel():
    """One channel down never blocks the other, and a retry is not a re-send.

    The delivered channel must not be duplicated, the failed one must retry with
    the SAME frozen payload and idempotency key (so a Resend 409 cannot turn a
    retry into a second email), and the tier latches on the one success.
    """
    decision = pb.evaluate(_balance(90), _thresholds(), None)
    state = pb.record_delivery(decision.state, "warn_100",
                               {"telegram": True, "email": False})
    assert state["tiers"]["warn_100"]["latched"] is True

    retry = pb.evaluate(_balance(88), _thresholds(), state)
    assert retry.alert_tier == "warn_100"
    assert retry.channels == ("email",)          # telegram already delivered
    assert retry.alert_balance == Decimal("90")  # the FROZEN original reading

    # Both channels failing latches nothing, so the next poll retries both.
    decision = pb.evaluate(_balance(40), _thresholds(), None)
    state = pb.record_delivery(decision.state, "urgent_50",
                               {"telegram": False, "email": False})
    again = pb.evaluate(_balance(40), _thresholds(), state)
    assert again.alert_tier == "urgent_50"
    assert again.channels == ("telegram", "email")


def test_channel_retry_is_capped_then_reprobed_once_per_window():
    """A broken channel stops burning a request every poll — but never for ever.

    The cap exists because the OTHER channel already delivered, and an unbounded
    retry is noise every 30 minutes for the life of the tier. The cap is a
    THROTTLE, not a tombstone: one probe per window means a repaired credential is
    noticed within hours, instead of requiring a human to edit R2 state or to wait
    for the tier to re-arm (weeks, for a tier hovering under its threshold).
    """
    state = pb.evaluate(_balance(90), _thresholds(), None).state
    sends = 0
    for _ in range(pb.MAX_CHANNEL_ATTEMPTS * 2):
        decision = pb.evaluate(_balance(90), _thresholds(), state)
        if decision.alert_tier and "email" in decision.channels:
            sends += 1
        state = (pb.record_delivery(decision.state, decision.alert_tier,
                                    {"telegram": True, "email": False})
                 if decision.alert_tier else decision.state)
    assert pb.MAX_CHANNEL_ATTEMPTS <= sends <= pb.MAX_CHANNEL_ATTEMPTS + 1, (
        f"the cap did not bound the retry: {sends} email attempts")

    # …and the channel is given another chance at the probe point, so a repair is
    # noticed without a human touching R2 state.
    probed = False
    for _ in range(pb.ABANDONED_REPROBE_EVERY):
        decision = pb.evaluate(_balance(90), _thresholds(), state)
        if decision.alert_tier and "email" in decision.channels:
            probed = True
            break
        state = decision.state
    assert probed, ("the channel never gets another chance — a repaired credential "
                    "would go unnoticed for ever")


def _capture_requests(monkeypatch, responses):
    """Capture the outgoing Requests; serve one canned body | raise one exception."""
    seen: list[urllib.request.Request] = []

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        outcome = responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return _Response(outcome)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return seen


def test_resend_wire_shape_and_recipient_parsing(monkeypatch):
    """One POST carrying the contract a Cloudflare-fronted API requires.

    The `User-Agent` matters (the default `Python-urllib/x.y` is rejected with 403
    / error 1010), a comma-joined recipient list must split, and the message must
    not leak the API key or an address into an exception.
    """
    seen = _capture_requests(monkeypatch, [{"id": "abc"}])
    result = pb.send_resend_email(
        "re_live_key", "a@example.com, b@example.com", "subject", "<p>h</p>", "t",
        idempotency_key="provider-balance:deepseek:warn_100:ep0")
    assert result == {"id": "abc"}
    request = seen[0]
    assert request.get_method() == "POST"
    assert request.get_header("User-agent") == pb.RESEND_USER_AGENT
    assert request.get_header("Idempotency-key") == \
        "provider-balance:deepseek:warn_100:ep0"
    body = json.loads(request.data)
    assert body["to"] == ["a@example.com", "b@example.com"]
    assert body["from"] == pb.DEFAULT_FROM_ADDRESS

    monkeypatch.setenv("RESEND_FROM_EMAIL", "ops@premiselabs.co")
    monkeypatch.setenv("BILLING_FROM_EMAIL", "billing@premiselabs.co")
    seen = _capture_requests(monkeypatch, [{"id": "abc"}])
    pb.send_resend_email("re_live_key", "a@example.com", "s", "h", "t")
    assert json.loads(seen[0].data)["from"] == "billing@premiselabs.co"

    # A header value can carry no newline, and Resend caps the key at 256 chars.
    seen = _capture_requests(monkeypatch, [{"id": "abc"}])
    pb.send_resend_email("re_live_key", "a@example.com", "s", "h", "t",
                         idempotency_key="a\r\nb" + "x" * 400)
    key = seen[0].get_header("Idempotency-key")
    assert "\n" not in key and "\r" not in key and len(key) <= 256

    # ONE endpoint declaration, shared by the in-process sender and this one
    # (D5): two literals is how one leg silently moves while the other keeps
    # posting to the old host.
    from tortoise import email_notify, notify

    assert notify.RESEND_URL == pb.RESEND_URL == email_notify.RESEND_URL
    assert notify.DEFAULT_FROM_ADDRESS == pb.DEFAULT_FROM_ADDRESS

    # An error text must not publish the credential or a recipient.
    body = ('{"message":"invalid to: a@example.com","key":"re_live_key"}')
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout=None: (_ for _ in ()).throw(
            _http_error(422, body)))
    with pytest.raises(pb.ResendPushError) as err:
        pb.send_resend_email("re_live_key", "a@example.com", "s", "h", "t")
    assert "a@example.com" not in str(err.value)
    assert "re_live_key" not in str(err.value)


def test_resend_429_taxonomy_and_409_dedup(monkeypatch):
    """429 is THREE answers and 409 is not a failure at all.

    `daily_quota_exceeded` / `monthly_quota_exceeded` cannot succeed by retrying
    today (raising the terminal class is what stops the caller burning the day's
    quota against a wall); `rate_limit_exceeded` gets exactly ONE retry with the
    same key; a 409 `invalid_idempotent_request` means Resend already accepted
    this message, so it is a delivery and must never be retried.
    """
    for token in ("daily_quota_exceeded", "monthly_quota_exceeded"):
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda request, timeout=None, token=token: (_ for _ in ()).throw(
                _http_error(429, f'{{"name":"{token}"}}')))
        with pytest.raises(pb.ResendQuotaExceededError):
            pb.send_resend_email("k", "a@example.com", "s", "h", "t")

    attempted: list[str] = []

    def rate_limited(request, timeout=None):
        attempted.append(request.get_header("Idempotency-key"))
        if len(attempted) == 1:
            raise _http_error(429, '{"name":"rate_limit_exceeded"}')
        return _Response({"id": "ok"})

    monkeypatch.setattr("urllib.request.urlopen", rate_limited)
    assert pb.send_resend_email("k", "a@example.com", "s", "h", "t",
                                idempotency_key="same") == {"id": "ok"}
    assert attempted == ["same", "same"]

    attempted.clear()

    def conflict(request, timeout=None):
        attempted.append(request.get_header("Idempotency-key"))
        raise _http_error(409, '{"name":"invalid_idempotent_request"}')

    monkeypatch.setattr("urllib.request.urlopen", conflict)
    assert pb.send_resend_email("k", "a@example.com", "s", "h", "t",
                                idempotency_key="same") == {"id": None,
                                                            "deduped": True}
    assert len(attempted) == 1        # never retried

    # A 2xx with no id is not a delivery.
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda request, timeout=None: _Response({"message": "queued"}))
    with pytest.raises(pb.ResendPushError):
        pb.send_resend_email("k", "a@example.com", "s", "h", "t")

    with pytest.raises(pb.ResendPushError):
        pb.send_resend_email("k", " , ", "s", "h", "t")     # no recipient


# ── the R2 state store ──────────────────────────────────────────────────────


def test_sigv4_reproduces_the_aws_documented_vector():
    """AWS's own GET-Object example, byte for byte.

    A hand-rolled SigV4 that is "almost right" fails as 403 at the endpoint with
    nothing in the message to say which of the five canonical sections was wrong,
    so the parity is pinned against the published vector (region `us-east-1`,
    service `s3`) rather than against this implementation's own output.
    """
    import hashlib

    headers = pb.sign_v4_headers(
        method="GET", host="examplebucket.s3.amazonaws.com",
        canonical_uri="/test.txt",
        payload_hash=hashlib.sha256(b"").hexdigest(),
        access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1", service="s3",
        now=datetime.datetime(2013, 5, 24, tzinfo=datetime.UTC),
        extra_headers={"range": "bytes=0-9"})
    assert headers["Authorization"] == (
        "AWS4-HMAC-SHA256 "
        "Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_r2_store_distinguishes_an_absent_object_from_a_misconfiguration(
        monkeypatch):
    """`KeyError` means "no state yet" and NOTHING else.

    A `NoSuchBucket` 404 read as absence would relaunch the cold-start path on
    every poll — one page per tier, every 30 minutes, for as long as the typo
    lives. A partial config must fail closed at construction, not 403 per poll.
    """
    store = pb.StdlibR2Store(account_id="acct", access_key_id="ak",
                             secret_access_key="sk", bucket="/bucket/")
    assert store.host == "acct.r2.cloudflarestorage.com"
    assert store._canonical_uri("ops/provider-balance/deepseek.json") == \
        "/bucket/ops/provider-balance/deepseek.json"

    seen: list[urllib.request.Request] = []

    def one_outcome(outcome):
        def fake(request, timeout=None):
            seen.append(request)
            if isinstance(outcome, Exception):
                raise outcome
            return _Response(outcome)
        return fake

    monkeypatch.setattr("urllib.request.urlopen",
                        one_outcome(_http_error(404, "<Error><Code>NoSuchKey</Code></Error>")))
    with pytest.raises(KeyError):
        store.download("ops/provider-balance/deepseek.json")

    monkeypatch.setattr("urllib.request.urlopen",
                        one_outcome(_http_error(404, "<Error><Code>NoSuchBucket</Code></Error>")))
    with pytest.raises(pb.StorageFetchError):
        store.download("ops/provider-balance/deepseek.json")

    monkeypatch.setattr("urllib.request.urlopen", one_outcome(b'{"x": 1}'))
    store.upload("ops/provider-balance/deepseek.json", b'{"x": 1}')
    put = seen[-1]
    assert put.get_method() == "PUT"
    assert put.get_header("Authorization").startswith("AWS4-HMAC-SHA256 ")
    assert put.get_header("X-amz-content-sha256") == \
        __import__("hashlib").sha256(b'{"x": 1}').hexdigest()

    for kwargs in ({"account_id": "a"}, {"account_id": "a", "access_key_id": "b"},
                   {"account_id": "a", "access_key_id": "b",
                    "secret_access_key": "c"}):
        with pytest.raises(pb.StorageConfigError):
            pb.StdlibR2Store(**kwargs)


def test_state_round_trip_is_identical_across_the_declared_stores(monkeypatch):
    """ONE state contract: the monitor cannot tell the drivers apart.

    `StateStore` is a Protocol over `hosted_backup.BackupStorage`'s two methods, so
    the in-memory store the suite already uses, boto3's `R2Storage` (when the extra
    is installed) and the stdlib driver all have to answer the same way — a
    `KeyError` for absence, the exact bytes for a hit.
    """
    from tortoise.hosted_backup import MemoryStorage, R2Storage

    memory = MemoryStorage()
    marker = pb.state_key("deepseek")
    memory.upload(marker, b'{"episode": 2, "tiers": {}}')
    stdlib = pb.StdlibR2Store(account_id="acct", access_key_id="ak",
                             secret_access_key="sk", bucket="bucket")
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None:
                        _Response(b'{"episode": 2, "tiers": {}}'))
    for store in (memory, stdlib):
        # The read NORMALISES a partially-shaped object (that is what keeps a
        # corrupt-but-parseable R2 object from crashing the run), so the round trip
        # is asserted on what the value MEANS, not on byte equality.
        state = pb.read_balance_status(store)
        assert state["episode"] == 2
        assert state["consecutive_failures"] == 0
        assert set(state["tiers"]) == set(pb.TIER_ORDER)
        assert not any(entry["latched"] for entry in state["tiers"].values())

    empty = MemoryStorage()
    assert pb.read_balance_status(empty) is None            # cold start, not an error
    pb.write_balance_status(empty, {"episode": 3})
    stored = pb.read_balance_status(empty)
    assert stored["episode"] == 3
    assert set(stored["tiers"]) == set(pb.TIER_ORDER)

    # The boto3-backed driver is driven through a STUB client, so the parity claim
    # is a test rather than a truthiness assertion (a reviewer flagged the original
    # `assert R2Storage` as claiming coverage it did not have).

    class _StubS3:
        def __init__(self):
            self.objects: dict[str, bytes] = {}
            self.puts: list[tuple[str, bytes]] = []

        def put_object(self, Bucket, Key, Body, **kwargs):
            self.objects[Key] = Body
            self.puts.append((Key, Body))

        def get_object(self, Bucket, Key):
            if Key not in self.objects:
                raise RuntimeError(f"NoSuchKey:{Key}")
            return {"Body": io.BytesIO(self.objects[Key])}

    stub = _StubS3()
    r2 = R2Storage(endpoint_url="https://acct.r2.cloudflarestorage.com",
                   access_key_id="ak", secret_access_key="sk", bucket="bucket")
    monkeypatch.setattr(R2Storage, "_s3", lambda self: stub)
    pb.write_balance_status(r2, {"episode": 4})
    assert stub.puts and stub.puts[0][0] == pb.state_key("deepseek")
    assert json.loads(stub.puts[0][1])["episode"] == 4
    assert pb.read_balance_status(r2)["episode"] == 4


# ── the monitor ─────────────────────────────────────────────────────────────


def test_monitor_pages_both_channels_once_and_persists_the_latch():
    """The happy path end to end: two channels, one page, durable state."""
    storage = _memory_storage()
    recorder = _Recorder()
    monitor = _monitor(reading=_balance(40), storage=storage,
                       telegram=recorder.telegram, email=recorder.email)

    result = monitor.run()
    assert result.exit_code == 0
    assert result.summary["tier"] == "urgent_50"
    assert result.summary["channels"] == {"telegram": "sent", "email": "sent"}
    assert [call[0] for call in recorder.calls] == ["telegram", "email"]
    assert "URGENT" in recorder.calls[0][1]
    assert recorder.calls[1][3] == "provider-balance:deepseek:urgent_50:ep0"
    assert pb.read_balance_status(storage)["tiers"]["urgent_50"]["latched"] is True

    # The next poll at the same balance is silent (dedup), and still exits 0.
    before = len(recorder.calls)
    assert monitor.run().summary["tier"] is None
    assert len(recorder.calls) == before


def test_monitor_reports_a_partial_channel_failure_and_keeps_the_other():
    """A dead email leg must not take the page down with it."""
    storage = _memory_storage()
    telegram = _Recorder()
    email = _Recorder(exc=RuntimeError("resend down"))
    monitor = _monitor(reading=_balance(0), storage=storage,
                       telegram=telegram.telegram, email=email.email)
    result = monitor.run()
    assert result.exit_code == 1                      # loud, not silent
    assert result.summary["channels"] == {"telegram": "sent", "email": "failed"}
    assert len(telegram.calls) == 1
    # Latched on the success, and the failed leg still owes a delivery.
    state = pb.read_balance_status(storage)
    assert state["tiers"]["critical_0"]["latched"] is True
    assert state["tiers"]["critical_0"]["channels"]["email"]["sent"] is False


def test_monitor_is_blind_loudly_after_a_failure_streak_and_recovers():
    """Three consecutive unreadable polls page; recovery clears the latch.

    A monitor that stays quiet when it cannot read the balance converts "we do not
    know" into "we checked" — the exact false-assurance this exists to prevent.
    """
    storage = _memory_storage()
    recorder = _Recorder()
    error = pb.BalanceFetchError("endpoint unreachable")
    monitor = _monitor(error=error, storage=storage,
                       telegram=recorder.telegram, email=recorder.email)

    assert monitor.run().summary["status"] == "fetch_failed"
    assert recorder.calls == []                       # below the threshold
    assert monitor.run().summary["state"]["consecutive_failures"] == 2
    assert recorder.calls == []
    third = monitor.run()
    assert third.summary["status"] == "fetch_failed"
    assert third.exit_code == 1
    assert {call[0] for call in recorder.calls} == {"telegram", "email"}
    # The DeepSeek page must stay the DeepSeek page: the shared per-provider copy
    # table is exactly the shape that silently rewrote it once. Properties, not a
    # sentence, so a legitimate rewording is a decision rather than an accident.
    telegram_text = recorder.calls[0][1]
    lower = telegram_text.lower()
    assert "blind" in lower                    # the severity marker
    assert "hosted credits" in lower           # THIS provider's arm
    assert "openrouter" not in lower
    assert "key allowance" not in lower
    assert "DEEPSEEK_API_KEY" in recorder.calls[1][2]
    assert pb.read_balance_status(storage)["monitor_error"]["latched"] is True

    # Cooldown: a fourth failure inside 6 h does not page again.
    before = len(recorder.calls)
    monitor.run()
    assert len(recorder.calls) == before

    # Recovery clears the latch, so the NEXT blindness pages immediately.
    recovered = _monitor(reading=_balance(500), storage=storage,
                         telegram=recorder.telegram, email=recorder.email)
    assert recovered.run().exit_code == 0
    assert pb.read_balance_status(storage)["monitor_error"]["latched"] is False


def test_monitor_pages_immediately_on_a_credential_refusal():
    """401/403 is not transient: no streak, no waiting."""
    storage = _memory_storage()
    recorder = _Recorder()
    monitor = _monitor(error=pb.BalanceAuthError("DEEPSEEK_API_KEY refused"),
                       storage=storage, telegram=recorder.telegram,
                       email=recorder.email)
    result = monitor.run()
    assert result.summary["status"] == "auth_failed"
    assert result.exit_code == 1
    assert {call[0] for call in recorder.calls} == {"telegram", "email"}


def test_monitor_fails_closed_with_no_alert_channel():
    """No channel is a BROKEN monitor, not a green run."""
    result = _monitor(reading=_balance(0), storage=_memory_storage()).run()
    assert result.exit_code == 1
    assert result.summary["status"] == "no_channels"


def test_monitor_degrades_without_replaying_every_tier_on_an_r2_outage():
    """A broken state store must not be read as "no state yet".

    Without this, a Tier-2 outage means the cold-start path fires the deepest tier
    on EVERY poll: one page per half hour, indefinitely. The degraded arm is
    day-scoped, and a non-critical tier sends the email leg only.
    """
    error = pb.StorageFetchError("R2 GET failed: HTTP 503")
    recorder = _Recorder()

    critical = _monitor(reading=_balance(0), storage_error=error,
                        telegram=recorder.telegram, email=recorder.email).run()
    assert critical.exit_code == 1
    assert critical.summary["r2"] == "degraded"
    assert critical.summary["channels"] == {"telegram": "sent", "email": "sent"}
    email_key = recorder.calls[1][3]
    assert email_key.startswith("provider-balance:deepseek:r2-degraded-critical_0:")
    assert "0" not in recorder.calls[1][2].replace("critical_0", "")  # value-free

    recorder.calls.clear()
    warm = _monitor(reading=_balance(80), storage_error=error,
                    telegram=recorder.telegram, email=recorder.email).run()
    assert warm.exit_code == 1
    assert [call[0] for call in recorder.calls] == ["email"]

    recorder.calls.clear()
    healthy = _monitor(reading=_balance(500), storage_error=error,
                       telegram=recorder.telegram, email=recorder.email).run()
    assert healthy.exit_code == 1               # a broken store is never green
    assert recorder.calls == []


def test_dry_run_sends_nothing_and_writes_nothing():
    """The drill path: full evaluation, zero side effects."""
    storage = _memory_storage()

    def explode(*_args, **_kwargs):
        raise AssertionError("dry run must not send")

    monitor = _monitor(reading=_balance(0), storage=storage,
                       telegram=explode, email=explode, dry_run=True)
    result = monitor.run()
    assert result.exit_code == 0
    assert result.summary["dry_run"] is True
    assert result.summary["tier"] == "critical_0"
    assert result.summary["channels"] == {"telegram": "dry_run",
                                          "email": "dry_run"}
    assert pb.read_balance_status(storage) is None      # nothing written


def test_public_summary_and_logs_never_leak_credentials_or_addresses(monkeypatch):
    """This repository is PUBLIC and its Actions log is a publication.

    The summary carries metadata only (never the balance, never a recipient), and
    the scrub removes every configured credential VALUE — including a single
    address out of a comma-joined list and the Telegram bot-token URL segment.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-secret")
    monkeypatch.setenv("RESEND_API_KEY", "re_resend_secret")
    monkeypatch.setenv("BILLING_NOTIFY_TO", "ops@premiselabs.co,billing@premiselabs.co")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:AAH-secret-token")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "r2-secret-value")

    summary = pb.public_summary(pb.MonitorResult(exit_code=0, summary={
        "provider": "deepseek", "status": "low_balance", "tier": "critical_0",
        "is_available": False, "currency": "USD",
        "channels": {"telegram": "sent", "email": "sent"},
        "state": {"latched": ["critical_0"]}, "r2": "ok", "dry_run": False}))
    assert "critical_0" in summary
    for secret in ("sk-deepseek", "re_resend", "premiselabs.co", "AAH-secret",
                   "r2-secret"):
        assert secret not in summary

    blob = pb.scrub(
        "failed for ops@premiselabs.co with re_resend_secret and billing@premiselabs.co "
        "at https://api.telegram.org/bot123456:AAH-secret-token/sendMessage "
        "key=sk-deepseek-secret r2 r2-secret-value")
    for secret in ("sk-deepseek", "re_resend", "premiselabs.co", "AAH-secret",
                   "r2-secret"):
        assert secret not in blob
    assert "/bot[redacted]/" in blob


def test_the_module_imports_with_no_third_party_packages_at_all():
    """The runner contract: `python3 -m tortoise.provider_balance` must start.

    `-I -S` disables the user site AND site-packages entirely, so this fails if any
    import in the graph needs httpx (or anything else not in the stdlib). That is
    the whole reason the Telegram leg has a `urllib` fallback: the page that says
    hosted credits are gone must not depend on a package install succeeding.
    """
    python = shutil.which("python3") or sys.executable
    proc = subprocess.run(
        [python, "-I", "-S", "-c",
         "import sys; sys.path.insert(0, '.');"
         "import tortoise.provider_balance as pb, tortoise.telegram_push as tp;"
         "print('OK', tp.httpx is None)"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp"})
    assert proc.returncode == 0, proc.stderr
    assert "OK True" in proc.stdout


def test_main_wires_the_environment_and_refuses_a_bad_threshold(
        capsys, monkeypatch):
    """Entry point: the drill flag, the exit codes, and one JSON line on stdout."""
    monkeypatch.setenv(pb.DRY_RUN_ENV, "true")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-x")
    wired: dict = {}

    def fake_build_monitor(*, dry_run, provider="deepseek"):
        wired["dry_run"] = dry_run
        wired["provider"] = provider
        return _monitor(reading=_balance(500), storage=_memory_storage(),
                        dry_run=dry_run)

    original = pb.build_monitor
    pb.build_monitor = fake_build_monitor
    try:
        assert pb.main([]) == 0
        assert wired["dry_run"] is True
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["provider"] == "deepseek" and printed["dry_run"] is True

        def refuse(*, dry_run, provider="deepseek"):
            raise pb.ConfigurationError("bad tiers")

        pb.build_monitor = refuse
        assert pb.main([]) == 2
        assert json.loads(capsys.readouterr().out.strip())["status"] == "config_error"
    finally:
        pb.build_monitor = original

    # The production wiring reads the same env names the workflow binds.
    for name, value in (("TELEGRAM_BOT_TOKEN", "tok-abcdefgh"),
                       ("TELEGRAM_CHAT_ID", "42"),
                       ("RESEND_API_KEY", "re_x"),
                       ("BILLING_NOTIFY_TO", "a@example.com, b@example.com"),
                       ("R2_ACCOUNT_ID", "acct"), ("R2_ACCESS_KEY_ID", "ak"),
                       ("R2_SECRET_ACCESS_KEY", "sk"), ("R2_BUCKET", "bucket")):
        monkeypatch.setenv(name, value)
    monitor = pb.build_monitor(dry_run=True)
    assert monitor.available_channels == ("telegram", "email")
    assert isinstance(monitor.storage, pb.StdlibR2Store)


# ── review round 1: the drill envelope, channel reporting, abandonment ──────


def test_dry_run_does_not_touch_state_even_when_the_balance_cannot_be_read():
    """The DRILL's whole promise: evaluate, and mutate nothing.

    The documented drill is `workflow_dispatch(dry_run: true)` after rotating a
    credential — i.e. the exact input where the fetch FAILS. The failure path used
    to persist `consecutive_failures` (and latch `monitor_error`) unconditionally,
    so three drills advanced the streak to the paging threshold and the next REAL
    poll paged "the monitor is BLIND" one failure early. Measured before the fix:
    three dry-run drills persisted 1 → 2 → 3.
    """
    storage = _memory_storage()
    for exc in (pb.BalanceFetchError("unreachable"), pb.BalanceAuthError("no key"),
                pb.BalanceAuthError("no key")):
        monitor = _monitor(error=exc, storage=storage, dry_run=True)
        result = monitor.run()
        assert result.exit_code == 1                  # a blind drill is not "ok"
        assert result.summary["dry_run"] is True
    assert pb.read_balance_status(storage) is None, (
        "a dry run wrote R2 state — the drill mutated the production ratchet")

    # …and a dry run that CAN read does not write either.
    monitor = _monitor(reading=_balance(40), storage=storage, dry_run=True)
    monitor.run()
    assert pb.read_balance_status(storage) is None


def test_a_clean_run_reports_configured_channels_not_absent_ones():
    """`not_configured` must mean "no credentials", never "nothing happened".

    A green run used to print both channels as `not_configured` (the map was
    initialised to it and only overwritten on a delivery), which reads as a deaf
    monitor beside `status: ok` — the exact false impression the fail-closed arm
    exists to prevent.
    """
    recorder = _Recorder()
    clean = _monitor(reading=_balance(500), storage=_memory_storage(),
                     telegram=recorder.telegram, email=recorder.email).run()
    assert clean.summary["status"] == "ok"
    assert clean.summary["channels"] == {"telegram": "configured",
                                          "email": "configured"}
    assert recorder.calls == []

    deaf = _monitor(reading=_balance(500), storage=_memory_storage()).run()
    assert deaf.summary["channels"] == {"telegram": "not_configured",
                                        "email": "not_configured"}
    assert deaf.exit_code == 1

    # No reading at all: `unlimited` is UNKNOWN (None), never False — a False here
    # would assert "capped" about a key the poll never read.
    unread = _monitor(error=pb.BalanceFetchError("unreachable"),
                      storage=_memory_storage()).run()
    assert unread.summary["unlimited"] is None


def test_an_abandoned_channel_keeps_the_run_red():
    """A permanently dead leg is a DURABLE fact: it must not go green after 6 tries.

    The retry cap is bounded on purpose (the OTHER leg already delivered), but the
    run's non-zero exit was the only thing keeping the failure visible — and it
    disappeared with the last attempt, so the monitor reported a green run for ever
    while its Telegram channel was dead.
    """
    storage = _memory_storage()
    good = _Recorder()
    dead = _Recorder(email_ok=False)
    monitor = _monitor(reading=_balance(90), storage=storage,
                       telegram=good.telegram, email=dead.email)
    for _ in range(pb.MAX_CHANNEL_ATTEMPTS):
        assert monitor.run().exit_code == 1
    state = pb.read_balance_status(storage)
    record = state["tiers"]["warn_100"]["channels"]["email"]
    assert record["sent"] is False and record["attempts"] == pb.MAX_CHANNEL_ATTEMPTS

    result = monitor.run()
    assert result.exit_code == 1, (
        "the run went green once the dead channel was abandoned — nothing would "
        "ever report the broken leg again")
    assert result.summary["channels"]["email"] == "abandoned"
    assert result.summary["channels"]["telegram"] == "configured"
    assert len(good.calls) == 1        # the delivered leg was never re-sent


def test_degraded_email_is_day_deduped_and_telegram_repeats_truthfully():
    """Pin BOTH halves of the R2-outage cadence, so neither can drift silently.

    With the store down there is no memory, so the only dedupe that exists is
    Resend's own 24 h idempotency cache — which means the email key must be STABLE
    across polls (a moving key would page 48 times a day), while the Telegram page
    genuinely repeats. The docs now say exactly that; this keeps them true.
    """
    error = pb.StorageFetchError("R2 GET failed: HTTP 503")
    recorder = _Recorder()
    first = _monitor(reading=_balance(0), storage_error=error,
                     telegram=recorder.telegram, email=recorder.email).run()
    second = _monitor(reading=_balance("0.00"), storage_error=error,
                      telegram=recorder.telegram, email=recorder.email).run()
    for result in (first, second):
        assert result.exit_code == 1
        assert result.summary["channels"] == {"telegram": "sent", "email": "sent"}
    email_calls = [call for call in recorder.calls if call[0] == "email"]
    assert len(email_calls) == 2
    assert email_calls[0][3] == email_calls[1][3], (
        "two degraded polls used different idempotency keys — Resend would send a "
        "second email instead of deduping it")
    assert "r2-degraded-critical_0" in email_calls[0][3]
    telegram_calls = [call for call in recorder.calls if call[0] == "telegram"]
    assert len(telegram_calls) == 2, (
        "the documented behaviour is that the Telegram page REPEATS while R2 is "
        "down (there is nowhere to remember it); if that changes, change the "
        "module docstring and the runbook too")


def test_a_retried_page_does_not_assert_a_stale_balance():
    """A retry names the frozen reading as a PAST one.

    The retry keeps the first reading (that is what keeps the payload — and so the
    idempotency key — stable) but a present-tense "remaining: USD 40" printed two
    polls later is a page asserting something that may no longer be true. Same
    payload, honest tense.
    """
    recorder = _Recorder(telegram_ok=False, email_ok=True)
    storage = _memory_storage()
    # First poll: telegram fails, email succeeds → the tier latches, telegram owes.
    monitor = _monitor(reading=_balance(40), storage=storage,
                       telegram=recorder.telegram, email=recorder.email)
    assert monitor.run().exit_code == 1
    recorder.telegram_ok = True

    # Still inside the urgent band (45 < 50, and below the 55 re-arm line), so the
    # owed leg is retried with the FROZEN 40 — and says so.
    retry = _monitor(reading=_balance(45), storage=storage,
                     telegram=recorder.telegram, email=recorder.email).run()
    assert retry.summary["tier"] == "urgent_50"
    text = [call[1] for call in recorder.calls if call[0] == "telegram"][-1]
    assert "when first detected" in text
    assert "remaining: USD 40" not in text

    # A RECOVERED tier sends nothing at all: re-arm runs BEFORE the retry, so a
    # page about a condition that no longer holds is dropped rather than replayed.
    recorder.calls.clear()
    recovered = _monitor(reading=_balance(500), storage=storage,
                         telegram=recorder.telegram, email=recorder.email).run()
    assert recovered.summary["tier"] is None
    assert recorder.calls == []


def test_a_deeper_breach_is_not_queued_behind_a_shallower_retry():
    """Escalation must not wait for a retry to finish.

    With retries first, a latched `warn_100` whose email leg still owed a delivery
    occupied the alert slot poll after poll, so a balance that had already fallen
    to `$0` (with the provider refusing everything) kept receiving stale WARNING
    retries and the CRITICAL page arrived up to `MAX_CHANNEL_ATTEMPTS-1` polls
    (~2.5 h) late — longest exactly when a channel is failing, i.e. when the real
    page matters most.
    """
    recorder = _Recorder(telegram_ok=True, email_ok=False)
    storage = _memory_storage()
    # $90 → warn latched; the email leg keeps failing so it owes a delivery.
    assert _monitor(reading=_balance(90), storage=storage,
                    telegram=recorder.telegram, email=recorder.email).run().exit_code == 1
    # The provider now refuses everything: the deepest tier must fire THIS poll.
    result = _monitor(reading=_balance(0, available=False), storage=storage,
                      telegram=recorder.telegram, email=recorder.email).run()
    assert result.summary["tier"] == "critical_0", (
        "the CRITICAL page queued behind a stale warning retry")
    # …and the superseded warning never sends its stale retry AFTERWARDS. The
    # email leg must be REPAIRED here — otherwise the CRITICAL tier is itself
    # always pending and always wins the slot, so a stale warn_100 retry could
    # never surface and this assertion would pass with `_satisfy_channels` deleted
    # (mutation-verified). With both legs healthy, the only way warn_100 can page
    # again is the missing supersede.
    recorder.email_ok = True
    seen = len(recorder.calls)
    later = _monitor(reading=_balance(0, available=False), storage=storage,
                     telegram=recorder.telegram, email=recorder.email).run()
    assert later.summary["tier"] in (None, "critical_0")
    # …and one poll further, where a non-superseded warning would actually surface
    # (with `_satisfy_channels` deleted the stale WARNING is sent on this poll —
    # mutation-verified).
    _monitor(reading=_balance(0, available=False), storage=storage,
             telegram=recorder.telegram, email=recorder.email).run()
    stale = [call for call in recorder.calls[seen:]
             if (call[0] == "telegram" and "WARNING" in call[1])
             or (call[0] == "email" and "WARNING" in call[1])]
    assert stale == [], (
        "a stale WARNING retry was sent after the CRITICAL page — the two would "
        f"contradict each other in the operator's channel ({stale})")
    assert later.summary["tier"] != "warn_100"


def test_abandonment_is_cleared_by_a_repaired_channel():
    """A repaired credential must be noticed WITHOUT editing R2 by hand.

    A terminal latch would mean the monitor stays red for ever and never delivers
    on that channel again for the tier — and the only escapes (a re-arm weeks away,
    or hand-deleting the state object) are undocumented operator archaeology. The
    cap throttles; it does not bury.
    """
    storage = _memory_storage()
    good = _Recorder()
    dead = _Recorder(email_ok=False)
    monitor = _monitor(reading=_balance(90), storage=storage,
                       telegram=good.telegram, email=dead.email)
    for _ in range(pb.MAX_CHANNEL_ATTEMPTS + 1):
        monitor.run()
    abandoned = _monitor(reading=_balance(90), storage=storage,
                         telegram=good.telegram, email=dead.email).run()
    assert abandoned.summary["channels"]["email"] == "abandoned"
    assert abandoned.summary["status"] == "channel_abandoned", (
        "the published summary said status=ok beside channels.email=abandoned")

    # Repair the channel: the next probe window delivers and the run goes green.
    repaired = _Recorder(email_ok=True)
    delivered = None
    for _ in range(pb.ABANDONED_REPROBE_EVERY):
        result = _monitor(reading=_balance(90), storage=storage,
                          telegram=good.telegram, email=repaired.email).run()
        if result.summary["channels"]["email"] == "sent":
            delivered = result
            break
    assert delivered is not None, (
        "a repaired channel was never given another chance — the abandonment was "
        "terminal")
    assert delivered.exit_code == 0
    assert delivered.summary["channels"]["email"] == "sent"
    assert "abandoned" not in delivered.summary["channels"].values()


def test_a_corrupt_but_parseable_state_takes_the_cold_start_path():
    """Field-level corruption must not crash the run, and must not wedge it.

    `json.loads` proves the object PARSES, not that its fields mean anything: a
    tier with `initial_balance: "n/a"` raises in `Decimal`, a channel with
    `attempts: "n/a"` raises in `int()` — and `main()` does not wrap `run()`, so
    the failure was a traceback instead of the documented cold-start
    re-evaluation, with the corrupt object left in place for ever because nothing
    ever rewrote it.
    """
    storage = _memory_storage()
    storage.upload(pb.state_key("deepseek"), json.dumps({
        "provider": "deepseek", "currency": "USD", "episode": "not-a-number",
        "consecutive_failures": None,
        "tiers": {
            "warn_100": {"latched": True, "initial_balance": "not-a-number",
                         "channels": {"email": {"sent": False, "attempts": "n/a"},
                                      "telegram": "garbage"}},
            "urgent_50": "garbage",
        },
    }).encode())
    recorder = _Recorder()
    result = _monitor(reading=_balance(40), storage=storage,
                      telegram=recorder.telegram, email=recorder.email).run()
    assert result.exit_code == 0
    assert result.summary["tier"] == "urgent_50"
    repaired = pb.read_balance_status(storage)
    assert repaired["episode"] == 0
    assert repaired["tiers"]["urgent_50"]["initial_balance"] == "40"


def test_a_never_latched_tier_is_still_throttled_and_still_reported():
    """With BOTH legs dead the tier never latches — and must still be bounded.

    `record_delivery` latches only on a success, so a tier whose page fails on
    every channel stays unlatched; when the poll clock advanced only for LATCHED
    tiers its `attempts` was pinned at 1 and the cap never engaged: two requests
    per poll, for ever, with `abandoned` unreachable (measured: 12 polls → 12+12
    requests). The clock now advances for an ACTIVATED tier too, so the same bound
    and the same re-probe apply, and the summary reports the abandonment.
    """
    storage = _memory_storage()
    dead = _Recorder(telegram_ok=False, email_ok=False)
    monitor = _monitor(reading=_balance(0), storage=storage,
                       telegram=dead.telegram, email=dead.email)
    for _ in range(pb.MAX_CHANNEL_ATTEMPTS + 1):
        assert monitor.run().exit_code == 1
    attempts = pb.read_balance_status(storage)["tiers"]["critical_0"]["channels"]
    assert attempts["telegram"]["attempts"] > 1, (
        "the poll clock did not advance for an activated-but-unlatched tier — the "
        "retry cap can never engage")
    result = monitor.run()
    assert result.summary["status"] == "channel_abandoned"
    assert result.summary["channels"] == {"telegram": "abandoned",
                                          "email": "abandoned"}
    assert result.exit_code == 1
    # The repeat is worded as a REPEAT (a present-tense figure can be stale, and
    # the footer's "no repeat page" promise would be false on a poll that repeats).
    text = [call[1] for call in dead.calls if call[0] == "telegram"][-1]
    assert "when first detected" in text
    assert "no repeat page while the balance stays" not in text


def test_a_new_page_after_recovery_uses_a_new_idempotency_key():
    """`episode` exists for ONE thing: making a new page a new key.

    An activated-but-unlatched tier is cleared on recovery; if that clear left the
    episode alone, the NEXT breach of the same tier reused the key of the attempt
    that never landed. Where that attempt had actually been accepted with its 2xx
    lost (indistinguishable from a rejection in `_deliver`), Resend's 24 h cache
    would 409 the new page, `_deliver` would read that as delivered, and the run
    would report `sent` while the operator kept only the old page.
    """
    storage = _memory_storage()
    dead = _Recorder(telegram_ok=False, email_ok=False)
    monitor = _monitor(reading=_balance(90), storage=storage,
                       telegram=dead.telegram, email=dead.email)
    first = monitor.run()
    assert first.summary["tier"] == "warn_100"
    first_key = [call[3] for call in dead.calls if call[0] == "email"][-1]

    healthy = _Recorder()
    _monitor(reading=_balance(200), storage=storage,
             telegram=healthy.telegram, email=healthy.email).run()
    fresh = _monitor(reading=_balance(70), storage=storage,
                     telegram=healthy.telegram, email=healthy.email).run()
    assert fresh.summary["tier"] == "warn_100"
    new_key = [call[3] for call in healthy.calls if call[0] == "email"][-1]
    assert new_key != first_key, (
        f"the post-recovery page reused {first_key} — a Resend 24 h cache hit would "
        "report a delivery that never happened")


def test_the_summary_says_when_the_state_was_cold():
    """`cold_start` must describe the monitor's READ, not `evaluate`'s argument."""
    storage = _memory_storage()
    recorder = _Recorder()
    cold = _monitor(reading=_balance(500), storage=storage,
                    telegram=recorder.telegram, email=recorder.email).run()
    assert cold.summary["state"]["cold_start"] is True

    warm = _monitor(reading=_balance(500), storage=storage,
                    telegram=recorder.telegram, email=recorder.email).run()
    assert warm.summary["state"]["cold_start"] is False


def test_a_removed_credential_is_not_an_abandoned_channel():
    """Un-configuring a leg is a DECISION, not a broken channel.

    `_abandoned_channels` scanned both channels while the poll clock only advanced
    the configured ones, so a channel abandoned and then switched off could never
    reach a probe point: permanently red, with a log line telling the operator to
    repair something they deliberately turned off.
    """
    storage = _memory_storage()
    # Telegram delivers (so the tier latches and Telegram is satisfied); only the
    # email leg is broken, and it is the one that then gets switched off.
    dead = _Recorder(telegram_ok=True, email_ok=False)
    monitor = _monitor(reading=_balance(90), storage=storage,
                       telegram=dead.telegram, email=dead.email)
    for _ in range(pb.MAX_CHANNEL_ATTEMPTS + 2):
        monitor.run()
    assert "abandoned" in _monitor(reading=_balance(90), storage=storage,
                                   telegram=dead.telegram,
                                   email=dead.email).run().summary["channels"].values()

    # The operator removes the email credential: the remaining leg carries it, and
    # the deliberately-disabled channel must NOT read as a broken one for ever.
    quiet = _Recorder()
    result = _monitor(reading=_balance(90), storage=storage,
                      telegram=quiet.telegram, email=None).run()
    assert result.summary["channels"]["email"] == "not_configured"
    assert result.summary["status"] == "ok"
    assert result.exit_code == 0


def test_a_truthy_string_is_not_a_delivery_and_nan_is_not_a_balance():
    """Two semantic corruptions that read as healthy.

    `sent: "no"` is the OPPOSITE of delivered but is truthy, so it suppressed the
    owed page and the run reported ok; `initial_balance: "NaN"` passed the parse
    check (Decimal accepts it) and produced a page reading "USD NaN". Both are
    field-level corruption in a state object that parses.
    """
    # (a) `sent: "no"` on a REAL latched tier: the string is the opposite of
    # delivered, so the owed page must still go out.
    storage = _memory_storage()
    storage.upload(pb.state_key("deepseek"), json.dumps({
        "provider": "deepseek", "currency": "USD", "episode": 1,
        "tiers": {
            "warn_100": {"latched": True, "initial_balance": "90",
                         "channels": {"telegram": {"sent": "no", "attempts": 3},
                                      "email": {"sent": "no", "attempts": 3}}},
        },
    }).encode())
    recorder = _Recorder()
    result = _monitor(reading=_balance(90), storage=storage,
                      telegram=recorder.telegram, email=recorder.email).run()
    assert result.summary["channels"]["telegram"] == "sent", (
        'sent: "no" was read as delivered — the owed page was suppressed')

    # (b) a non-finite frozen reading must never reach the body (latched or not).
    for latched in (True, False):
        storage = _memory_storage()
        storage.upload(pb.state_key("deepseek"), json.dumps({
            "provider": "deepseek", "currency": "USD", "episode": 1,
            "tiers": {"warn_100": {"latched": latched, "initial_balance": "NaN",
                                   "channels": {"telegram": {"sent": False,
                                                             "attempts": 3},
                                                "email": {"sent": False,
                                                          "attempts": 3}}}},
        }).encode())
        recorder = _Recorder()
        result = _monitor(reading=_balance(90), storage=storage,
                          telegram=recorder.telegram, email=recorder.email).run()
        assert result.summary["tier"] == "warn_100"
        assert all("NaN" not in call[1] for call in recorder.calls
                   if call[0] == "telegram")


def test_a_never_latched_tier_is_cleared_when_the_balance_recovers():
    """Full recovery clears an ACTIVATED-but-unlatched tier too.

    The clock fix made "activated" (`initial_balance is not None`) a durable
    marker, but the re-arm loop only cleared LATCHED tiers — so a tier whose page
    failed on every channel kept its frozen reading and its exhausted clock past
    the condition. Measured consequence: `status: channel_abandoned`, exit 1, on
    5 polls of every 6 FOR EVER after the balance recovered with both legs
    repaired, and a genuinely new breach of that tier silent until the old clock's
    next probe.
    """
    storage = _memory_storage()
    dead = _Recorder(telegram_ok=False, email_ok=False)
    monitor = _monitor(reading=_balance(90), storage=storage,
                       telegram=dead.telegram, email=dead.email)
    for _ in range(pb.MAX_CHANNEL_ATTEMPTS + 2):
        monitor.run()
    assert "abandoned" in monitor.run().summary["channels"].values()

    # Recovered above threshold + hysteresis, both legs healthy again.
    healthy = _Recorder()
    recovered = _monitor(reading=_balance(200), storage=storage,
                         telegram=healthy.telegram, email=healthy.email).run()
    assert recovered.exit_code == 0
    assert recovered.summary["status"] == "ok"
    assert pb.read_balance_status(storage)["tiers"]["warn_100"]["initial_balance"] \
        is None

    # …and a NEW breach of that same tier pages on the very poll it happens.
    fresh = _monitor(reading=_balance(70), storage=storage,
                     telegram=healthy.telegram, email=healthy.email).run()
    assert fresh.summary["tier"] == "warn_100"
    assert fresh.summary["channels"] == {"telegram": "sent", "email": "sent"}


def test_an_unlatched_nan_reading_never_reaches_the_page():
    """The frozen amount is validated whether or not the tier latched."""
    storage = _memory_storage()
    storage.upload(pb.state_key("deepseek"), json.dumps({
        "provider": "deepseek", "currency": "USD", "episode": 1,
        "tiers": {"warn_100": {"latched": False, "superseded": False,
                               "initial_balance": "NaN",
                               "channels": {"telegram": {"sent": False,
                                                         "attempts": 3},
                                            "email": {"sent": False,
                                                      "attempts": 3}}}},
    }).encode())
    recorder = _Recorder()
    result = _monitor(reading=_balance(90), storage=storage,
                      telegram=recorder.telegram, email=recorder.email).run()
    assert all("NaN" not in call[1] for call in recorder.calls if call[0] == "telegram")
    assert result.summary["tier"] == "warn_100"


def test_the_fetch_failure_summary_reports_every_channel(monkeypatch):
    """`not_configured` must mean the same thing on every summary path.

    `_on_fetch_failure` initialised `channels` to `{}` and then rebuilt it from
    whatever had been paged, so a 401 with no credentials summarised as
    `channels: {}` — the empty map the round-1 fix removed elsewhere.
    """
    error = pb.BalanceAuthError("no key")
    deaf = _monitor(error=error, storage=_memory_storage()).run()
    assert deaf.summary["channels"] == {"telegram": "not_configured",
                                        "email": "not_configured"}
    assert deaf.exit_code == 1

    # No reading at all: `unlimited` is UNKNOWN (None), never False — a False here
    # would assert "capped" about a key the poll never read.
    unread = _monitor(error=pb.BalanceFetchError("unreachable"),
                      storage=_memory_storage()).run()
    assert unread.summary["unlimited"] is None

    recorder = _Recorder()
    half = _monitor(error=error, storage=_memory_storage(),
                    telegram=recorder.telegram).run()
    assert half.summary["channels"] == {"telegram": "sent",
                                        "email": "not_configured"}

    dry = _monitor(error=error, storage=_memory_storage(),
                   telegram=recorder.telegram, email=recorder.email,
                   dry_run=True).run()
    assert dry.summary["channels"] == {"telegram": "dry_run", "email": "dry_run"}


# ── #16060: the OpenRouter backup key allowance ─────────────────────────────
#
# The owner decision (daniel-ospina/tortoise#16060, 2026-12-13) puts a WARNING at
# $100 and an URGENT alert at $50 of REMAINING KEY ALLOWANCE, read from the
# existing inference key. Account credits, a management key and the runtime
# PROVIDER_BILLING_EXHAUSTED incident are explicitly out of scope. These tests
# exercise that as one behaviour: one allowance walk, two isolated providers, one
# CLI selection, one workflow, and a drill that must not send or write.

#: The documented `GET /api/v1/key` body (OpenRouter API docs, verified 2026-12-13):
#: `limit` and `limit_remaining` are `number | null`, and BOTH are null on an
#: unlimited key. `limit_reset` names the window (`monthly` for the hosted key).
_OPENROUTER_KEY = {"data": {
    "label": "sk-or-v1-...6ed", "is_management_key": False,
    "limit": 500, "limit_reset": "monthly", "limit_remaining": 99.5,
    "usage": 400.5, "usage_monthly": 400.5, "is_free_tier": False,
}}


def _openrouter_reading(amount, *, unlimited=False, cap=None):
    return pb.ProviderBalance("openrouter", "USD", Decimal(str(amount)), True,
                              unlimited=unlimited,
                              allowance_cap=None if cap is None
                              else Decimal(str(cap)))


def _openrouter_monitor(*, reading=None, error=None, storage=None,
                        storage_error=None, telegram=None, email=None,
                        dry_run=False, now=None):
    return pb.BalanceMonitor(
        thresholds=pb.Thresholds.from_env(pb.PROVIDER_OPENROUTER),
        fetcher=_Fetcher(reading, error), storage=storage,
        storage_error=storage_error, sender_telegram=telegram,
        sender_email=email, dry_run=dry_run, provider=pb.PROVIDER_OPENROUTER,
        now=now)


def test_the_provider_tables_are_one_closed_set():
    """A provider is declared everywhere or nowhere.

    `PROVIDERS` makes a `--provider` value legal; the threshold and copy tables
    must move with it. An unknown provider is REFUSED by every selector, never
    rendered with DeepSeek's labels or that account's copy.
    """
    assert set(pb.PROVIDERS) == set(pb.PROVIDER_THRESHOLD_ENVS) == \
        set(pb._PROVIDER_COPY) == set(pb._TIER_LABELS)
    for selector in (pb._copy, lambda p: pb._tier_label("warn_100", p),
                     lambda p: pb.Thresholds.from_env(p)):
        with pytest.raises(pb.ConfigurationError):
            selector("gemini")
    # The pure seam names the poll's provider, not the reading's.
    state = pb.evaluate(_balance(500), _thresholds(), None, provider="openrouter")
    assert state.state["provider"] == "openrouter"


def test_openrouter_reads_remaining_allowance_and_never_invents_a_cap():
    """R1 — finite, explicit-null and malformed answers are different things.

    An unlimited key (`limit` and `limit_remaining` both null) is HEALTHY and must
    never page, while a finite cap whose remaining value is missing is NOT
    "unlimited": treating it as such would silently disarm the monitor on exactly
    the decimal the owner decision cares about.
    """
    finite = pb.parse_openrouter_key_payload(_OPENROUTER_KEY)
    assert (finite.provider, finite.total_balance, finite.currency,
            finite.unlimited) == ("openrouter", Decimal("99.5"), "USD", False)
    assert finite.allowance_cap == Decimal("500")

    # A finite remainder with NO cap is refused in BOTH spellings (explicit null and
    # absent): the cap is what decides when the tier can RE-ARM, so guessing it
    # either disarms a latch for ever or re-pages every poll. With the remainder
    # null too, the pair is the documented unlimited one.
    for no_cap in ({"data": {"limit": None, "limit_remaining": 42}},
                   {"data": {"limit_remaining": 42}}):
        with pytest.raises(pb.BalanceFetchError):
            pb.parse_openrouter_key_payload(no_cap)
    assert pb.parse_openrouter_key_payload(
        {"data": {"limit_remaining": None}}).unlimited is True
    # A negative remainder is a real (overspent) reading, not a parse error.
    assert pb.parse_openrouter_key_payload(
        {"data": {"limit": 500, "limit_remaining": -3}}).total_balance == \
        Decimal("-3")

    unlimited = pb.parse_openrouter_key_payload(
        {"data": {"limit": None, "limit_remaining": None}})
    assert unlimited.unlimited is True and unlimited.is_available is True
    assert [tier for tier in pb.TIER_ORDER
            if pb.tier_breached(tier, unlimited,
                                pb.Thresholds.from_env("openrouter"))] == []
    # …but a reading that ALSO says the provider cannot serve is still critical:
    # `is_available` is authoritative, so `unlimited` cannot mask a serving stop.
    stopped = pb.ProviderBalance("openrouter", "USD", Decimal("0"), False,
                                 unlimited=True)
    assert pb.tier_breached(pb.TIER_CRITICAL, stopped,
                            pb.Thresholds.from_env("openrouter")) is True

    # The endpoint is documented as USD only; a different label would mislabel the
    # figure instead of selecting anything (the DeepSeek leg refuses the same way).
    with pytest.raises(pb.BalanceFetchError):
        pb.parse_openrouter_key_payload(_OPENROUTER_KEY, currency="EUR")
    with pytest.raises(pb.ConfigurationError), pytest.MonkeyPatch.context() as patch:
        patch.setenv(pb.OPENROUTER_CURRENCY_ENV, "EUR")
        pb.Thresholds.from_env("openrouter")

    # A finite cap with a null remainder is INCONSISTENT: the two documented null
    # cases are together, so this one cannot be read as unlimited.
    with pytest.raises(pb.BalanceFetchError):
        pb.parse_openrouter_key_payload({"data": {"limit": 500,
                                                  "limit_remaining": None}})

    for broken in ({}, {"data": None}, {"data": []},
                   {"data": {}},                       # no field at all: not "unlimited"
                   {"data": {"limit": 5}},             # cap but no remainder
                   {"data": {"limit": 5, "limit_remaining": "nope"}},
                   {"data": {"limit": 5, "limit_remaining": "NaN"}},
                   {"data": {"limit": 5, "limit_remaining": True}},
                   {"data": {"limit": "nope", "limit_remaining": 5}},
                   [1, 2, 3]):
        with pytest.raises(pb.BalanceFetchError):
            pb.parse_openrouter_key_payload(broken)


def test_openrouter_fetcher_reads_the_key_endpoint_and_classifies_failures(
        monkeypatch):
    """The transport boundary: URL, bearer, and refusal-vs-transient.

    401/403 must be `BalanceAuthError` (pages immediately, names the credential to
    fix) and everything else transient — and no error text may carry the key.
    """
    seen: dict = {}

    def ok(request, timeout=None):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        return _Response(_OPENROUTER_KEY)

    monkeypatch.setattr("urllib.request.urlopen", ok)
    reading = pb.OpenRouterBalanceFetcher("sk-or-test-key").fetch()
    assert seen == {"url": pb.OPENROUTER_KEY_URL,
                    "auth": "Bearer sk-or-test-key"}
    assert reading.total_balance == Decimal("99.5")

    for code in (401, 403):
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda request, timeout=None, code=code: (_ for _ in ()).throw(
                _http_error(code, '{"error":"bad key"}')))
        with pytest.raises(pb.BalanceAuthError) as refused:
            pb.OpenRouterBalanceFetcher("sk-or-test-key").fetch()
        assert "OPENROUTER_API_KEY" in str(refused.value)
        assert "sk-or-test-key" not in str(refused.value)

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout=None: (_ for _ in ()).throw(
            urllib.error.URLError("timed out")))
    with pytest.raises(pb.BalanceFetchError) as transient:
        pb.OpenRouterBalanceFetcher("sk-or-test-key").fetch()
    assert not isinstance(transient.value, pb.BalanceAuthError)

    with pytest.raises(pb.BalanceAuthError) as missing:
        pb.OpenRouterBalanceFetcher("").fetch()
    assert "OPENROUTER_API_KEY" in str(missing.value)


def test_openrouter_allowance_pages_at_100_and_50_once_then_rearms():
    """The owner decision, as one walk through the real monitor.

    $150 → $99 pages warning; staying low is silent; $45 pages urgent (the shallower
    tier is superseded, not fired late); a monthly top-up re-arms both; the next
    descent pages again with a NEW delivery identifier. The page says key
    allowance, never the account balance.
    """
    storage = _memory_storage()
    recorder = _Recorder()

    def poll(amount, *, unlimited=False):
        before = len(recorder.calls)
        result = _openrouter_monitor(
            reading=_openrouter_reading(amount, unlimited=unlimited),
            storage=storage, telegram=recorder.telegram,
            email=recorder.email).run()
        return result, recorder.calls[before:]

    result, calls = poll(150)
    assert result.summary["tier"] is None and calls == []
    assert result.summary["unlimited"] is False     # the healthy path reports it

    result, calls = poll(100)                   # the line is "BELOW $100", strictly
    assert result.summary["tier"] is None and calls == []

    result, calls = poll(99)
    assert result.summary["tier"] == "warn_100"
    assert [call[0] for call in calls] == ["telegram", "email"]
    # The TIER LABEL itself must name the key allowance: the owner decision forbids
    # an operator mistaking this for the prepaid account balance. Asserted as the
    # property (which figure, which severity), not a sentence that a legitimate
    # rewording would redden.
    warn_line = calls[0][1].splitlines()[0]
    assert warn_line.startswith("[provider-balance] WARNING")
    assert "OpenRouter backup key allowance" in warn_line
    assert "hosted LLM credits" not in warn_line
    assert "remaining: USD" not in calls[0][1]
    assert "not the prepaid account balance" in calls[0][1]
    first_key = calls[1][3]
    assert first_key.startswith("provider-balance:openrouter:warn_100:ep")

    result, calls = poll(80)                    # latched: silent, still green
    assert result.summary["tier"] is None and calls == [] and result.exit_code == 0

    result, calls = poll(45)                    # jump-skip to urgent
    assert result.summary["tier"] == "urgent_50"
    urgent_line = calls[0][1].splitlines()[0]
    assert urgent_line.startswith("[provider-balance] URGENT")
    assert "OpenRouter backup key allowance" in urgent_line
    assert "hosted LLM credits" not in urgent_line
    assert [call[0] for call in calls] == ["telegram", "email"]

    result, calls = poll(30)                    # still inside urgent: silent
    assert result.summary["tier"] is None and calls == []

    result, calls = poll(120)                   # monthly top-up: re-arms both
    assert result.summary["tier"] is None and calls == []
    # The SET of re-armed tiers is the behaviour; the clear loop's iteration order
    # is not contractual.
    assert sorted(result.summary["state"]["cleared"]) == ["urgent_50", "warn_100"]

    result, calls = poll(95)                    # next descent pages again
    assert result.summary["tier"] == "warn_100"
    assert calls[1][3] != first_key

    result, calls = poll(0)                     # allowance exhausted
    assert result.summary["tier"] == "critical_0"
    critical_line = calls[0][1].splitlines()[0]
    assert critical_line.startswith("[provider-balance] CRITICAL")
    assert "OpenRouter backup key allowance" in critical_line

    # A cap removed (or a key swapped) reports UNLIMITED, and every stale latch is
    # cleared: leaving one latched would dedupe the next real descent into silence.
    result, calls = poll(0, unlimited=True)
    assert result.summary["unlimited"] is True
    assert result.summary["state"]["latched"] == []
    assert "critical_0" in result.summary["state"]["cleared"]
    assert calls == []

    # Its own private state object; the DeepSeek object is untouched and absent.
    assert storage.list("ops/provider-balance/") == [
        "ops/provider-balance/openrouter.json"]
    state = pb.read_balance_status(storage, pb.PROVIDER_OPENROUTER)
    assert state["provider"] == "openrouter"
    assert pb.read_balance_status(storage, pb.PROVIDER_DEEPSEEK) is None


def test_provider_polls_are_isolated_and_one_failure_cannot_suppress_the_other():
    """R2 — two providers, two objects, two identifiers, independent outcomes.

    Both crossing at once must both page; a DeepSeek credential failure must not
    touch the OpenRouter state (and vice versa); a monthly reset is per provider.
    """
    storage = _memory_storage()
    deepseek, openrouter = _Recorder(), _Recorder()

    ds = _monitor(reading=_balance(40), storage=storage,
                  telegram=deepseek.telegram, email=deepseek.email)
    orx = _openrouter_monitor(reading=_openrouter_reading(45), storage=storage,
                              telegram=openrouter.telegram,
                              email=openrouter.email)
    assert ds.run().summary["tier"] == "urgent_50"
    assert orx.run().summary["tier"] == "urgent_50"
    assert {call[0] for call in deepseek.calls} == {"telegram", "email"}
    assert {call[0] for call in openrouter.calls} == {"telegram", "email"}
    assert all(":deepseek:" in call[3] for call in deepseek.calls
               if call[0] == "email")
    assert all(":openrouter:" in call[3] for call in openrouter.calls
               if call[0] == "email")
    assert sorted(storage.list("ops/provider-balance/")) == [
        "ops/provider-balance/deepseek.json",
        "ops/provider-balance/openrouter.json"]

    # The DeepSeek key is revoked: that poll fails loudly and pages, while the
    # OpenRouter poll still runs on its own state (latched → silent, green).
    revoked = _monitor(error=pb.BalanceAuthError("DEEPSEEK_API_KEY refused"),
                       storage=storage, telegram=deepseek.telegram,
                       email=deepseek.email).run()
    assert revoked.exit_code == 1 and revoked.summary["status"] == "auth_failed"
    still = orx.run()
    assert still.summary["provider"] == "openrouter"
    assert still.summary["tier"] is None and still.exit_code == 0
    assert pb.read_balance_status(
        storage, "openrouter")["consecutive_failures"] == 0
    assert pb.read_balance_status(
        storage, "deepseek")["consecutive_failures"] == 1

    # A top-up resets the OpenRouter ratchet only; DeepSeek stays latched.
    before = len(openrouter.calls)
    _openrouter_monitor(reading=_openrouter_reading(500), storage=storage,
                        telegram=openrouter.telegram,
                        email=openrouter.email).run()
    assert len(openrouter.calls) == before
    result = _openrouter_monitor(reading=_openrouter_reading(90),
                                 storage=storage,
                                 telegram=openrouter.telegram,
                                 email=openrouter.email).run()
    assert result.summary["tier"] == "warn_100"
    assert pb.read_balance_status(
        storage, "deepseek")["tiers"]["urgent_50"]["latched"] is True

    # The SAME one-sided failure from the other side: an OpenRouter credential
    # failure must leave DeepSeek's latch and failure count untouched.
    deepseek_failures = pb.read_balance_status(
        storage, "deepseek")["consecutive_failures"]
    broken_openrouter = _openrouter_monitor(
        error=pb.BalanceAuthError("OPENROUTER_API_KEY refused"),
        storage=storage, telegram=openrouter.telegram,
        email=openrouter.email).run()
    assert broken_openrouter.exit_code == 1
    assert broken_openrouter.summary["status"] == "auth_failed"
    assert pb.read_balance_status(
        storage, "deepseek")["tiers"]["urgent_50"]["latched"] is True
    assert pb.read_balance_status(
        storage, "deepseek")["consecutive_failures"] == deepseek_failures

    # A fetcher that reports the OTHER provider is refused, not written under this
    # provider's name: the state key, copy and ids all come from the poll.
    mixed = _openrouter_monitor(reading=_balance(40), storage=storage,
                                telegram=openrouter.telegram,
                                email=openrouter.email).run()
    assert mixed.exit_code == 1 and mixed.summary["status"] == "fetch_failed"
    assert mixed.summary["provider"] == "openrouter"

    # A mis-keyed object (another provider's memory copied to this key) is not
    # warm state: reading it would suppress this provider's breach silently. The
    # read boundary cold-starts instead, so the breach pages.
    foreign = _memory_storage()
    foreign.upload(pb.state_key("openrouter"), json.dumps({
        "provider": "deepseek", "currency": "USD", "episode": 0,
        "tiers": {tier: {"latched": True, "superseded": False,
                         "initial_balance": "40",
                         "channels": {channel: {"sent": True, "attempts": 0}
                                      for channel in pb.CHANNELS}}
                  for tier in pb.TIER_ORDER},
    }).encode())
    foreign_rec = _Recorder()
    recovered = _openrouter_monitor(
        reading=_openrouter_reading(99), storage=foreign,
        telegram=foreign_rec.telegram, email=foreign_rec.email).run()
    assert recovered.summary["tier"] == "warn_100"
    assert len(foreign_rec.calls) == 2
    assert pb.read_balance_status(
        foreign, "openrouter")["provider"] == "openrouter"


def test_cli_selects_the_provider_and_keeps_deepseek_as_the_default(
        capsys, monkeypatch):
    """R2 — the scheduled workflow chooses per invocation; the old default holds.

    `--provider` selects the fetcher AND the threshold env names. Bare
    `python3 -m …` must keep meaning DeepSeek, because that is the command the
    existing schedule and every operator runbook line already use.
    """
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-cli-secret")
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda request, timeout=None: _Response(
                            {"data": {"limit": 500, "limit_reset": "monthly",
                                      "limit_remaining": 30}}))
    monkeypatch.setattr(pb, "StdlibR2Store", _memory_storage)

    assert pb.main(["--provider", "openrouter", "--dry-run"]) == 0
    printed = json.loads(capsys.readouterr().out.strip())
    assert (printed["provider"], printed["tier"], printed["dry_run"]) == (
        "openrouter", "urgent_50", True)

    default = pb.build_monitor(dry_run=True)
    assert default.provider == "deepseek"
    assert isinstance(default.fetcher, pb.DeepSeekBalanceFetcher)
    assert isinstance(
        pb.build_monitor(dry_run=True,
                         provider="openrouter").fetcher,
        pb.OpenRouterBalanceFetcher)

    # Provider-scoped thresholds: the knob name is what the workflow binds.
    monkeypatch.setenv("OPENROUTER_THRESHOLD_WARN_USD", "250")
    monkeypatch.setenv("OPENROUTER_THRESHOLD_URGENT_USD", "200")
    thresholds = pb.Thresholds.from_env("openrouter")
    assert (thresholds.warn, thresholds.urgent) == (Decimal("250"),
                                                    Decimal("200"))
    # …and it does NOT leak into the DeepSeek defaults.
    assert pb.Thresholds.from_env("deepseek") == _thresholds()

    with pytest.raises(SystemExit):
        pb.main(["--provider", "gemini", "--dry-run"])

    # The key endpoint reports USD only: a non-USD label is refused (exit 2), it
    # never relabels a dollar figure on an operator page.
    monkeypatch.setenv(pb.OPENROUTER_CURRENCY_ENV, "EUR")
    assert pb.main(["--provider", "openrouter", "--dry-run"]) == 2
    refused = json.loads(capsys.readouterr().out.strip())
    assert (refused["provider"], refused["status"]) == ("openrouter",
                                                         "config_error")


def test_the_workflow_runs_both_polls_independently_with_isolated_credentials():
    """R2/R4 — separate jobs, so neither poll can suppress the other.

    A single fail-fast job would let a broken DeepSeek credential skip the
    OpenRouter step entirely (the failure the plan forbids). Each job must also
    bind ONLY its own provider key: the backup key has no business in the DeepSeek
    step's environment.
    """
    workflow = (REPO_ROOT / ".github/workflows/provider-balance-watch.yml")
    doc = yaml.safe_load(workflow.read_text())
    assert doc["concurrency"] == {"group": "provider-balance-watch",
                                  "cancel-in-progress": False}
    schedule = doc.get("on", doc.get(True))["schedule"]
    assert [entry["cron"] for entry in schedule] == ["7,37 * * * *"]
    assert doc["permissions"] == {"contents": "read"}

    jobs = doc["jobs"]
    assert set(jobs) == {"deepseek", "openrouter"}
    own = {"deepseek": "DEEPSEEK_API_KEY", "openrouter": "OPENROUTER_API_KEY"}
    other = {"deepseek": "OPENROUTER_API_KEY", "openrouter": "DEEPSEEK_API_KEY"}
    dispatch = doc.get("on", doc.get(True))["workflow_dispatch"]
    assert dispatch["inputs"]["dry_run"]["type"] == "boolean"
    assert dispatch["inputs"]["dry_run"]["default"] is False
    for provider, job in jobs.items():
        assert "needs" not in job                     # independent failure outcomes
        assert job["if"] == "github.repository == 'daniel-ospina/tortoise'"
        assert "env" not in job            # credentials are STEP-scoped, not job
        assert job["timeout-minutes"] <= 5
        env: dict = {}
        for step in job["steps"]:
            env |= step.get("env", {}) or {}
            if "run" in step:
                assert "${{" not in step["run"]         # literal command only
        assert own[provider] in env and other[provider] not in env
        # The drill's VALUE is its safety: binding "false" would make a drill send
        # real pages and write state.
        assert env["PROVIDER_BALANCE_DRY_RUN"] == "${{ inputs.dry_run }}"
        # The full shared contract: a dropped BILLING_NOTIFY_TO would silently
        # leave one provider on a single channel with a green run.
        for shared in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                       "RESEND_API_KEY", "BILLING_NOTIFY_TO",
                       "RESEND_FROM_EMAIL", "BILLING_FROM_EMAIL",
                       "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID",
                       "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
            assert shared in env
        # Each job binds EXACTLY its own provider's five knobs, by the names the
        # module reads — a drifted name ships an inert knob.
        mine = set(pb.PROVIDER_THRESHOLD_ENVS[provider].values())
        other_provider = ("openrouter" if provider == "deepseek" else "deepseek")
        theirs = set(pb.PROVIDER_THRESHOLD_ENVS[other_provider].values())
        assert mine <= set(env) and not (theirs & set(env))
        runs = [step["run"] for step in job["steps"] if "run" in step]
        assert runs == [f"python3 -m tortoise.provider_balance --provider {provider}"]


def test_openrouter_dry_run_and_public_output_leak_nothing(
        monkeypatch, caplog):
    """R4 — the drill sends nothing, writes nothing, and prints no figures.

    A public Actions log is a publication: neither a sentinel credential nor a
    balance may reach stdout, and the blindness page must name the credential to
    fix without quoting the key.
    """
    monkeypatch.setenv("OPENROUTER_API_KEY", "zk-sentinel-allowance-cred")
    monkeypatch.setenv("BILLING_NOTIFY_TO", "ops-SENTINEL@example.com")

    def explode(*_args, **_kwargs):
        raise AssertionError("dry run must not send")

    storage = _memory_storage()
    result = _openrouter_monitor(reading=_openrouter_reading(40),
                                 storage=storage, telegram=explode,
                                 email=explode, dry_run=True).run()
    assert result.exit_code == 0 and result.summary["tier"] == "urgent_50"
    assert result.summary["channels"] == {"telegram": "dry_run",
                                          "email": "dry_run"}
    assert pb.read_balance_status(storage, "openrouter") is None

    line = pb.public_summary(result)
    assert "40" not in line
    assert "SENTINEL" not in line

    recorder = _Recorder()
    blind = _openrouter_monitor(
        error=pb.BalanceAuthError("OPENROUTER_API_KEY refused"),
        storage=_memory_storage(), telegram=recorder.telegram,
        email=recorder.email).run()
    assert blind.exit_code == 1 and blind.summary["status"] == "auth_failed"
    assert len(recorder.calls) == 2
    telegram_text = recorder.calls[0][1]
    # The blindness page must name the KEY ALLOWANCE arm (not the DeepSeek balance),
    # and it must not lowercase the provider's name.
    # Properties, not a sentence: the arm (key allowance), the severity marker,
    # and the ABSENCE of the DeepSeek balance copy — case-robust, because a
    # lowercased proper noun is exactly how this drifted before.
    assert "OpenRouter" in telegram_text
    assert "key allowance" in telegram_text
    assert "BLIND" in telegram_text
    assert "the balance monitor is BLIND" not in telegram_text
    assert "hosted credits" not in telegram_text.lower()
    assert "zk-sentinel-allowance-cred" not in telegram_text
    assert "OpenRouter" in recorder.calls[1][1]      # the email subject
    email_body = recorder.calls[1][2]
    assert "OPENROUTER_API_KEY" in email_body
    assert "zk-sentinel-allowance-cred" not in email_body
    assert "SENTINEL" not in pb.public_summary(blind)
    # The credential scrub itself: anything that quotes the key is redacted, so a
    # traceback or an upstream body cannot publish it into the Actions log.
    assert "SENTINEL" not in pb.scrub(
        "Authorization: Bearer zk-sentinel-allowance-cred rejected")
    # A bare echo of the credential value (no auth-scheme shape for the pattern
    # redactor to catch) must still be scrubbed by NAME.
    assert "zk-sentinel-allowance-cred" not in pb.scrub(
        "upstream echoed zk-sentinel-allowance-cred")
    # …and a blank slot in the recipient list must not shift later addresses out of
    # the synthetic-name net (the two sides must enumerate recipients the same way).
    monkeypatch.setenv("BILLING_NOTIFY_TO",
                       "ops@example.com, , billing-sentinel@example.com")
    scrubbed = pb.scrub("recipient billing-sentinel@example.com rejected")
    assert "billing-sentinel@example.com" not in scrubbed
    assert "ops@example.com" not in scrubbed

    # An unlimited key is healthy on the WORKING path: no tier, no page, green,
    # and the summary says so (that is the field an operator reads in the log).
    with caplog.at_level("WARNING", logger=pb.logger.name):
        healthy_unlimited = _openrouter_monitor(
            reading=_openrouter_reading(0, unlimited=True),
            storage=_memory_storage(), telegram=explode, email=explode).run()
    warning = " ".join(r.getMessage() for r in caplog.records
                       if r.levelname == "WARNING")
    assert "openrouter" in warning and "NO key-level allowance cap" in warning
    assert "USD" not in warning and "zk-sentinel" not in warning
    assert healthy_unlimited.summary["tier"] is None
    assert healthy_unlimited.summary["unlimited"] is True
    assert healthy_unlimited.exit_code == 0

    # …and with no state store either: no page (there is nothing to page about),
    # but the broken store still reds the run.
    unlimited = _openrouter_monitor(
        reading=_openrouter_reading(0, unlimited=True),
        storage_error=pb.StorageFetchError("R2 down"),
        telegram=explode, email=explode).run()
    assert unlimited.summary["tier"] is None
    assert unlimited.summary["unlimited"] is True
    assert unlimited.exit_code == 1        # a broken state store is never green


def test_openrouter_rearms_at_the_key_cap_and_retries_the_same_wording():
    """R1/R2/R3 — a capped allowance re-arms at its own ceiling, and a retry keeps
    the allowance wording.

    A key whose cap sits inside the re-arm cushion ($104 against $100 + $5) can
    never reach $105, so a plain hysteresis latch would turn the $100 warning into
    a once-ever page and dedupe the next descent into silence. Reaching the cap IS
    the recovery. Separately: a half-delivered page is retried on the failed
    channel with "remaining key allowance when first detected", never a bare
    "remaining: USD" present-tense figure that may already be false.
    """
    storage = _memory_storage()
    recorder = _Recorder()

    def poll(amount, *, cap=None):
        before = len(recorder.calls)
        result = _openrouter_monitor(
            reading=_openrouter_reading(amount, cap=cap), storage=storage,
            telegram=recorder.telegram, email=recorder.email).run()
        return result, recorder.calls[before:]

    result, calls = poll(99, cap=104)
    assert result.summary["tier"] == "warn_100" and len(calls) == 2
    result, calls = poll(104, cap=104)          # reset to the cap: full recovery
    assert result.summary["tier"] is None and calls == []
    assert result.summary["state"]["cleared"] == ["warn_100"]
    result, calls = poll(90, cap=104)           # the next descent must page
    assert result.summary["tier"] == "warn_100" and len(calls) == 2

    # The commonest cap of all: exactly the warning line. A $100 key can never
    # exceed its own line, so "back above threshold + hysteresis" is unreachable —
    # reaching the cap is the recovery.
    capped_at_line = _memory_storage()
    def at_line(amount):
        before = len(recorder.calls)
        result = _openrouter_monitor(
            reading=_openrouter_reading(amount, cap=100),
            storage=capped_at_line, telegram=recorder.telegram,
            email=recorder.email).run()
        return result, recorder.calls[before:]
    result, calls = at_line(99)
    assert result.summary["tier"] == "warn_100" and len(calls) == 2
    result, calls = at_line(100)                # reset to the cap
    assert result.summary["tier"] is None and calls == []
    assert result.summary["state"]["cleared"] == ["warn_100"]
    result, calls = at_line(95)                 # next window's descent pages
    assert result.summary["tier"] == "warn_100" and len(calls) == 2

    # Critical breaches AT OR BELOW its line, so only a cap ABOVE the line is a
    # recovery. Both a cap INSIDE the $5 cushion ($3) and one exactly AT it ($5)
    # must re-arm at the cap, or the outage page is a once-ever page too.
    for cap in (3, 5):
        critical_cap = _memory_storage()
        def at_critical_cap(amount, cap=cap, store=critical_cap):
            before = len(recorder.calls)
            result = _openrouter_monitor(
                reading=_openrouter_reading(amount, cap=cap),
                storage=store, telegram=recorder.telegram,
                email=recorder.email).run()
            return result, recorder.calls[before:]
        result, calls = at_critical_cap(0)
        assert result.summary["tier"] == "critical_0" and len(calls) == 2
        result, calls = at_critical_cap(cap)    # reset to the cap
        assert result.summary["tier"] is None and calls == []
        assert result.summary["state"]["cleared"] == ["critical_0"]
        result, calls = at_critical_cap(0)      # re-exhaustion must page
        assert result.summary["tier"] == "critical_0" and len(calls) == 2

    # cap == 0 is the ONE input where critical's `cap > line` guard differs from
    # `>=`: a zero-cap key is permanently exhausted, so it pages ONCE and stays
    # latched. (Second poll is the discriminating one; the first is the cold-start
    # breach.) With `>=` the key would page CRITICAL every tick, for ever.
    zero_cap = _memory_storage()
    first = _openrouter_monitor(
        reading=_openrouter_reading(0, cap=0), storage=zero_cap,
        telegram=recorder.telegram, email=recorder.email).run()
    assert first.summary["tier"] == "critical_0"
    before = len(recorder.calls)
    again = _openrouter_monitor(
        reading=_openrouter_reading(0, cap=0), storage=zero_cap,
        telegram=recorder.telegram, email=recorder.email).run()
    assert again.summary["tier"] is None
    assert len(recorder.calls) == before

    # A cap at or below the threshold is permanently inside the tier: the latch
    # stays put rather than paging on every poll. (Asserted on a SECOND poll: the
    # first page is the cold-start breach and would not distinguish the guard.)
    capped_below_storage = _memory_storage()
    first = _openrouter_monitor(
        reading=_openrouter_reading(95, cap=95), storage=capped_below_storage,
        telegram=recorder.telegram, email=recorder.email).run()
    assert first.summary["tier"] == "warn_100"
    before = len(recorder.calls)
    again = _openrouter_monitor(
        reading=_openrouter_reading(95, cap=95), storage=capped_below_storage,
        telegram=recorder.telegram, email=recorder.email).run()
    assert again.summary["tier"] is None
    assert len(recorder.calls) == before

    # Partial delivery: the email leg fails on the first page, and the retry (same
    # tier, same frozen amount) must keep the allowance wording.
    partial = _memory_storage()
    telegram = _Recorder()
    email = _Recorder(email_ok=False)
    first = _openrouter_monitor(
        reading=_openrouter_reading(99), storage=partial,
        telegram=telegram.telegram, email=email.email).run()
    assert first.exit_code == 1
    assert first.summary["channels"] == {"telegram": "sent", "email": "failed"}
    assert "remaining key allowance: USD 99" in telegram.calls[0][1]

    email.email_ok = True
    retry = _openrouter_monitor(
        reading=_openrouter_reading(97), storage=partial,
        telegram=telegram.telegram, email=email.email).run()
    assert retry.summary["tier"] == "warn_100"
    retry_body = email.calls[-1][2]
    assert "remaining key allowance when first detected: USD 99" in retry_body
    assert "remaining: USD" not in retry_body

    # A FROZEN $0 must survive the retry: `or` would replace it with the live
    # reading and print it as "when first detected" — the inversion the retry
    # wording exists to prevent, at the one tier where it matters most.
    zero_storage = _memory_storage()
    zero_tg = _Recorder()
    zero_email = _Recorder(email_ok=False)
    zero = _openrouter_monitor(
        reading=_openrouter_reading(0), storage=zero_storage,
        telegram=zero_tg.telegram, email=zero_email.email).run()
    assert zero.summary["tier"] == "critical_0" and zero.exit_code == 1
    zero_email.email_ok = True
    topped_up = _openrouter_monitor(
        reading=_openrouter_reading(2), storage=zero_storage,
        telegram=zero_tg.telegram, email=zero_email.email).run()
    assert topped_up.summary["tier"] == "critical_0"
    assert "remaining key allowance when first detected: USD 0" in \
        zero_email.calls[-1][2]

    # A replay answered by Resend's idempotency cache (409 → deduped) IS a
    # delivery: counting it as failed would retry forever and keep the run red.
    dedup_storage = _memory_storage()

    def deduped_email(_subject, _text, _key):
        return {"id": None, "deduped": True}

    deduped = _openrouter_monitor(
        reading=_openrouter_reading(30), storage=dedup_storage,
        telegram=_Recorder().telegram, email=deduped_email).run()
    assert deduped.exit_code == 0
    assert deduped.summary["channels"] == {"telegram": "sent", "email": "sent"}
    assert pb.read_balance_status(
        dedup_storage, "openrouter")["tiers"]["urgent_50"]["channels"]["email"][
            "sent"] is True
