"""Tests for Enc-M1 per-org envelope encryption + key-wrapping seam (#17515)."""
from __future__ import annotations

import base64
import threading
import time

import pytest
from cryptography.exceptions import InvalidTag

from tortoise import secret_store as ss
from tortoise.envelope_crypto import (
    DEK_SIZE,
    ENVELOPE_TEXT_PREFIX,
    ENVELOPE_VERSION,
    DekCache,
    EnvelopeError,
    EnvelopeFormatError,
    EnvelopeKeyDestroyedError,
    InMemoryOrgKeyRepository,
    OrgEnvelopeCipher,
    OrgKeyRecord,
    dek_fingerprint,
    envelope_aad,
    is_envelope,
    is_envelope_text,
    open_envelope,
    open_text,
    parse_header,
    seal,
    seal_text,
    text_to_envelope,
)

_DEK = bytes(range(32))
_CTX = dict(org_id="org_1", graph_id="graph_1", table="session_narrative",
            row_key="sess-1", column="narrative")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _sealed(plaintext: bytes = b"secret prose", **overrides) -> bytes:
    ctx = {**_CTX, **overrides}
    return seal(plaintext, dek=_DEK, key_version=1, **ctx)


# ── envelope format + AAD binding ───────────────────────────────────────────


def test_roundtrip_and_header_layout():
    blob = _sealed(b"hello world")
    assert blob[0] == ENVELOPE_VERSION
    assert is_envelope(blob)
    version, key_version = parse_header(blob)
    assert (version, key_version) == (1, 1)
    assert open_envelope(blob, dek=_DEK, **_CTX) == b"hello world"


def test_aad_binds_every_coordinate():
    blob = _sealed()
    for field in ("org_id", "graph_id", "table", "row_key", "column"):
        changed = {**_CTX, field: "other"}
        with pytest.raises(InvalidTag):
            open_envelope(blob, dek=_DEK, **changed)


def test_aad_refuses_separator_and_empty_required_fields():
    with pytest.raises(EnvelopeError, match="\\|"):
        envelope_aad("org|1", "g", "t", "r", "c")
    with pytest.raises(EnvelopeError, match="non-empty"):
        envelope_aad("", "g", "t", "r", "c")
    # graph_id is optional (org-scoped secrets).
    assert envelope_aad("o", "", "t", "r", "c") == b"o||t|r|c"


def test_tamper_and_wrong_key_fail_closed():
    blob = bytearray(_sealed())
    blob[-1] ^= 0x01
    with pytest.raises(InvalidTag):
        open_envelope(bytes(blob), dek=_DEK, **_CTX)
    with pytest.raises(InvalidTag):
        open_envelope(_sealed(), dek=bytes(reversed(_DEK)), **_CTX)


def test_malformed_envelopes_raise_format_error():
    with pytest.raises(EnvelopeFormatError):
        parse_header(b"short")
    with pytest.raises(EnvelopeFormatError):
        parse_header(b"\x02" + b"\x00" * 40)
    blob = bytearray(_sealed())
    blob[0] = 9
    with pytest.raises(EnvelopeFormatError, match="unsupported"):
        open_envelope(bytes(blob), dek=_DEK, **_CTX)
    with pytest.raises(EnvelopeFormatError, match="key_version"):
        open_envelope(_sealed(), dek=_DEK, expected_key_version=2, **_CTX)


def test_text_transport_roundtrip():
    text = seal_text("narrative prose ✓", dek=_DEK, key_version=1, **_CTX)
    assert text.startswith(ENVELOPE_TEXT_PREFIX)
    assert is_envelope_text(text)
    assert not is_envelope_text("plain legacy value")
    assert text_to_envelope("plain legacy value") is None
    assert open_text(text, dek=_DEK, **_CTX) == "narrative prose ✓"
    decoded = text_to_envelope(text)
    assert decoded is not None and decoded[0] == ENVELOPE_VERSION
    with pytest.raises(EnvelopeFormatError):
        text_to_envelope(ENVELOPE_TEXT_PREFIX + "not base64!!!")


# ── DEK cache: LRU, TTL, bytearray storage, singleflight ────────────────────


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_dek_cache_stores_bytearray_and_zeroizes_evictions():
    cache = DekCache(max_entries=2)
    cache.put(("org", 1), b"\x01" * DEK_SIZE)
    cache.put(("org", 2), b"\x02" * DEK_SIZE)
    stored = cache._entries[("org", 2)][1]  # type: ignore[attr-defined]
    assert isinstance(stored, bytearray)
    # Touch org/1 so org/2 is the LRU victim.
    assert cache.get(("org", 1)) == b"\x01" * DEK_SIZE
    cache.put(("org", 3), b"\x03" * DEK_SIZE)
    assert cache.get(("org", 2)) is None
    assert bytes(stored) == b"\x00" * DEK_SIZE
    assert cache.get(("org", 1)) == b"\x01" * DEK_SIZE
    assert cache.get(("org", 3)) == b"\x03" * DEK_SIZE
    assert len(cache) == 2


def test_dek_cache_ttl_expires_and_zeroizes():
    clock = _Clock()
    cache = DekCache(ttl_seconds=10.0, clock=clock)
    cache.put(("org", 1), b"\x05" * DEK_SIZE)
    buf = cache._entries[("org", 1)][1]  # type: ignore[attr-defined]
    clock.now += 9.9
    assert cache.get(("org", 1)) == b"\x05" * DEK_SIZE
    clock.now += 0.2
    assert cache.get(("org", 1)) is None
    assert bytes(buf) == b"\x00" * DEK_SIZE
    assert len(cache) == 0
    # An entry nobody reads still expires: the sweep zeroizes it without a get.
    cache.put(("org", 2), b"\x06" * DEK_SIZE)
    buf2 = cache._entries[("org", 2)][1]  # type: ignore[attr-defined]
    clock.now += 10.0
    assert len(cache) == 0 and cache.keys() == []
    assert bytes(buf2) == b"\x00" * DEK_SIZE


def test_dek_cache_singleflight_coalesces_concurrent_loads():
    cache = DekCache()
    calls = []
    started = threading.Barrier(9)

    def loader() -> bytes:
        calls.append(1)
        time.sleep(0.05)
        return b"\x07" * DEK_SIZE

    results: list[bytes] = []
    errors: list[BaseException] = []

    def worker():
        started.wait()
        try:
            results.append(cache.get_or_load(("org", 1), loader))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    started.wait()
    for t in threads:
        t.join()
    assert not errors
    assert len(calls) == 1
    assert results == [b"\x07" * DEK_SIZE] * 8
    assert cache.loads == 1


def test_dek_cache_evict_org_clears_only_that_org():
    cache = DekCache()
    cache.put(("org_a", 1), b"\x01" * DEK_SIZE)
    cache.put(("org_a", 2), b"\x02" * DEK_SIZE)
    cache.put(("org_b", 1), b"\x03" * DEK_SIZE)
    assert cache.evict_org("org_a") == 2
    assert cache.get(("org_a", 1)) is None and cache.get(("org_a", 2)) is None
    assert cache.get(("org_b", 1)) == b"\x03" * DEK_SIZE


def test_shred_during_an_in_flight_dek_load_never_re_caches_the_dek():
    """shred_org must win over a load that was already running (#17521 review)."""
    from tortoise.envelope_crypto import OrgEnvelopeCipher

    started = threading.Event()
    release = threading.Event()
    base = _env_provider()

    class _BlockingProvider:
        name = base.name
        kms_key_uri = getattr(base, "kms_key_uri", "")

        def wrap(self, dek: bytes) -> bytes:
            return base.wrap(dek)

        def unwrap(self, wrapped: bytes) -> bytes:
            started.set()
            release.wait(timeout=5)
            return base.unwrap(wrapped)

    cipher = OrgEnvelopeCipher(
        repository=InMemoryOrgKeyRepository(), provider=_BlockingProvider()
    )
    blob = cipher.encrypt(b"shred me", **_CTX)
    cipher.cache.clear()  # force the decrypt below to load the DEK cold
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            cipher.decrypt(blob, **_CTX)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(timeout=5)
    cipher.shred_org("org_1")
    release.set()
    thread.join(timeout=5)
    assert len(cipher.cache) == 0
    assert errors and isinstance(errors[0], EnvelopeKeyDestroyedError)


# ── KeyWrappingProvider seam ────────────────────────────────────────────────


def _env_provider(master: bytes | None = None, previous: bytes | None = None):
    env = {ss.ORG_MASTER_KEY_ENV: _b64(master or b"\x11" * 32)}
    if previous is not None:
        env[ss.ORG_MASTER_KEY_PREVIOUS_ENV] = _b64(previous)
    return ss.EnvKeyWrappingProvider(env)


def test_env_wrapping_provider_roundtrip_and_rotation():
    old = b"\x11" * 32
    new = b"\x22" * 32
    old_provider = _env_provider(old)
    wrapped = old_provider.wrap(b"\x33" * DEK_SIZE)
    assert old_provider.unwrap(wrapped) == b"\x33" * DEK_SIZE
    # Rotated env: active new, previous old — old wrapped DEK still unwraps.
    rotated = _env_provider(new, previous=old)
    assert rotated.unwrap(wrapped) == b"\x33" * DEK_SIZE
    with pytest.raises(ss.KeyStoreError):
        _env_provider(b"\x44" * 32).unwrap(wrapped)


def test_env_wrapping_provider_missing_or_bad_master_fails_closed():
    with pytest.raises(ss.KeyStoreError, match=ss.ORG_MASTER_KEY_ENV):
        ss.EnvKeyWrappingProvider({})
    with pytest.raises(ss.KeyStoreError, match="base64"):
        ss.EnvKeyWrappingProvider({ss.ORG_MASTER_KEY_ENV: "not base64 !!"})
    with pytest.raises(ss.KeyStoreError, match="32 bytes"):
        ss.EnvKeyWrappingProvider({ss.ORG_MASTER_KEY_ENV: _b64(b"short")})


class _FakeGcpClient:
    def encrypt(self, request):
        class R:
            ciphertext = b"gcp:" + request["plaintext"][::-1]

        return R()

    def decrypt(self, request):
        class R:
            plaintext = request["ciphertext"][4:][::-1]

        return R()


class _FakeAwsClient:
    def encrypt(self, **kwargs):
        return {"CiphertextBlob": b"aws:" + kwargs["Plaintext"][::-1]}

    def decrypt(self, **kwargs):
        return {"Plaintext": kwargs["CiphertextBlob"][4:][::-1]}


def test_cloud_kms_providers_wrap_and_unwrap_roundtrip():
    dek = b"\x55" * DEK_SIZE
    gcp = ss.GcpKmsKeyWrappingProvider("projects/p/locations/l/keyRings/r/cryptoKeys/k",
                                       client=_FakeGcpClient())
    assert gcp.name == "gcp_kms"
    assert gcp.unwrap(gcp.wrap(dek)) == dek

    aws = ss.AwsKmsKeyWrappingProvider("arn:aws:kms:key/abc", client=_FakeAwsClient())
    assert aws.name == "aws_kms"
    assert aws.unwrap(aws.wrap(dek)) == dek


def test_factory_selects_provider_and_fails_closed_on_misconfiguration():
    env = {ss.ORG_MASTER_KEY_ENV: _b64(b"\x11" * 32)}
    assert ss.open_key_wrapping_provider(env=env).name == "env"
    gcp = ss.open_key_wrapping_provider("gcp_kms", env={
        ss.ORG_GCP_KMS_KEY_NAME_ENV: "projects/p/locations/l/keyRings/r/cryptoKeys/k"
    }, client=_FakeGcpClient())
    assert gcp.name == "gcp_kms" and gcp.kms_key_uri.endswith("/cryptoKeys/k")
    aws = ss.open_key_wrapping_provider("aws_kms", env={
        ss.ORG_AWS_KMS_KEY_ID_ENV: "alias/org-dek",
        ss.ORG_AWS_KMS_REGION_ENV: "us-east-1",
    }, client=_FakeAwsClient())
    assert aws.name == "aws_kms" and aws.kms_key_uri == "alias/org-dek"
    with pytest.raises(ss.KeyStoreError, match="gcp_kms"):
        ss.open_key_wrapping_provider("gcp_kms", env={})
    with pytest.raises(ss.KeyStoreError, match="aws_kms"):
        ss.open_key_wrapping_provider("aws_kms", env={})
    with pytest.raises(ss.KeyStoreError, match="not a supported"):
        ss.open_key_wrapping_provider("magic", env=env)


# ── OrgEnvelopeCipher: versioning, AAD binding, crypto-shredding ────────────


def _cipher(repo: InMemoryOrgKeyRepository | None = None, **kwargs):
    repo = repo or InMemoryOrgKeyRepository()
    return OrgEnvelopeCipher(
        repository=repo, provider=_env_provider(), **kwargs
    ), repo


def test_cipher_roundtrip_text_and_binary_reuses_version_and_cache():
    cipher, repo = _cipher()
    blob = cipher.encrypt(b"raw payload", **_CTX)
    assert cipher.decrypt(blob, **_CTX) == b"raw payload"
    text = cipher.encrypt_text("prose ✓", **_CTX)
    assert text.startswith(ENVELOPE_TEXT_PREFIX)
    assert cipher.decrypt_text(text, **_CTX) == "prose ✓"
    active = repo.load_active("org_1")
    assert active is not None
    assert active.key_version == 1
    assert active.kms_provider == "env"
    assert active.dek_fingerprint == dek_fingerprint(cipher._dek_for(active))
    # A cold process over the same repository unwraps once, then serves the cache.
    cold, _ = _cipher(repo=repo)
    assert cold.decrypt(blob, **_CTX) == b"raw payload"
    assert cold.cache.loads == 1
    again = cold.encrypt_text("again", **_CTX)
    assert cold.decrypt_text(again, **_CTX) == "again"
    assert again.startswith(ENVELOPE_TEXT_PREFIX)
    assert cold.cache.loads == 1


def test_cipher_wrong_org_or_row_key_fails_closed():
    cipher, _repo = _cipher()
    blob = cipher.encrypt(b"secret", **_CTX)
    # Another org gets its own DEK; the copied ciphertext does not authenticate.
    cipher.encrypt(b"x", **{**_CTX, "org_id": "org_2"})
    with pytest.raises(InvalidTag):
        cipher.decrypt(blob, **{**_CTX, "org_id": "org_2"})
    with pytest.raises(InvalidTag):
        cipher.decrypt(blob, **{**_CTX, "row_key": "sess-2"})


def test_cipher_crypto_shredding_destroys_rows_and_evicts_cache():
    cipher, repo = _cipher()
    blob = cipher.encrypt(b"shred me", **_CTX)
    assert len(cipher.cache) == 1
    assert cipher.shred_org("org_1") == 1
    assert repo.load_key("org_1", 1) is None
    assert len(cipher.cache) == 0
    with pytest.raises(EnvelopeKeyDestroyedError):
        cipher.decrypt(blob, **_CTX)
    # A fresh key issues a NEW version; the old ciphertext stays unrecoverable.
    fresh = cipher.encrypt(b"new era", **_CTX)
    assert parse_header(fresh)[1] == 2
    assert cipher.decrypt(fresh, **_CTX) == b"new era"
    with pytest.raises(EnvelopeKeyDestroyedError):
        cipher.decrypt(blob, **_CTX)


def test_cipher_provider_mismatch_fails_closed_unless_resolved():
    fake_aws = ss.AwsKmsKeyWrappingProvider("arn:aws:kms:key/abc", client=_FakeAwsClient())
    record = OrgKeyRecord(
        org_id="org_x",
        key_version=1,
        status="active",
        kms_provider="aws_kms",
        kms_key_uri="arn:aws:kms:key/abc",
        wrapped_dek=fake_aws.wrap(b"\x66" * DEK_SIZE),
        dek_fingerprint=dek_fingerprint(b"\x66" * DEK_SIZE),
    )
    repo = InMemoryOrgKeyRepository()
    repo._keys["org_x"] = {1: record}  # simulate a row written under another provider
    ctx = {**_CTX, "org_id": "org_x"}
    env_cipher = OrgEnvelopeCipher(repository=repo, provider=_env_provider())
    blob = seal(b"value", dek=b"\x66" * DEK_SIZE, key_version=1, **ctx)
    with pytest.raises(EnvelopeError, match="kms_provider"):
        env_cipher.decrypt(blob, **ctx)
    resolved = OrgEnvelopeCipher(
        repository=repo,
        provider=_env_provider(),
        provider_resolver=lambda name, uri: fake_aws if name == "aws_kms" else None,
    )
    assert resolved.decrypt(blob, **ctx) == b"value"


def test_warm_cache_cannot_bypass_destroyed_status_or_provider_mismatch():
    cipher, repo = _cipher()
    blob = cipher.encrypt(b"secret", **_CTX)
    assert cipher.decrypt(blob, **_CTX) == b"secret"  # cache is now warm
    assert len(cipher.cache) == 1

    # Another process flips the row to destroyed: the warm DEK must not keep
    # decrypting. The cache entry is evicted on observing the destroyed row.
    active = repo._keys["org_1"][1]
    repo._keys["org_1"][1] = OrgKeyRecord(
        **{**active.__dict__, "status": "destroyed"}
    )
    with pytest.raises(EnvelopeKeyDestroyedError):
        cipher.decrypt(blob, **_CTX)
    assert len(cipher.cache) == 0

    # A cipher configured with a different provider but sharing the warm cache
    # still fails closed on the provider mismatch.
    cipher2, repo2 = _cipher()
    blob2 = cipher2.encrypt(b"secret2", **_CTX)
    aws = ss.AwsKmsKeyWrappingProvider("arn:aws:kms:key/abc", client=_FakeAwsClient())
    wrong = OrgEnvelopeCipher(
        repository=repo2, provider=aws, cache=cipher2.cache
    )
    with pytest.raises(EnvelopeError, match="kms_provider"):
        wrong.decrypt(blob2, **_CTX)
