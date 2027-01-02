"""#2081 — outbound webhook delivery for the session-event stream (epic #2080 W4 phase 2).

The PUSH half of the delivery path. Pins the contracts the feature is sold on:

* registration is an SSRF-gated, capped, graph-scoped write that returns the
  signing secret ONCE (encrypted at rest, never re-read);
* dispatch is at-least-once and ORDERED per subscription (the cursor only
  advances past a 2xx), with retry/backoff, an attempt ceiling that DISABLES a
  dead subscription, and one receipt per attempt;
* the push path performs NO EP work (a payload is read from ``:GraphEvent`` —
  the "no per-push recompute" indicator);
* the kill switch stops egress without breaking registration;
* the REST surface (POST/GET/DELETE + receipts) is auth-fail-closed and
  422s a rejected target.

Engine tests use the URI-aware ``sdk_factory`` fixture (embedded or docker);
the REST tests mirror ``tests/test_hosted_volunteer_context.py``'s
auth-override harness.
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest

pytest.importorskip("cryptography")  # the at-rest encryption dependency

from datetime import UTC

from tortoise import webhook_delivery as wd
from tortoise.security import validate_webhook_url


@pytest.fixture(autouse=True)
def _encryption_key(monkeypatch):
    """A REAL Fernet key per test — the secret is encrypted with it."""
    from cryptography.fernet import Fernet

    monkeypatch.setenv("TORTOISE_ENCRYPTION_KEY", Fernet.generate_key().decode())


@pytest.fixture(autouse=True)
def _dispatch_on(monkeypatch):
    """Egress ON by default in tests; the kill-switch test overrides it."""
    monkeypatch.delenv("TORTOISE_WEBHOOK_DISPATCH", raising=False)


class FakeTransport:
    """Records every POST and replays a scripted status/error per call.

    A script entry is an int (HTTP status) or ``"err"`` (a transport failure,
    i.e. ``(None, error)``). The script is consumed in order; when it runs out
    the default is 200.
    """

    def __init__(self, script=()):
        self.script = list(script)
        self.calls: list[tuple[str, bytes, dict]] = []

    def post(self, url, body, headers):
        self.calls.append((url, body, headers))
        item = self.script.pop(0) if self.script else 200
        if item == "err":
            return None, "connection refused"
        if isinstance(item, Exception):
            raise item
        return item, None


def _seed(sdk_factory, n=2):
    """Seed ``n`` durable ``:GraphEvent`` rows — the stream dispatch reads.

    Written through ``event_store`` (the same writer a real mutation uses)
    rather than ``create_point``: this file is about DELIVERY, and a real point
    write loads the embedding model, which costs minutes on a cold runner for
    no coverage here (``tests/test_event_store.py`` already pins emission).
    """
    from tortoise import event_store
    from tortoise.ids import ulid

    sdk = sdk_factory(ensure_schema=True)
    proj = sdk._get_proj()
    for i in range(n):
        event_store.append_event(proj, event_store.next_seq(proj), "PointAdded",
                                 {"id": f"pt_{i}"}, f"evt-{ulid()}")
    return sdk


# ── registration ──────────────────────────────────────────────────────────

def test_create_returns_secret_once_and_reads_never_carry_it(sdk_factory):
    sdk = _seed(sdk_factory, n=0)
    proj = sdk._get_proj()
    created = wd.create_subscription(proj, url="https://hooks.example.com/cb",
                                     types=["PointAdded"],
                                     description="pilot app")
    assert created["secret"].startswith("whsec_")
    assert created["secret_set"] is True
    assert created["active"] is True and created["cursor"] == 0

    for record in (wd.get_subscription(proj, created["sub_id"]),
                   *wd.list_subscriptions(proj)):
        assert "secret" not in record, record
        assert record["secret_set"] is True
        assert record["types"] == ["PointAdded"]


def test_secret_is_encrypted_at_rest(sdk_factory):
    from tortoise.crypto import decrypt_token

    sdk = _seed(sdk_factory, n=0)
    proj = sdk._get_proj()
    created = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    stored = proj.g.query(
        "MATCH (s:ContextSubscription {sub_id:$id}) RETURN s.secret",
        params={"id": created["sub_id"]},
    ).result_set[0][0]
    assert stored != created["secret"], "the signing secret is stored in the clear"
    assert decrypt_token(stored) == created["secret"]


def test_minted_secret_carries_256_bits_and_no_timestamp(sdk_factory):
    """#15262: the webhook secret is an HMAC-SHA256 KEY — its entropy is the
    entire guarantee.

    The previous mint was `"whsec_" + ulid().replace("-", "")[:32]`, and
    `ulid()` is 11 hex chars of MILLISECOND TIMESTAMP + 12 hex chars (48 bits)
    of randomness = 23 chars — so the `[:32]` slice never truncated anything and
    the secret was 48 bits, inside single-GPU reach for an attacker holding one
    observed delivery. This asserts the SHAPE that carries the guarantee:
    `secrets.token_hex(32)` = 256 bits = 64 hex chars, and — the half a length
    check alone cannot see — nothing in it is a timestamp, so rapidly minted
    secrets share no prefix (the ULID form shared its leading 11 chars, because
    those WERE the clock).

    ⛔ Hex, not url-safe: the capture redactor's rule is `whsec_[A-Za-z0-9]{16,}`,
    so a `-`/`_` in the body would truncate redaction mid-value. The alphabet is
    asserted here for that reason — relaxing it is a redaction change, not a
    cosmetic one (`tests/test_capture_secret_redaction_4911.py` now registers
    this mint site so the two cannot drift).
    """
    import string

    sdk = _seed(sdk_factory, n=0)
    proj = sdk._get_proj()
    bodies = [
        wd.create_subscription(proj, url=f"https://hooks.example.com/cb{i}")["secret"]
        [len("whsec_"):]
        for i in range(4)
    ]
    hexdigits = set(string.hexdigits.lower()[:16])
    for body in bodies:
        assert len(body) == 64, (
            f"secret body is {len(body)} chars ({body!r}) — token_hex(32) is 64; "
            "a shorter one is fewer than 256 bits"
        )
        assert set(body) <= hexdigits, (
            f"secret body {body!r} is not hex — a wider alphabet (`-`/`_`) falls "
            "outside the redactor's `[A-Za-z0-9]` class and truncates it mid-value"
        )
    assert len({b[:8] for b in bodies}) == len(bodies), (
        f"minted secrets share a prefix ({bodies}) — the value is derived from "
        "the clock, not from a CSPRNG"
    )


@pytest.mark.parametrize("url", [
    "http://localhost/cb",
    "http://localhost./cb",              # trailing dot: an FQDN spelling of loopback
    "http://LOCALHOST.:8080/cb",         # ... and case-insensitive with a port
    "http://127.1/cb",                   # short form: numeric, but ipaddress rejects it
    "http://0x7f.1/cb",                  # ... and the same address in hex octets
    "http://0x7f.0.0.1/cb",
    "http://127.0x1/cb",
    "http://0x7f.0x0.0x0.0x1/cb",
    "http://2130706433/cb",              # decimal form of 127.0.0.1
    "http://0177.0.0.1/cb",              # leading-zero (octal-looking) octet
    "http://0/cb",                       # 0.0.0.0
    "http://127.0.0.1/cb",
    "http://[::1]/cb",
    "https://169.254.169.254/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://10.0.0.5/cb",
    "http://192.168.1.7/cb",
    "http://db/cb",                      # single-label container name
    "https://hooks.internal/cb",
    "file:///etc/passwd",
    "ftp://hooks.example.com/cb",
    "gopher://hooks.example.com/",
    "https://user:pw@hooks.example.com/cb",
])
def test_registration_rejects_local_and_non_http_targets(sdk_factory, url):
    sdk = _seed(sdk_factory, n=0)
    with pytest.raises(ValueError):
        wd.create_subscription(sdk._get_proj(), url=url)
    assert validate_webhook_url  # the guard is a public, reusable primitive


def test_public_https_target_is_accepted(sdk_factory):
    sdk = _seed(sdk_factory, n=0)
    created = wd.create_subscription(
        sdk._get_proj(), url="https://hooks.example.com/tortoise")
    assert created["url"] == "https://hooks.example.com/tortoise"


def test_guard_covers_every_host_the_shared_loopback_predicate_refuses():
    """Containment vs ``config.LOOPBACK_HOSTS`` — the single-source rule.

    ``security.py`` is stdlib-only and cannot import that constant, so this is
    the pin that keeps the two from diverging as the shared set grows: every
    host the redirect predicate calls loopback must be refused as a webhook
    target.
    """
    from tortoise.config import LOOPBACK_HOSTS

    assert LOOPBACK_HOSTS, "the shared loopback set went empty — enumeration broke"
    for host in sorted(LOOPBACK_HOSTS):
        url = f"http://[{host}]/x" if ":" in host else f"http://{host}/x"
        with pytest.raises(ValueError):
            validate_webhook_url(url)


def test_unknown_event_type_is_rejected(sdk_factory):
    sdk = _seed(sdk_factory, n=0)
    with pytest.raises(ValueError, match="unknown event type"):
        wd.create_subscription(sdk._get_proj(),
                               url="https://hooks.example.com/cb",
                               types=["NotARealEvent"])


def test_per_graph_subscription_cap(sdk_factory):
    sdk = _seed(sdk_factory, n=0)
    proj = sdk._get_proj()
    for i in range(wd.MAX_SUBSCRIPTIONS):
        wd.create_subscription(proj, url=f"https://hooks.example.com/{i}")
    with pytest.raises(ValueError, match="subscriptions"):
        wd.create_subscription(proj, url="https://hooks.example.com/over")


def test_delete_removes_subscription_and_receipts(sdk_factory):
    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    wd.dispatch_pending(proj, transport=FakeTransport([200]))
    assert wd.read_receipts(proj, sub["sub_id"])
    assert wd.delete_subscription(proj, sub["sub_id"]) is True
    assert wd.get_subscription(proj, sub["sub_id"]) is None
    assert wd.read_receipts(proj, sub["sub_id"]) == []
    assert wd.delete_subscription(proj, "sub_missing") is False


# ── dispatch: ordering, at-least-once, receipts ───────────────────────────

def test_dispatch_delivers_in_seq_order_and_advances_the_cursor(sdk_factory):
    sdk = _seed(sdk_factory, n=3)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb",
                                 types=["PointAdded"])
    transport = FakeTransport([200, 200, 200])
    summary = wd.dispatch_pending(proj, transport=transport)
    assert summary["delivered"] == 3 and summary["failed"] == 0
    seqs = [json.loads(call[1])["event"]["seq"] for call in transport.calls]
    assert seqs == [1, 2, 3]
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 3
    receipts = wd.read_receipts(proj, sub["sub_id"])
    assert [r["status"] for r in receipts] == ["delivered"] * 3


def test_delivery_envelope_and_signature_verify_with_the_returned_secret(sdk_factory):
    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    transport = FakeTransport([200])
    wd.dispatch_pending(proj, transport=transport)
    url, body, headers = transport.calls[0]
    assert url == "https://hooks.example.com/cb"
    envelope = json.loads(body)
    assert envelope["subscription_id"] == sub["sub_id"]
    assert envelope["delivery_id"] == f"{sub['sub_id']}:1"
    assert envelope["event"]["type"] == "PointAdded"
    assert envelope["event"]["payload"]["id"]
    assert headers["X-Tortoise-Delivery"] == f"{sub['sub_id']}:1"
    assert headers["X-Tortoise-Event"] == "PointAdded"
    # The consumer-side half: the RETURNED secret verifies the REAL delivery.
    sig = headers["X-Tortoise-Signature"]
    ts = int(sig.split("t=", 1)[1].split(",", 1)[0])
    assert wd.verify_signature(sub["secret"], sig, body, now=ts) is True
    assert wd.verify_signature("whsec_wrong", sig, body, now=ts) is False


def test_signature_helper_rejects_tamper_and_stale_timestamps():
    secret, ts, body = "whsec_test", 1_700_000_000, b'{"a":1}'
    header = wd.signature_header(secret, ts, body)
    assert wd.verify_signature(secret, header, body, now=ts) is True
    assert wd.verify_signature(secret, header, b'{"a":2}', now=ts) is False
    assert wd.verify_signature("whsec_other", header, body, now=ts) is False
    assert wd.verify_signature(secret, header, body,
                               now=ts + wd.SIGNATURE_TOLERANCE_S + 1) is False
    assert wd.verify_signature(secret, "garbage", body, now=ts) is False
    assert wd.verify_signature(secret, "", body, now=ts) is False


def test_only_matching_types_are_pushed(sdk_factory):
    from tortoise import event_store

    sdk = _seed(sdk_factory, n=2)
    proj = sdk._get_proj()
    event_store.append_event(proj, event_store.next_seq(proj), "PointRetracted",
                             {"id": "pt_0"}, "evt-retract-1")
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb",
                                 types=["PointRetracted"])
    transport = FakeTransport([200, 200])
    summary = wd.dispatch_pending(proj, transport=transport)
    assert summary["delivered"] == 1
    assert json.loads(transport.calls[0][1])["event"]["type"] == "PointRetracted"
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 3


def test_failure_stops_the_batch_at_the_head_of_line(sdk_factory):
    """A failed event is retried FIRST — the next event is not overtaken."""
    sdk = _seed(sdk_factory, n=2)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    transport = FakeTransport([500])
    summary = wd.dispatch_pending(proj, transport=transport)
    assert summary["failed"] == 1 and summary["delivered"] == 0
    assert len(transport.calls) == 1, "the second event was pushed past a failure"
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 0


def test_failure_backs_off_then_retries_the_same_event(sdk_factory):
    import datetime

    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    base = datetime.datetime.now(datetime.UTC)
    first = wd.dispatch_pending(proj, transport=FakeTransport([503]), now=base)
    assert first["failed"] == 1
    record = wd.get_subscription(proj, sub["sub_id"])
    assert record["attempts"] == 1 and record["active"] is True
    expected = base + datetime.timedelta(seconds=wd.backoff_seconds(1))
    assert record["next_attempt_at"][:19] == expected.isoformat()[:19]
    assert record["last_error"] == "HTTP 503"
    assert [r["status"] for r in wd.read_receipts(proj, sub["sub_id"])] == ["retrying"]

    # Before the backoff elapses: not due → nothing attempted.
    early = FakeTransport([200])
    assert wd.dispatch_pending(proj, transport=early,
                               now=base + datetime.timedelta(seconds=5))[
                                   "subscriptions"] == 0
    assert early.calls == []

    # After it: the SAME event is retried (at-least-once) and only then advances.
    late = FakeTransport([200])
    wd.dispatch_pending(proj, transport=late,
                        now=base + datetime.timedelta(seconds=31))
    assert json.loads(late.calls[0][1])["event"]["seq"] == 1
    record = wd.get_subscription(proj, sub["sub_id"])
    assert record["cursor"] == 1 and record["attempts"] == 0
    assert [r["status"] for r in wd.read_receipts(proj, sub["sub_id"])] == [
        "delivered", "retrying"]


def test_backoff_is_bounded_and_exponential():
    assert [wd.backoff_seconds(n) for n in (1, 2, 3)] == [30, 60, 120]
    assert wd.backoff_seconds(50) == wd.MAX_BACKOFF_S
    assert wd.backoff_seconds(0) == wd.BASE_BACKOFF_S


def test_exhausted_subscription_is_disabled_not_retried_forever(sdk_factory, monkeypatch):
    import datetime

    monkeypatch.setenv("TORTOISE_WEBHOOK_MAX_ATTEMPTS", "3")
    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    base = datetime.datetime.now(datetime.UTC)
    for i in range(3):
        summary = wd.dispatch_pending(
            proj, transport=FakeTransport([503]),
            now=base + datetime.timedelta(hours=i))
        assert summary["failed"] == 1
    record = wd.get_subscription(proj, sub["sub_id"])
    assert record["attempts"] == 3
    assert record["active"] is False and record["disabled_at"]
    assert "3 consecutive delivery failures" in record["disabled_reason"]
    assert [r["status"] for r in wd.read_receipts(proj, sub["sub_id"])] == [
        "exhausted", "retrying", "retrying"]
    # Disabled is terminal for dispatch — even long after any backoff.
    after = FakeTransport([200])
    assert wd.dispatch_pending(proj, transport=after,
                               now=base + datetime.timedelta(days=30))[
                                   "subscriptions"] == 0
    assert after.calls == []


def test_transport_error_is_a_receipt_never_a_raise(sdk_factory):
    import datetime

    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    base = datetime.datetime.now(datetime.UTC)
    summary = wd.dispatch_pending(proj, transport=FakeTransport(["err"]), now=base)
    assert summary["failed"] == 1
    receipt = wd.read_receipts(proj, sub["sub_id"])[0]
    assert receipt["status"] == "retrying" and receipt["error"] == "connection refused"
    # A transport that RAISES is also a failed delivery, not an exception.
    # (Past the backoff the first failure armed, or the pass is not due.)
    later = FakeTransport([RuntimeError("socket exploded")])
    assert wd.dispatch_pending(
        proj, transport=later,
        now=base + datetime.timedelta(seconds=wd.backoff_seconds(1) + 1),
    )["failed"] == 1
    assert wd.read_receipts(proj, sub["sub_id"])[0]["status"] == "retrying"


def test_kill_switch_stops_egress_but_registration_still_works(
        sdk_factory, monkeypatch):
    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    monkeypatch.setenv("TORTOISE_WEBHOOK_DISPATCH", "0")
    transport = FakeTransport([200])
    summary = wd.dispatch_pending(proj, transport=transport)
    assert summary["enabled"] is False and transport.calls == []
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 0
    monkeypatch.setenv("TORTOISE_WEBHOOK_DISPATCH", "1")
    assert wd.dispatch_pending(proj, transport=FakeTransport([200]))[
        "delivered"] == 1


def test_no_subscriptions_means_no_graph_write(sdk_factory):
    """A dream-triggered pass on a graph with no subscriptions is a pure no-op."""
    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()

    def _counts():
        rows = proj.g.query(
            "MATCH (n) WHERE NOT n:GraphEventMeta RETURN count(n)"
        ).result_set
        return int(rows[0][0])
    before = _counts()
    summary = wd.dispatch_pending(proj, transport=FakeTransport([200]))
    assert summary["subscriptions"] == 0
    assert _counts() == before


def test_push_path_recomputes_no_beliefs(sdk_factory, monkeypatch):
    """Indicator 2: the pushed payload is READ from the event store — the push
    path calls the EP engine ZERO times. Any belief computation here means the
    precompute claim is false, so the EP entry point is booby-trapped."""
    import tortoise.ep as ep_mod

    def _boom(*a, **k):
        raise AssertionError("the push path called the EP engine")

    monkeypatch.setattr(ep_mod.TortoiseEP, "compute_confidence", _boom)
    sdk = _seed(sdk_factory, n=2)
    proj = sdk._get_proj()
    wd.create_subscription(proj, url="https://hooks.example.com/cb")
    assert wd.dispatch_pending(proj, transport=FakeTransport([200, 200]))[
        "delivered"] == 2


# ── the dream-cycle dispatch hook ─────────────────────────────────────────

def test_dream_hook_is_best_effort_and_kill_switched(monkeypatch):
    """#2081: the hook that runs the push at the end of a tenant's dream.

    Pins the two properties that keep it safe to call from `_dream_worker`:
    a dispatcher fault is SWALLOWED and logged (never a dream failure, never a
    fatal), and the kill switch short-circuits BEFORE any graph/SDK is built.
    """
    import asyncio

    import tortoise.hosted_api as ha

    built: list[dict] = []

    class FakeSDK:
        def _get_proj(self):
            return object()

        def close(self):
            built.append({"closed": True})

    def _make_sdk(**kwargs):
        built.append(kwargs)
        return FakeSDK()

    monkeypatch.setattr(ha, "_make_sdk", _make_sdk)

    def _boom(*a, **k):
        raise RuntimeError("dispatcher exploded")

    monkeypatch.setattr(wd, "dispatch_pending", _boom)
    asyncio.run(ha._dispatch_webhooks("team-x"))  # must NOT propagate
    assert any("namespace" in row for row in built), built
    assert any(row.get("closed") for row in built), "the SDK leaked open"

    built.clear()
    monkeypatch.setenv("TORTOISE_WEBHOOK_DISPATCH", "0")
    asyncio.run(ha._dispatch_webhooks("team-x", "g_custom"))
    assert built == [], "the kill switch still built an SDK / opened a graph"


# ── connect-time IP pinning (#8103) ────────────────────────────
#
# The residual #2081 documented: registration never resolves, so the answer DNS
# gives at DISPATCH is the first look at the destination. These pin the closure
# — a rebound name is refused with a receipt-readable reason, an allowed one is
# dialed at the VETTED address with Host/SNI on the name, and no refusal ever
# produces a request.

def _resolver(*addresses: str, seen: list | None = None):
    """A ``getaddrinfo``-shaped fake answering ``addresses`` for every query.

    Passing ``seen`` records the host each query asked for — the pin must send
    the SAME (ASCII/punycode) name libc would have been given.
    """

    def _resolve(host, *a, **k):
        if seen is not None:
            seen.append(host)
        return [(2, 1, 6, "", (addr, 443)) for addr in addresses]

    return _resolve


class _Dialed(BaseException):
    """Sentinel raised when a REFUSED target still reached the wire.

    A ``BaseException`` subclass on purpose: ``post`` ends its
    per-candidate block with ``except Exception`` so that a transport failure
    stays a receipt — an ``AssertionError`` sentinel is an ``Exception`` and is
    therefore laundered into ``(None, "AssertionError: ...")``, which ANY
    assertion on ``error`` accepts. A refusal that WAS dialed would then pass.
    """


def _no_dial(monkeypatch):
    """Fail LOUDLY (and unswallowably) if a refusal still reaches the wire.

    Returns the list of ``httpx.Client`` constructor calls the transport made
    (the pinned URL is only known to ``Client.post``), so a test can assert none
    happened even if some future code learns to catch ``BaseException``.
    """
    import httpx

    dialed: list[str] = []

    def _boom(*a, **k):
        dialed.append(f"args={a!r} kwargs={k!r}")
        raise _Dialed("refused target was dialed")

    monkeypatch.setattr(httpx, "Client", _boom)
    return dialed


@pytest.mark.parametrize("url, reason", [
    # A non-global IP LITERAL, never resolved: refused by the registration
    # predicate re-applied to the graph-written URL (it does not resolve, so
    # only that re-check can refuse it — the connect-time one answers global).
    ("http://127.0.0.1/cb", "is not a globally routable address"),
    # A blocked NAME — again refused before any resolution happens.
    ("http://localhost/cb", "is a local/private name"),
    # Scheme and credential rules come from the same predicate. This row is
    # ALSO refused by ``_pinned_targets``' own scheme guard, so it survives
    # deleting the re-check; the literal/name/credential rows do not.
    ("ftp://hooks.example.com/cb", "scheme must be http or https"),
    ("https://user:pw@hooks.example.com/cb", "must not carry credentials"),
])
def test_connect_reapplies_the_registration_policy_to_graph_written_urls(
        monkeypatch, url, reason):
    """The URL being dispatched is graph DATA, not a value this process just
    validated — so the connect path re-applies the registration predicate
    instead of assuming it ran (defence in depth for a hand-written row).

    The refusal REASON is asserted per URL, and the no-dial sentinel is a
    ``BaseException``: the injected resolver answers a GLOBAL address for every
    host, so dropping the re-check makes the literal, name and credential rows
    dial — a "some error at all" assertion would then accept the swallowed
    sentinel and pass (that was the vacuity this replaces). The ``ftp://`` row is
    the exception: ``_pinned_targets`` refuses the scheme itself.
    """
    dialed = _no_dial(monkeypatch)
    status, error = wd.WebhookTransport(
        resolver=_resolver("93.184.216.34")).post(url, b"{}", {})
    assert status is None, url
    assert reason in (error or ""), (url, error)
    assert dialed == [], f"a refused target was dialed: {dialed}"


def test_connect_idna_encodes_an_idn_host_for_resolution_host_and_sni(
        monkeypatch):
    """An IDN (non-ASCII) callback host keeps delivering.

    ``Host`` is a header value and ``sni_hostname`` a TLS server name; httpx
    encodes neither with a utf-8 fallback, so handing it the raw
    ``bücher.example.com`` raises ``UnicodeEncodeError`` on EVERY attempt. That is
    not a ``ConnectError``, so the delivery is recorded as failed and after
    ``MAX_ATTEMPTS_DEFAULT`` the subscription is DISABLED — an integration that
    delivers today (``httpx`` used to IDNA-encode the name itself) would go
    silently to zero deliveries. So the punycode form must be used for the
    resolver, the ``Host`` header and SNI alike.
    """
    import httpx

    seen: dict = {}
    resolved: list = []

    class _Resp:
        status_code = 204

    class _Client:
        def __init__(self, **kwargs):
            seen["client_kwargs"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kwargs):
            seen["url"] = url
            seen.update(kwargs)
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    status, error = wd.WebhookTransport(
        resolver=_resolver("93.184.216.34", seen=resolved)).post(
            "https://bücher.example.com/cb", b"{}", {})
    assert (status, error) == (204, None)
    # The dialed URL carries the VETTED address; the name lives in Host/SNI.
    assert seen["url"] == "https://93.184.216.34:443/cb", seen["url"]
    assert seen["headers"]["Host"] == "xn--bcher-kva.example.com", seen["headers"]
    assert seen["extensions"] == {"sni_hostname": "xn--bcher-kva.example.com"}, \
        seen["extensions"]
    # libc does not do IDNA either: resolution must ask for the same ASCII form
    # the pre-pin path handed it.
    assert resolved == ["xn--bcher-kva.example.com"], resolved


@pytest.mark.parametrize("url, reason", [
    ("http://127.0.0.1/cb", "is not a globally routable address"),
    ("https://bad..host/cb", "is not a valid IDNA name"),
])
def test_connect_refuses_an_unencodable_or_non_global_literal(monkeypatch, url, reason):
    """A malformed IDN name is a RECEIPT, never an uncaught ``UnicodeError``.

    ``host.encode('idna')`` raises for an empty label, which would otherwise
    escape ``_pinned_targets`` as something ``post`` does not map to a refusal.
    """
    dialed = _no_dial(monkeypatch)
    status, error = wd.WebhookTransport(
        resolver=_resolver("93.184.216.34")).post(url, b"{}", {})
    assert status is None, url
    assert reason in (error or ""), (url, error)
    assert dialed == [], dialed


@pytest.mark.parametrize("answer, label", [
    (("127.0.0.1",), "loopback"),
    (("169.254.169.254",), "the cloud metadata endpoint"),
    (("10.0.0.1",), "RFC 1918"),
    (("::1",), "IPv6 loopback"),
    (("fe80::1",), "IPv6 link-local"),
    (("93.184.216.34", "10.0.0.1"), "a MIXED answer (public v4 + private v4)"),
    (("93.184.216.34", "fd00::1"), "a MIXED answer (public v4 + private v6)"),
    (("93.184.216.34", "::ffff:169.254.169.254"), "a mapped metadata address"),
])
def test_connect_refuses_a_non_global_answer_without_dialing(
        monkeypatch, answer, label):
    """#8103 indicator 1: the target is refused AT CONNECT and nothing is sent.

    The mixed entries are the documented decision (issue Scope): fail CLOSED on
    a v4-public/v6-private answer rather than filtering to the allowed one —
    otherwise publishing one public record beside a private one wins.
    """
    _no_dial(monkeypatch)
    status, error = wd.WebhookTransport(resolver=_resolver(*answer)).post(
        "https://hooks.example.com/cb", b"{}", {})
    assert status is None, f"{label} was reported as a delivery"
    assert "non-global address" in error, error
    # The refused address is NAMED, so a tenant reading the receipt can see why.
    # (The first offending entry — a public answer before a private one passes,
    # then the private one is refused, which is the fail-closed mixed rule.)
    import ipaddress

    refused = answer[0] if len(answer) == 1 else answer[-1]
    assert str(ipaddress.ip_address(refused)) in error, (refused, error)


def test_connect_refuses_an_unresolvable_target_without_raising(monkeypatch):
    """A name that no longer resolves is a receipt reason, never an exception."""
    _no_dial(monkeypatch)

    def _boom(*a, **k):
        raise OSError("no such host")

    status, error = wd.WebhookTransport(resolver=_boom).post(
        "https://hooks.example.com/cb", b"{}", {})
    assert status is None
    assert "could not be resolved" in error and "OSError" in error


def test_connect_pins_the_vetted_address_and_keeps_host_and_sni(monkeypatch):
    """#8103 indicator 2: a legitimate public target is unaffected — it is
    DIALED AT THE VETTED ADDRESS, with ``Host`` and TLS SNI still on the name.

    This is what removes the TOCTOU window instead of narrowing it: the client
    is never handed the name again, so it cannot resolve a second time to
    something else.
    """
    import httpx

    seen: dict = {}

    class _Resp:
        status_code = 204

    class _Client:
        def __init__(self, **kwargs):
            seen["client_kwargs"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kwargs):
            seen["url"] = url
            seen.update(kwargs)
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    headers = {"X-Tortoise-Signature": "t=1,v1=deadbeef"}
    status, error = wd.WebhookTransport(
        resolver=_resolver("93.184.216.34")).post(
            "https://hooks.example.com/cb?x=1", b'{"a":1}', headers)
    assert (status, error) == (204, None)
    assert seen["url"] == "https://93.184.216.34:443/cb?x=1", seen["url"]
    assert seen["headers"]["Host"] == "hooks.example.com"
    assert seen["headers"]["X-Tortoise-Signature"] == "t=1,v1=deadbeef"
    assert seen["extensions"] == {"sni_hostname": "hooks.example.com"}
    assert seen["content"] == b'{"a":1}'
    # A redirect hop and an env proxy would both hand the name back to a
    # resolver (proxy: absolute-form), so both stay off.
    assert seen["client_kwargs"]["follow_redirects"] is False
    assert seen["client_kwargs"]["trust_env"] is False


def test_connect_fails_over_between_vetted_addresses(monkeypatch):
    """A dual-stack target keeps its multi-address failover under the pin.

    Pinning to the FIRST vetted address would have silently dropped what the
    un-pinned transport got from ``socket.create_connection`` (try each answer
    in turn): a target whose first answer is unreachable on this host would
    stop delivering. Every candidate here is vetted, so trying them in order
    keeps both properties.
    """
    import httpx

    urls: list[str] = []

    class _Resp:
        status_code = 200

    class _Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kwargs):
            urls.append(url)
            if len(urls) == 1:
                raise httpx.ConnectError("no route to host")
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    status, error = wd.WebhookTransport(
        resolver=_resolver("2606:4700::1111", "93.184.216.34")).post(
            "https://hooks.example.com/cb", b"{}", {})
    assert (status, error) == (200, None)
    assert urls == ["https://[2606:4700::1111]:443/cb",
                    "https://93.184.216.34:443/cb"]
    # The connect loop is bounded: a hostile resolver cannot make one delivery
    # spend a TIMEOUT_S connect per answer it invents.
    many = tuple(f"93.184.216.{i}" for i in range(1, 21))
    candidates = wd._pinned_targets("https://hooks.example.com/cb",
                                    resolver=_resolver(*many))
    assert len(candidates) == wd.MAX_PINNED_ADDRESSES


def test_the_pinned_request_reaches_the_vetted_peer_on_the_wire(monkeypatch):
    """The pin is not string surgery: a REAL socket proves the request lands on
    the vetted address while the server reads the original ``Host``.

    The address policy is monkeypatched to admit loopback *only* here — the
    policy itself is pinned by its own tests above and in ``test_cimd_ssrf``.
    What this proves is the MECHANISM: rewrite → dial the vetted IP; ``Host`` →
    the name the subscriber's vhost expects; path/query/body intact.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import tortoise.security as sec

    got: dict = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            got["host"] = self.headers.get("Host")
            got["path"] = self.path
            got["body"] = self.rfile.read(length)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    port = server.server_address[1]
    monkeypatch.setattr(sec, "is_global_address", lambda addr: True)
    try:
        status, error = wd.WebhookTransport(
            resolver=_resolver("127.0.0.1")).post(
                f"http://hooks.example.com:{port}/cb?x=1", b'{"k":1}',
                {"Content-Type": "application/json"})
        thread.join(timeout=10)
    finally:
        server.server_close()
    assert (status, error) == (200, None)
    assert got["host"] == f"hooks.example.com:{port}", got
    assert got["path"] == "/cb?x=1"
    assert got["body"] == b'{"k":1}'


def test_the_pinned_request_verifies_tls_against_the_name_not_the_pinned_ip(
        monkeypatch, tmp_path):
    """The HTTPS half, end to end over a REAL TLS socket.

    Every real subscription uses https, and the pin dials an IP literal while
    keeping the name for SNI. If ``extensions={'sni_hostname': ...}`` did not
    reach ``start_tls``, certificate verification would run against the DIALED
    ADDRESS and every HTTPS delivery would fail. So: a TLS server holding a
    self-signed certificate issued for ``hooks.example.com``, reached at
    127.0.0.1 — a 200 proves verification used the NAME (an IP certificate
    check against this cert could not succeed), and the server's own SNI
    callback proves the name was sent.
    """
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import httpx
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    import tortoise.security as sec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hooks.example.com")])
    import datetime as _dt

    now = _dt.datetime.now(_dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("hooks.example.com")]),
            critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))

    got: dict = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            got["host"] = self.headers.get("Host")
            got["path"] = self.path
            got["body"] = self.rfile.read(length)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    def _sni(sslobj, server_name, sslctx):
        got["sni"] = server_name
        return None

    ctx.sni_callback = _sni
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    port = server.server_address[1]
    # Trust ONLY the throwaway CA: a verification that ran against the pinned IP
    # (or against the default store) cannot produce a 200 here.
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kwargs: real_client(
            verify=ssl.create_default_context(cafile=str(cert_path)),
            **kwargs))
    monkeypatch.setattr(sec, "is_global_address", lambda addr: True)
    try:
        status, error = wd.WebhookTransport(
            resolver=_resolver("127.0.0.1")).post(
                f"https://hooks.example.com:{port}/cb?x=1", b'{"k":1}', {})
        thread.join(timeout=10)
    finally:
        server.server_close()
    assert (status, error) == (200, None), (status, error, got)
    assert got["sni"] == "hooks.example.com", got
    assert got["host"] == f"hooks.example.com:{port}", got
    assert got["path"] == "/cb?x=1"
    assert got["body"] == b'{"k":1}'


def test_a_caller_supplied_host_header_cannot_duplicate_the_pinned_one(monkeypatch):
    """The pin OWNS ``Host``: a caller-supplied ``host`` in ANY case spelling is
    DROPPED rather than left beside ours.

    Two Host headers make h11 refuse the request outright
    (``LocalProtocolError: Found multiple Host: headers``), which turns the
    override into a hard delivery failure and then, through the attempt ceiling,
    into a DISABLED subscription. The failure is fail-closed, so this is
    availability rather than routing — but the seam advertises header injection.
    """
    import httpx

    seen: dict = {}

    class _Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kwargs):
            seen.update(kwargs["headers"])
            return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(httpx, "Client", _Client)
    status, error = wd.WebhookTransport(
        resolver=_resolver("93.184.216.34")).post(
            "https://hooks.example.com/cb", b"{}",
            {"host": "attacker.example", "Content-Type": "application/json"})
    assert (status, error) == (200, None), (status, error)
    host_keys = [k for k in seen if k.lower() == "host"]
    assert host_keys == ["Host"], seen
    assert seen["Host"] == "hooks.example.com", seen


def test_the_env_ca_bundle_still_applies_despite_trust_env_false(monkeypatch):
    """``trust_env=False`` is load-bearing (an env proxy would re-resolve the
    name and discard the pin) — but httpx reads ``SSL_CERT_FILE`` /
    ``SSL_CERT_DIR`` ONLY when ``trust_env`` is ON, so switching it off silently
    dropped the CA seam an operator-configured deployment relies on: every https
    delivery would fail verification and the subscription would eventually be
    disabled, with the cause appearing nowhere in the diff.

    The transport therefore restores that seam explicitly — and leaves ``verify``
    unset when the environment sets neither, so the default path is httpx's own.
    """
    import ssl

    import httpx

    captured: dict = {}
    context_calls: list = []
    sentinel = ssl.create_default_context()

    class _Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *a, **k):
            return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(httpx, "Client", _Client)
    monkeypatch.setattr(
        ssl, "create_default_context",
        lambda **kwargs: (context_calls.append(kwargs), sentinel)[1])
    transport = wd.WebhookTransport(resolver=_resolver("93.184.216.34"))

    for key in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(key, raising=False)
    assert transport.post("https://hooks.example.com/cb", b"{}", {})[0] == 200
    assert "verify" not in captured, captured
    assert context_calls == []

    monkeypatch.setenv("SSL_CERT_FILE", "/operator/ca.pem")
    assert transport.post("https://hooks.example.com/cb", b"{}", {})[0] == 200
    assert captured["verify"] is sentinel, captured
    assert captured["trust_env"] is False, captured
    assert context_calls == [{"cafile": "/operator/ca.pem", "capath": None}]


def test_the_connect_loop_spends_one_budget_across_all_vetted_addresses(
        monkeypatch):
    """The worst case for ONE delivery is ``timeout_s``, not N × ``timeout_s``
    (found in review: the cap bounded COUNT, not TIME).

    The address cap bounds the loop by COUNT. Without a shared deadline a
    hostile resolver answering eight blackholed global addresses turns one event
    into ~80 s at the 10 s default (vs ~10 s before the pin), and
    ``dispatch_pending`` stops that subscription's batch on the first failure.
    The clock is faked so the assertion is about the BUDGET, not about waiting.
    """
    import types

    import httpx

    attempts: list[float] = []
    clock = {"now": 0.0}
    # Each connect attempt burns 4 s of (fake) wall clock and then fails.
    monkeypatch.setattr(wd, "time", types.SimpleNamespace(
        monotonic=lambda: clock["now"],
        sleep=lambda s: None))

    class _Client:
        def __init__(self, **kwargs):
            attempts.append(kwargs["timeout"])

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, **kwargs):
            clock["now"] += 4.0
            raise httpx.ConnectTimeout("blackholed")

    monkeypatch.setattr(httpx, "Client", _Client)
    many = tuple(f"93.184.216.{i}" for i in range(1, 21))
    status, error = wd.WebhookTransport(
        timeout_s=10, resolver=_resolver(*many)).post(
            "https://hooks.example.com/cb", b"{}", {})
    assert status is None
    assert "budget" in error, error
    # 10s budget, 4s per attempt: 10 → 6 → 2, then exhausted (the 4th candidate
    # never gets a client). Pre-fix this was 8 attempts of a fresh 10 s each.
    assert attempts == [10.0, 6.0, 2.0], attempts


def test_a_rebound_subscription_is_refused_and_recorded_as_a_receipt(sdk_factory):
    """#8103 target: the refusal is a RECEIPT, never a silent success.

    Registration accepts ``hooks.example.com`` (it does not resolve); between
    registration and dispatch the name is re-pointed at loopback. The delivery
    must fail with the reason on the receipt, leave the cursor where it was, and
    disable the subscription only through the ordinary attempt ceiling.
    """
    import datetime

    sdk = _seed(sdk_factory, n=1)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")
    summary = wd.dispatch_pending(
        proj, transport=wd.WebhookTransport(resolver=_resolver("127.0.0.1")),
        now=datetime.datetime.now(datetime.UTC))
    assert summary["delivered"] == 0 and summary["failed"] == 1
    receipt = wd.read_receipts(proj, sub["sub_id"])[0]
    assert receipt["status"] == "retrying"
    assert "non-global address" in receipt["error"]
    assert "127.0.0.1" in receipt["error"]
    record = wd.get_subscription(proj, sub["sub_id"])
    assert record["cursor"] == 0 and record["attempts"] == 1
    assert record["active"] is True
    assert "non-global address" in record["last_error"]


def test_the_address_policy_has_exactly_one_home():
    """#8103 Scope: reuse the registration predicate — do not grow a second list.

    ``security.is_global_address`` is the one implementation: the registration
    gate, the connect-time resolver and ``cimd.is_public_address`` all answer
    with it, so the addresses one refuses are exactly the addresses the others
    refuse (this is the drift pin, in the spirit of
    ``test_guard_covers_every_host_the_shared_loopback_predicate_refuses``).
    """
    import ipaddress

    from tortoise import cimd
    from tortoise.security import is_global_address

    addresses = [
        "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
        "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
        "240.0.0.1", "192.0.0.1", "198.18.0.1", "192.88.99.1",
        "::1", "fc00::1", "fe80::1", "fec0::1", "64:ff9b::1.2.3.4",
        "::ffff:127.0.0.1",
        "8.8.8.8", "1.1.1.1", "2606:4700::1111", "::ffff:8.8.8.8",
    ]
    for text in addresses:
        addr = ipaddress.ip_address(text)
        assert cimd.is_public_address(addr) == is_global_address(addr), text
    # ...but a BEHAVIOURAL comparison of two copies cannot detect the drift this
    # pins: if the algorithm were re-inlined into ``cimd``, both copies would
    # agree on every address above and the assertion would still pass (#9034
    # of a delegation). So pin the SOURCE: ``cimd.is_public_address`` must be a
    # pure delegation — one ``return`` of a call to ``is_global_address`` and no
    # classification of its own.
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(cimd.is_public_address)))
    fn = tree.body[0]
    body = fn.body[1:] if ast.get_docstring(fn) else fn.body
    assert len(body) == 1 and isinstance(body[0], ast.Return), ast.dump(fn)
    call = body[0].value
    assert isinstance(call, ast.Call), ast.dump(call)
    callee = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(
        call.func, "id", "")
    assert callee == "is_global_address", ast.dump(call)

    # And the non-global classes ``is_global`` ALONE lets through are refused by
    # the shared predicate — named rather than counted here (the full
    # enumeration lives in tests/test_cimd_ssrf.py): multicast and the 6to4 relay
    # anycast are asserted directly below.
    assert not is_global_address(ipaddress.ip_address("224.0.0.1"))
    assert not is_global_address(ipaddress.ip_address("192.88.99.1"))


# ── REST surface ──────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch, tmp_path):
    """Auth-override harness (mirrors tests/test_hosted_volunteer_context.py)."""
    import tempfile

    from fastapi.testclient import TestClient

    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app, get_current_org

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        app.dependency_overrides[get_current_org] = lambda: dict(
            {"org_id": "team-001", "tier": "free", "key_id": None})
        _orig_init = ha_mod.TortoiseSDK.__init__

        def _patched_init(self, db_path_arg=None, *, namespace=None,
                          graph_name=None, **kwargs):
            _orig_init(self, db_path, namespace=namespace, graph_name=graph_name)

        ha_mod.TortoiseSDK.__init__ = _patched_init
        os.environ["TORTOISE_DB_PATH"] = db_path
        ha_mod._FALLBACK_KEEPALIVE.clear()
        try:
            with TestClient(app) as tc:
                yield tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            ha_mod.TortoiseSDK.__init__ = _orig_init
            app.dependency_overrides.clear()


def test_rest_registration_lifecycle(client):
    created = client.post("/v1/context/subscriptions",
                          json={"url": "https://hooks.example.com/cb",
                                "types": ["PointAdded"],
                                "description": "pilot"})
    assert created.status_code == 201, created.text
    body = created.json()
    sub_id = body["sub_id"]
    assert body["secret"].startswith("whsec_") and body["active"] is True

    listed = client.get("/v1/context/subscriptions")
    assert listed.status_code == 200
    subs = listed.json()["subscriptions"]
    assert [s["sub_id"] for s in subs] == [sub_id]
    assert "secret" not in subs[0] and subs[0]["secret_set"] is True

    # A fresh subscription has no receipts yet.
    empty = client.get(f"/v1/context/subscriptions/{sub_id}/deliveries")
    assert empty.status_code == 200 and empty.json()["deliveries"] == []

    deleted = client.delete(f"/v1/context/subscriptions/{sub_id}")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert client.get("/v1/context/subscriptions").json()["subscriptions"] == []
    assert client.delete(f"/v1/context/subscriptions/{sub_id}").status_code == 404
    assert client.get(
        "/v1/context/subscriptions/sub_missing/deliveries").status_code == 404


def test_rest_rejects_ssrf_target_and_unknown_type_and_bad_body(client):
    bad_url = client.post("/v1/context/subscriptions",
                          json={"url": "http://127.0.0.1:8080/cb"})
    assert bad_url.status_code == 422, bad_url.text
    assert "globally routable" in json.dumps(bad_url.json())

    bad_type = client.post("/v1/context/subscriptions",
                           json={"url": "https://hooks.example.com/cb",
                                 "types": ["Nope"]})
    assert bad_type.status_code == 422
    assert "unknown event type" in json.dumps(bad_type.json())

    missing_url = client.post("/v1/context/subscriptions", json={})
    assert missing_url.status_code == 422


def test_rest_reports_a_refused_cache_write_as_17_1_not_a_crypto_failure(
        client, monkeypatch):
    """#9233: a §17.1 refusal must not be answered as "encryption key not
    configured".

    `DirectCacheWriteRefused` subclasses `RuntimeError`, and the create door's
    `RuntimeError` arm exists for the crypto fail-loud contract, so an unmapped
    refusal sent the operator to the wrong knob (and to a 503, not a 500).
    """
    from tortoise import webhook_delivery as wd
    from tortoise.projection import DirectCacheWriteRefused

    def _refuse(*_a, **_kw):
        raise DirectCacheWriteRefused("§17.1: no declaration in flight")

    monkeypatch.setattr(wd, "create_subscription", _refuse)
    r = client.post("/v1/context/subscriptions",
                    json={"url": "https://hooks.example.com/cb"})

    assert r.status_code == 500, r.text
    detail = json.dumps(r.json())
    assert "17.1" in detail, detail
    assert "encryption key" not in detail, (
        "a refused cache write is still reported as a missing encryption key, "
        "so the operator is sent to the wrong knob"
    )


def test_rest_requires_auth(client):
    """No dependency override → the REAL auth dependency → 401, never a
    subscription. Guards the fail-closed half of a write surface."""
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app

    app.dependency_overrides.clear()
    with TestClient(app) as tc:
        r = tc.post("/v1/context/subscriptions",
                    json={"url": "https://hooks.example.com/cb"})
        assert r.status_code == 401, r.text
        assert tc.get("/v1/context/subscriptions").status_code == 401
        assert tc.delete("/v1/context/subscriptions/sub_x").status_code == 401
        assert tc.get("/v1/context/subscriptions/sub_x/deliveries").status_code == 401
    assert ha_mod  # imported for the harness parity above


def test_more_pending_compares_against_the_page_that_was_read(sdk_factory):
    """#8447 row #6: `more_pending` must test the page, not the raw `batch`.

    Pre-#8447 the read was clamped to `MAX_PAGE` while the comparison used the
    UNCLAMPED ``batch``, so for any ``batch`` above the bound
    ``len(events) >= batch`` was never true: a stream with more to deliver
    reported ``more_pending: 0`` — the same short-page-reads-as-drained defect
    one layer out. Above the bound the two numbers now agree, so this asserts
    the clamped page is what drove the answer.
    """
    from tortoise import event_store

    sdk = sdk_factory(ensure_schema=True)
    proj = sdk._get_proj()
    # LIVE ts, not a fixed stamp: `poll_events` purges rows older than the
    # retention window, and a fixed date would make the seed retention bait
    # (see tests/test_8447_read_after_page_bound.py's `_seed`).
    from datetime import datetime

    proj.g.query(
        "UNWIND range(1, $n) AS i CREATE (:GraphEvent {seq: i, "
        "event_id: 'e' + toString(i), type: 'PointAdded', "
        "ts: $ts, payload: '{}'})",
        params={"n": event_store.MAX_PAGE + 1,
                "ts": datetime.now(UTC).isoformat()},
    )
    wd.create_subscription(proj, url="https://hooks.example.com/cb",
                           types=["PointAdded"])
    # 503 on the first attempt stops delivery immediately; `more_pending` is
    # decided from the READ, before any egress, so the counter is still pinned.
    summary = wd.dispatch_pending(proj, transport=FakeTransport([503]),
                                  batch=event_store.MAX_PAGE + 4000)
    assert summary["more_pending"] == 1, summary


def test_a_batch_below_one_delivers_nothing_instead_of_clamping_to_one(sdk_factory):
    """#8447 row #6: `batch` is a PAGE SIZE — an ask for none delivers none.

    The page used to be ``max(1, min(int(batch), MAX_PAGE))``, so ``batch=0``
    delivered exactly ONE event and no field reported the rewrite: the caller's
    ask was silently replaced by a different one. Above the bound that rewrite
    is at least MARKED by ``more_pending``; below 1 there is nothing to mark it
    with, so the ask is answered literally (and the cursor does not move).

    ``True``/``False`` are here for the same reason `read_after` refuses them:
    ``bool`` is an ``int`` subclass, so ``int(True) == 1`` would otherwise be a
    legal page size — a value that is not a page size at all.
    """
    sdk = _seed(sdk_factory, n=3)
    proj = sdk._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb")

    for ask in (0, -5, True, False):
        transport = FakeTransport([200, 200, 200])
        summary = wd.dispatch_pending(proj, transport=transport, batch=ask)
        assert summary["subscriptions"] == 0, (ask, summary)
        assert summary["delivered"] == 0, (ask, summary)
        assert transport.calls == [], (ask, transport.calls)
        assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 0, ask

    # ...and the events are still there for the pass that DOES ask for a page:
    # a delivering pass is what proves the zero/negative asks were not merely
    # "consumed" by a cursor that advanced behind the caller's back.
    transport = FakeTransport([200])
    summary = wd.dispatch_pending(proj, transport=transport, batch=1)
    assert summary["delivered"] == 1, summary
    assert summary["more_pending"] == 1, summary
    assert [json.loads(c[1])["event"]["seq"] for c in transport.calls] == [1]


def test_passive_support_rows_never_dispatch_or_block_later_writes(sdk_factory):
    from tortoise import event_store

    proj = _seed(sdk_factory, n=0)._get_proj()
    url = "https://hooks.example.com/cb"
    kind = "CommitmentSupportMoved"
    with pytest.raises(ValueError, match="unknown event type"):
        wd.create_subscription(proj, url=url, types=[kind])
    sub = wd.create_subscription(proj, url=url)
    transport = FakeTransport()
    for event_type in (kind, "PointAdded"):
        event_store.append_event(proj, event_store.next_seq(proj), event_type,
                                 {"id": "a"}, event_type)
    result = wd.dispatch_pending(proj, transport=transport, batch=1)
    assert not transport.calls and not result["delivered"] and not result["failed"]
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 1
    wd.dispatch_pending(proj, transport=transport, batch=1)
    assert [headers["X-Tortoise-Event"] for _, _, headers in transport.calls] == ["PointAdded"]
