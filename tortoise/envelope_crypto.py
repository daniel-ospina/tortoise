"""Per-organization AES-256-GCM envelope encryption (Enc-M1, #17515).

Why this module exists: at-rest secrets and raw payloads were protected by a
single process-wide Fernet key (`TORTOISE_ENCRYPTION_KEY`), which has two
properties a multi-tenant product cannot ship:

1. one key protects every org, so erasing one org requires re-writing every
   ciphertext rather than destroying one key row; and
2. the data key lives in the process environment forever and cannot be
   rotated without re-encrypting every row.

This module implements the application-layer envelope used for *non-indexed*
high-sensitivity columns: a per-org Data Encryption Key (DEK) wraps each value,
the DEK is wrapped by a pooled Master Key (KEK) managed by a pluggable
`KeyWrappingProvider` (local env KEK, GCP Cloud KMS, or AWS KMS — see
`tortoise.secret_store`), and plaintext DEKs are cached in a bounded LRU with a
15-minute TTL and singleflight coalescing.

Envelope format (v1), binary::

    [0x01][key_version: u16 BE][nonce: 12B][ciphertext][tag: 16B]

`ciphertext || tag` is what `cryptography.hazmat.primitives.ciphers.aead.AESGCM`
returns (the tag is the trailing 16 bytes). Every value is bound to its exact
location by mandatory AAD::

    f"{org_id}|{graph_id}|{table}|{row_key}|{column}"

so copying a ciphertext to another org, graph, row, column, or table fails
authentication (`cryptography.exceptions.InvalidTag`) rather than decrypting.

Text columns carry the same envelope base64url-encoded behind
:data:`ENVELOPE_TEXT_PREFIX` (``tenv1:``) so a reader can tell an encrypted
value from a legacy plaintext/Fernet one without guessing. `seal` /
`open_envelope` operate on the binary envelope; `seal_text` / `open_text`
apply the transport encoding.
"""
from __future__ import annotations

import base64
import hmac
import os
import struct
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Protocol, runtime_checkable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

__all__ = [
    "DEK_CACHE_MAX_ENTRIES",
    "DEK_CACHE_TTL_SECONDS",
    "DEK_SIZE",
    "ENVELOPE_TEXT_PREFIX",
    "ENVELOPE_VERSION",
    "DekCache",
    "EnvelopeError",
    "EnvelopeFormatError",
    "EnvelopeKeyDestroyedError",
    "InMemoryOrgKeyRepository",
    "OrgEnvelopeCipher",
    "OrgKeyRecord",
    "OrgKeyRepository",
    "dek_fingerprint",
    "envelope_aad",
    "envelope_to_text",
    "is_envelope",
    "is_envelope_text",
    "open_envelope",
    "open_text",
    "parse_header",
    "seal",
    "seal_deterministic",
    "seal_text",
    "seal_text_deterministic",
    "text_to_envelope",
    "use_org_cipher",
]

ENVELOPE_VERSION = 1
_HEADER = struct.Struct(">BH")
HEADER_LEN = _HEADER.size  # 3: version byte + u16 key_version
NONCE_LEN = 12
TAG_LEN = 16
MIN_ENVELOPE_LEN = HEADER_LEN + NONCE_LEN + TAG_LEN
MAX_KEY_VERSION = 0xFFFF
DEK_SIZE = 32

#: Cache bounds from the Enc-M1 acceptance targets (15 min TTL, <= 2,048 DEKs).
DEK_CACHE_MAX_ENTRIES = 2048
DEK_CACHE_TTL_SECONDS = 15 * 60.0

#: Transport prefix for text columns/JSON leaves that hold a binary envelope.
ENVELOPE_TEXT_PREFIX = "tenv1:"

#: Status values stored in `public.org_encryption_keys.status`.
KEY_STATUS_ACTIVE = "active"
KEY_STATUS_RETIRED = "retired"
KEY_STATUS_DESTROYED = "destroyed"


class EnvelopeError(ValueError):
    """Base class for envelope failures (callers already handle ValueError)."""


class EnvelopeFormatError(EnvelopeError):
    """The value is not a v1 envelope, or its header key_version disagrees."""


class EnvelopeKeyDestroyedError(EnvelopeError):
    """The org's key row was crypto-shredded — the value is unrecoverable."""


def dek_fingerprint(dek: bytes) -> str:
    """8-hex sha256 prefix — the only key identity that may reach logs."""
    return sha256(bytes(dek)).hexdigest()[:8]


def envelope_aad(
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
) -> bytes:
    """Mandatory associated data binding an envelope to its exact location.

    `org_id`, `table`, `row_key` and `column` are required (non-empty);
    `graph_id` may be empty for an org-scoped secret. `|` is refused in any
    component: the separator is the field boundary, so allowing it inside a
    value would let two different tuples produce identical AAD.
    """
    fields = (
        ("org_id", org_id),
        ("graph_id", graph_id),
        ("table", table),
        ("row_key", row_key),
        ("column", column),
    )
    for name, value in fields:
        if not isinstance(value, str):
            raise EnvelopeError(f"envelope AAD {name} must be a string, got {type(value).__name__}")
        if "|" in value:
            raise EnvelopeError(f"envelope AAD {name} must not contain '|'")
    for name, value in fields:
        if name != "graph_id" and not value:
            raise EnvelopeError(f"envelope AAD {name} must be non-empty")
    return "|".join(value for _name, value in fields).encode("utf-8")


def parse_header(blob: bytes) -> tuple[int, int]:
    """Return ``(version, key_version)`` from an envelope's header."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise EnvelopeFormatError("envelope must be bytes-like")
    data = bytes(blob)
    if len(data) < MIN_ENVELOPE_LEN:
        raise EnvelopeFormatError(
            f"envelope too short ({len(data)} bytes, need at least {MIN_ENVELOPE_LEN})"
        )
    version, key_version = _HEADER.unpack_from(data, 0)
    if version != ENVELOPE_VERSION:
        raise EnvelopeFormatError(f"unsupported envelope version {version}")
    return version, key_version


def is_envelope(blob: bytes) -> bool:
    """True iff `blob` has a v1 envelope header (does not authenticate it)."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return False
    data = bytes(blob)
    if len(data) < MIN_ENVELOPE_LEN:
        return False
    version, _ = _HEADER.unpack_from(data, 0)
    return version == ENVELOPE_VERSION


def seal(
    plaintext: bytes,
    *,
    dek: bytes,
    key_version: int,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
) -> bytes:
    """Encrypt `plaintext` into a v1 envelope bound to its location by AAD."""
    if not isinstance(plaintext, (bytes, bytearray)):
        raise TypeError("plaintext must be bytes")
    if not isinstance(key_version, int) or not 1 <= key_version <= MAX_KEY_VERSION:
        raise EnvelopeError(f"key_version must be in 1..{MAX_KEY_VERSION}, got {key_version!r}")
    key = bytes(dek)
    if len(key) != DEK_SIZE:
        raise EnvelopeError(f"DEK must be {DEK_SIZE} bytes, got {len(key)}")
    aad = envelope_aad(org_id, graph_id, table, row_key, column)
    nonce = os.urandom(NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, bytes(plaintext), aad)
    return _HEADER.pack(ENVELOPE_VERSION, key_version) + nonce + ct


def open_envelope(
    blob: bytes,
    *,
    dek: bytes,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
    expected_key_version: int | None = None,
) -> bytes:
    """Authenticate and decrypt a v1 envelope.

    Raises `InvalidTag` when the key is wrong or any AAD component differs,
    `EnvelopeFormatError` for a malformed/unsupported header.
    """
    data = bytes(blob)
    _version, key_version = parse_header(data)
    if expected_key_version is not None and key_version != expected_key_version:
        raise EnvelopeFormatError(
            f"envelope key_version {key_version} does not match expected {expected_key_version}"
        )
    key = bytes(dek)
    if len(key) != DEK_SIZE:
        raise EnvelopeError(f"DEK must be {DEK_SIZE} bytes, got {len(key)}")
    nonce = data[HEADER_LEN:HEADER_LEN + NONCE_LEN]
    ct = data[HEADER_LEN + NONCE_LEN:]
    aad = envelope_aad(org_id, graph_id, table, row_key, column)
    return AESGCM(key).decrypt(nonce, ct, aad)


def _deterministic_nonce(dek: bytes, aad: bytes, plaintext: bytes) -> bytes:
    """SIV-style nonce for the journal payload (deterministic by design).

    `journal_event.payload` is compared for equality by SQL predicates, the
    SDK's commit check and the replay collision guard; a random nonce would make
    the same record re-encrypt to different bytes and read as a different
    record. Deriving the nonce from the key + AAD + plaintext keeps the
    identity comparison byte-stable while binding it to the same key and
    location.
    """
    mac = hmac.new(
        bytes(dek),
        b"tortoise-envelope-det-nonce-v1|" + aad + b"|" + bytes(plaintext),
        "sha256",
    ).digest()
    return mac[:NONCE_LEN]


def seal_deterministic(
    plaintext: bytes,
    *,
    dek: bytes,
    key_version: int,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
) -> bytes:
    """Deterministic-seal variant (journal payload only — see `_deterministic_nonce`)."""
    if not isinstance(plaintext, (bytes, bytearray)):
        raise TypeError("plaintext must be bytes")
    if not isinstance(key_version, int) or not 1 <= key_version <= MAX_KEY_VERSION:
        raise EnvelopeError(f"key_version must be in 1..{MAX_KEY_VERSION}, got {key_version!r}")
    key = bytes(dek)
    if len(key) != DEK_SIZE:
        raise EnvelopeError(f"DEK must be {DEK_SIZE} bytes, got {len(key)}")
    aad = envelope_aad(org_id, graph_id, table, row_key, column)
    nonce = _deterministic_nonce(key, aad, bytes(plaintext))
    ct = AESGCM(key).encrypt(nonce, bytes(plaintext), aad)
    return _HEADER.pack(ENVELOPE_VERSION, key_version) + nonce + ct


def seal_text_deterministic(
    plaintext: str,
    *,
    dek: bytes,
    key_version: int,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
) -> str:
    if not isinstance(plaintext, str):
        raise TypeError("plaintext must be str")
    blob = seal_deterministic(
        plaintext.encode("utf-8"),
        dek=dek,
        key_version=key_version,
        org_id=org_id,
        graph_id=graph_id,
        table=table,
        row_key=row_key,
        column=column,
    )
    return envelope_to_text(blob)


def envelope_to_text(blob: bytes) -> str:
    """Transport encoding for a text column: `tenv1:` + base64url envelope."""
    if not is_envelope(blob):
        raise EnvelopeFormatError("value is not a v1 envelope")
    return ENVELOPE_TEXT_PREFIX + base64.urlsafe_b64encode(bytes(blob)).decode("ascii")


def is_envelope_text(value: Any) -> bool:
    """True iff `value` carries the `tenv1:` transport prefix."""
    return isinstance(value, str) and value.startswith(ENVELOPE_TEXT_PREFIX)


def text_to_envelope(value: str) -> bytes | None:
    """Decode a `tenv1:` text value; return None for a legacy value."""
    if not is_envelope_text(value):
        return None
    raw = value[len(ENVELOPE_TEXT_PREFIX):]
    try:
        blob = base64.urlsafe_b64decode(raw.encode("ascii"))
    except Exception as exc:
        raise EnvelopeFormatError(f"encrypted text is not valid base64url: {exc}") from exc
    parse_header(blob)
    return blob


def seal_text(
    plaintext: str,
    *,
    dek: bytes,
    key_version: int,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
) -> str:
    """Encrypt a text value into the `tenv1:` transport form."""
    if not isinstance(plaintext, str):
        raise TypeError("plaintext must be str")
    blob = seal(
        plaintext.encode("utf-8"),
        dek=dek,
        key_version=key_version,
        org_id=org_id,
        graph_id=graph_id,
        table=table,
        row_key=row_key,
        column=column,
    )
    return envelope_to_text(blob)


def open_text(
    value: str,
    *,
    dek: bytes,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
    expected_key_version: int | None = None,
) -> str:
    """Decrypt a `tenv1:` text value."""
    blob = text_to_envelope(value)
    if blob is None:
        raise EnvelopeFormatError("value is not a tenv1 envelope")
    return open_envelope(
        blob,
        dek=dek,
        org_id=org_id,
        graph_id=graph_id,
        table=table,
        row_key=row_key,
        column=column,
        expected_key_version=expected_key_version,
    ).decode("utf-8")


# ── the per-org key record + repository seam ────────────────────────────────


@dataclass(frozen=True)
class OrgKeyRecord:
    """One row of `public.org_encryption_keys` for an org."""

    org_id: str
    key_version: int
    status: str
    kms_provider: str
    kms_key_uri: str
    wrapped_dek: bytes
    dek_fingerprint: str


@runtime_checkable
class OrgKeyRepository(Protocol):
    """Storage seam the cipher uses to read / create / destroy org DEKs."""

    def load_active(self, org_id: str) -> OrgKeyRecord | None: ...
    def load_key(self, org_id: str, key_version: int) -> OrgKeyRecord | None: ...
    def create_active(
        self,
        org_id: str,
        *,
        wrapped_dek: bytes,
        kms_provider: str,
        kms_key_uri: str,
        dek_fingerprint: str,
    ) -> OrgKeyRecord: ...
    def destroy_org(self, org_id: str) -> int: ...


class InMemoryOrgKeyRepository:
    """Thread-safe repository for tests and embedded single-process runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._keys: dict[str, dict[int, OrgKeyRecord]] = {}
        self._last_version: dict[str, int] = {}

    def load_active(self, org_id: str) -> OrgKeyRecord | None:
        with self._lock:
            for record in self._keys.get(org_id, {}).values():
                if record.status == KEY_STATUS_ACTIVE:
                    return record
        return None

    def load_key(self, org_id: str, key_version: int) -> OrgKeyRecord | None:
        with self._lock:
            return self._keys.get(org_id, {}).get(key_version)

    def create_active(
        self,
        org_id: str,
        *,
        wrapped_dek: bytes,
        kms_provider: str,
        kms_key_uri: str,
        dek_fingerprint: str,
    ) -> OrgKeyRecord:
        with self._lock:
            keys = self._keys.setdefault(org_id, {})
            for record in keys.values():
                if record.status == KEY_STATUS_ACTIVE:
                    return record
            version = max(keys, default=0) + 1
            version = max(version, self._last_version.get(org_id, 0) + 1)
            if version > MAX_KEY_VERSION:
                raise EnvelopeError(f"org {org_id} exhausted key versions")
            self._last_version[org_id] = version
            record = OrgKeyRecord(
                org_id=org_id,
                key_version=version,
                status=KEY_STATUS_ACTIVE,
                kms_provider=kms_provider,
                kms_key_uri=kms_key_uri,
                wrapped_dek=bytes(wrapped_dek),
                dek_fingerprint=dek_fingerprint,
            )
            keys[version] = record
            return record

    def destroy_org(self, org_id: str) -> int:
        with self._lock:
            keys = self._keys.pop(org_id, {})
            return len(keys)


# ── bounded LRU plaintext-DEK cache with singleflight coalescing ────────────


def _wipe(buf: bytearray) -> None:
    for i in range(len(buf)):
        buf[i] = 0


class _Flight:
    __slots__ = ("error", "event", "value")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: bytes | None = None
        self.error: BaseException | None = None


class DekCache:
    """Bounded LRU cache of plaintext DEKs keyed `(org_id, key_version)`.

    - max `max_entries` entries (default 2,048), LRU eviction;
    - every entry expires `ttl_seconds` after insertion (default 15 min);
    - plaintext is held in a `bytearray` and zeroized on eviction/expiry/clear;
    - concurrent misses for the same key coalesce into ONE loader call
      (singleflight), so a cold-start stampede does not hammer the KMS.
    """

    def __init__(
        self,
        *,
        max_entries: int = DEK_CACHE_MAX_ENTRIES,
        ttl_seconds: float = DEK_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._max_entries = int(max_entries)
        self._ttl = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int], tuple[float, bytearray]] = OrderedDict()
        self._inflight: dict[tuple[str, int], _Flight] = {}
        self.loads = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def keys(self) -> list[tuple[str, int]]:
        with self._lock:
            return list(self._entries)

    def get(self, key: tuple[str, int]) -> bytes | None:
        with self._lock:
            return self._get_locked(key)

    def _get_locked(self, key: tuple[str, int]) -> bytes | None:
        item = self._entries.get(key)
        if item is None:
            return None
        expires_at, buf = item
        if self._clock() >= expires_at:
            self._entries.pop(key, None)
            _wipe(buf)
            return None
        self._entries.move_to_end(key)
        return bytes(buf)

    def put(self, key: tuple[str, int], dek: bytes) -> None:
        if len(dek) != DEK_SIZE:
            raise EnvelopeError(f"DEK must be {DEK_SIZE} bytes, got {len(dek)}")
        with self._lock:
            self._put_locked(key, bytearray(dek))

    def _put_locked(self, key: tuple[str, int], buf: bytearray) -> None:
        old = self._entries.pop(key, None)
        if old is not None:
            _wipe(old[1])
        self._entries[key] = (self._clock() + self._ttl, buf)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            _evicted_key, (_expires, evicted) = self._entries.popitem(last=False)
            _wipe(evicted)

    def get_or_load(
        self,
        key: tuple[str, int],
        loader: Callable[[], bytes],
    ) -> bytes:
        """Return the cached DEK or load it exactly once across threads."""
        with self._lock:
            hit = self._get_locked(key)
            if hit is not None:
                return hit
            flight = self._inflight.get(key)
            leader = flight is None
            if leader:
                flight = _Flight()
                self._inflight[key] = flight
        assert flight is not None
        if not leader:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            assert flight.value is not None
            return flight.value

        try:
            value = loader()
            if not isinstance(value, (bytes, bytearray)) or len(value) != DEK_SIZE:
                raise EnvelopeError(
                    f"DEK loader must return {DEK_SIZE} bytes, got {type(value).__name__}"
                    + (f" ({len(value)})" if isinstance(value, (bytes, bytearray)) else "")
                )
            if isinstance(value, bytearray):
                # Copy before storing so caller-owned buffers are never aliased.
                value = bytes(value)
            with self._lock:
                self.loads += 1
                self._put_locked(key, bytearray(value))
            flight.value = value
            return value
        except BaseException as exc:  # propagate to waiters, then re-raise
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(key) is flight:
                    del self._inflight[key]
            flight.event.set()

    def evict_key(self, key: tuple[str, int]) -> bool:
        """Drop and zeroize one cached DEK; return whether it was present."""
        with self._lock:
            item = self._entries.pop(key, None)
            if item is None:
                return False
            _wipe(item[1])
            return True

    def evict_org(self, org_id: str) -> int:
        """Drop and zeroize every cached DEK for `org_id`; return the count."""
        with self._lock:
            doomed = [key for key in self._entries if key[0] == org_id]
            for key in doomed:
                _expires, buf = self._entries.pop(key)
                _wipe(buf)
            return len(doomed)

    def clear(self) -> int:
        with self._lock:
            count = len(self._entries)
            for _expires, buf in self._entries.values():
                _wipe(buf)
            self._entries.clear()
            return count


# ── the cipher ───────────────────────────────────────────────────────────────


class OrgEnvelopeCipher:
    """Encrypt/decrypt values with an org's cached DEK.

    `repository` persists the wrapped DEKs; `provider` wraps/unwraps them. A
    row whose `kms_provider` differs from the configured provider is resolved
    through `provider_resolver` when supplied (so an `env` → `gcp_kms` flip can
    still decrypt old rows) and otherwise fails closed.
    """

    def __init__(
        self,
        *,
        repository: OrgKeyRepository,
        provider: Any,
        cache: DekCache | None = None,
        provider_resolver: Callable[[str, str], Any] | None = None,
    ) -> None:
        self._repo = repository
        self._provider = provider
        self._cache = cache if cache is not None else DekCache()
        self._provider_resolver = provider_resolver

    @property
    def cache(self) -> DekCache:
        return self._cache

    def _provider_for(self, record: OrgKeyRecord) -> Any:
        if record.kms_provider == getattr(self._provider, "name", None):
            return self._provider
        if self._provider_resolver is not None:
            resolved = self._provider_resolver(record.kms_provider, record.kms_key_uri)
            if resolved is not None:
                return resolved
        raise EnvelopeError(
            f"org key row uses kms_provider={record.kms_provider!r}, but the "
            f"configured provider is {getattr(self._provider, 'name', None)!r}"
        )

    def _unwrap(self, record: OrgKeyRecord) -> bytes:
        if record.status == KEY_STATUS_DESTROYED or not record.wrapped_dek:
            raise EnvelopeKeyDestroyedError(
                f"org {record.org_id} key v{record.key_version} was destroyed"
            )
        provider = self._provider_for(record)
        try:
            dek = provider.unwrap(record.wrapped_dek)
        except Exception as exc:
            raise EnvelopeError(
                f"could not unwrap org {record.org_id} key v{record.key_version}: {exc}"
            ) from exc
        if len(dek) != DEK_SIZE:
            raise EnvelopeError(
                f"unwrapped DEK for org {record.org_id} v{record.key_version} has "
                f"{len(dek)} bytes (expected {DEK_SIZE})"
            )
        return bytes(dek)

    def _active_record(self, org_id: str) -> OrgKeyRecord:
        record = self._repo.load_active(org_id)
        if record is not None:
            return record
        dek = os.urandom(DEK_SIZE)
        wrapped = self._provider.wrap(dek)
        created = self._repo.create_active(
            org_id,
            wrapped_dek=wrapped,
            kms_provider=str(getattr(self._provider, "name", "")),
            kms_key_uri=str(getattr(self._provider, "kms_key_uri", "")),
            dek_fingerprint=dek_fingerprint(dek),
        )
        if created.dek_fingerprint == dek_fingerprint(dek):
            self._cache.put((org_id, created.key_version), dek)
        return created

    def _dek_for(self, record: OrgKeyRecord) -> bytes:
        key = (record.org_id, record.key_version)
        # Validate status/provider BEFORE the cache: a warm entry must not let a
        # destroyed key (e.g. crypto-shredded by another process) or a
        # misconfigured provider keep decrypting.
        if record.status == KEY_STATUS_DESTROYED or not record.wrapped_dek:
            self._cache.evict_key(key)
            raise EnvelopeKeyDestroyedError(
                f"org {record.org_id} key v{record.key_version} was destroyed"
            )
        self._provider_for(record)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        return self._cache.get_or_load(key, lambda: self._unwrap(record))

    def encrypt(
        self,
        plaintext: bytes,
        *,
        org_id: str,
        graph_id: str,
        table: str,
        row_key: str,
        column: str,
    ) -> bytes:
        record = self._active_record(org_id)
        dek = self._dek_for(record)
        return seal(
            plaintext,
            dek=dek,
            key_version=record.key_version,
            org_id=org_id,
            graph_id=graph_id,
            table=table,
            row_key=row_key,
            column=column,
        )

    def encrypt_deterministic(
        self,
        plaintext: bytes,
        *,
        org_id: str,
        graph_id: str,
        table: str,
        row_key: str,
        column: str,
    ) -> bytes:
        record = self._active_record(org_id)
        dek = self._dek_for(record)
        return seal_deterministic(
            plaintext,
            dek=dek,
            key_version=record.key_version,
            org_id=org_id,
            graph_id=graph_id,
            table=table,
            row_key=row_key,
            column=column,
        )

    def encrypt_text_deterministic(
        self,
        plaintext: str,
        *,
        org_id: str,
        graph_id: str,
        table: str,
        row_key: str,
        column: str,
    ) -> str:
        blob = self.encrypt_deterministic(
            plaintext.encode("utf-8"),
            org_id=org_id,
            graph_id=graph_id,
            table=table,
            row_key=row_key,
            column=column,
        )
        return envelope_to_text(blob)

    def decrypt(
        self,
        blob: bytes,
        *,
        org_id: str,
        graph_id: str,
        table: str,
        row_key: str,
        column: str,
    ) -> bytes:
        _version, key_version = parse_header(blob)
        record = self._repo.load_key(org_id, key_version)
        if record is None:
            raise EnvelopeKeyDestroyedError(
                f"org {org_id} has no key v{key_version} (destroyed or never issued)"
            )
        dek = self._dek_for(record)
        return open_envelope(
            blob,
            dek=dek,
            org_id=org_id,
            graph_id=graph_id,
            table=table,
            row_key=row_key,
            column=column,
            expected_key_version=key_version,
        )

    def encrypt_text(
        self,
        plaintext: str,
        *,
        org_id: str,
        graph_id: str,
        table: str,
        row_key: str,
        column: str,
    ) -> str:
        blob = self.encrypt(
            plaintext.encode("utf-8"),
            org_id=org_id,
            graph_id=graph_id,
            table=table,
            row_key=row_key,
            column=column,
        )
        return envelope_to_text(blob)

    def decrypt_text(
        self,
        value: str,
        *,
        org_id: str,
        graph_id: str,
        table: str,
        row_key: str,
        column: str,
    ) -> str:
        blob = text_to_envelope(value)
        if blob is None:
            raise EnvelopeFormatError("value is not a tenv1 envelope")
        return self.decrypt(
            blob,
            org_id=org_id,
            graph_id=graph_id,
            table=table,
            row_key=row_key,
            column=column,
        ).decode("utf-8")

    def shred_org(self, org_id: str) -> int:
        """Destroy the org's key rows AND evict its cached DEKs immediately."""
        evicted = self._cache.evict_org(org_id)
        destroyed = self._repo.destroy_org(org_id)
        return destroyed if destroyed else evicted




# ── control-plane-backed key repository + default runtime ───────────────────


def _decode_bytea(value: Any) -> bytes:
    """Decode PostgREST's bytea (`\\x...` hex) or a hex/base64 string."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        raw = value.strip()
        if raw.startswith("\\x"):
            return bytes.fromhex(raw[2:])
        if raw.startswith("0x"):
            return bytes.fromhex(raw[2:])
        try:
            return bytes.fromhex(raw)
        except ValueError:
            return base64.b64decode(raw)
    raise EnvelopeError(f"cannot decode wrapped_dek of type {type(value).__name__}")


def _record_from_row(row: Any) -> OrgKeyRecord:
    if not isinstance(row, dict):
        raise EnvelopeError(f"org_encryption_keys row is not an object: {row!r}")
    return OrgKeyRecord(
        org_id=str(row["org_id"]),
        key_version=int(row["key_version"]),
        status=str(row.get("status") or "active"),
        kms_provider=str(row.get("kms_provider") or ""),
        kms_key_uri=str(row.get("kms_key_uri") or ""),
        wrapped_dek=_decode_bytea(row.get("wrapped_dek") or b""),
        dek_fingerprint=str(row.get("dek_fingerprint") or ""),
    )


_KEY_SELECT = [
    "org_id", "key_version", "status", "kms_provider", "kms_key_uri",
    "wrapped_dek", "dek_fingerprint",
]


class ControlPlaneOrgKeyRepository:
    """`OrgKeyRepository` over the service-role Supabase control plane.

    The record's application role (`tortoise_record_app`, NOBYPASSRLS) has no
    grant on `org_encryption_keys`; the key table is service_role-only, so the
    app reads/writes DEK rows through the same PostgREST seam the rest of the
    control plane uses. Fail-closed: any control-plane error raises.
    """

    def __init__(self, cp: Any):
        self._cp = cp

    def load_active(self, org_id: str) -> OrgKeyRecord | None:
        rows = self._cp.query(
            "org_encryption_keys",
            select=_KEY_SELECT,
            filters=[("org_id", "eq", org_id), ("status", "eq", KEY_STATUS_ACTIVE)],
            limit=1,
        )
        return _record_from_row(rows[0]) if rows else None

    def load_key(self, org_id: str, key_version: int) -> OrgKeyRecord | None:
        rows = self._cp.query(
            "org_encryption_keys",
            select=_KEY_SELECT,
            filters=[("org_id", "eq", org_id), ("key_version", "eq", int(key_version))],
            limit=1,
        )
        return _record_from_row(rows[0]) if rows else None

    def create_active(
        self,
        org_id: str,
        *,
        wrapped_dek: bytes,
        kms_provider: str,
        kms_key_uri: str,
        dek_fingerprint: str,
    ) -> OrgKeyRecord:
        res = self._cp.rpc_value(
            "create_org_encryption_key",
            {
                "p_org_id": org_id,
                "p_wrapped_dek": bytes(wrapped_dek).hex(),
                "p_kms_provider": kms_provider,
                "p_kms_key_uri": kms_key_uri,
                "p_dek_fingerprint": dek_fingerprint,
            },
        )
        if isinstance(res, list) and res:
            res = res[0]
        return _record_from_row(res)

    def destroy_org(self, org_id: str) -> int:
        res = self._cp.rpc_value(
            "destroy_org_encryption_keys", {"p_org_id": org_id}
        )
        try:
            return int(res or 0)
        except (TypeError, ValueError):
            return 0


_DEFAULT_CIPHER_LOCK = threading.Lock()
_DEFAULT_CIPHER: OrgEnvelopeCipher | None = None
_DEFAULT_CIPHER_BUILT = False


def org_encryption_enabled(env: dict[str, str] | None = None) -> bool:
    import os as _os

    src = env if env is not None else _os.environ
    return str(src.get("TORTOISE_ORG_ENCRYPTION", "")).strip().lower() in {
        "1", "true", "yes", "on"
    }


def _provider_resolver(name: str, uri: str) -> Any:
    from tortoise import secret_store as _ss

    if name == "gcp_kms":
        return _ss.GcpKmsKeyWrappingProvider(uri)
    if name == "aws_kms":
        return _ss.AwsKmsKeyWrappingProvider(uri)
    if name == "env":
        return _ss.EnvKeyWrappingProvider()
    return None


def _build_default_cipher() -> OrgEnvelopeCipher:
    from tortoise import secret_store as _ss
    from tortoise.supabase_control import get_control_plane

    provider = _ss.open_key_wrapping_provider()
    try:
        cp = get_control_plane()
    except Exception as exc:
        raise EnvelopeError(
            "per-org encryption is enabled but the control plane is unavailable "
            f"({exc}) — refusing to fall back to plaintext or the legacy key"
        ) from exc
    return OrgEnvelopeCipher(
        repository=ControlPlaneOrgKeyRepository(cp),
        provider=provider,
        provider_resolver=_provider_resolver,
    )


def get_default_org_cipher() -> OrgEnvelopeCipher | None:
    """The process cipher when `TORTOISE_ORG_ENCRYPTION` is on, else None.

    Disabled (the default) returns None so every caller keeps writing plaintext /
    legacy Fernet. Enabled but misconfigured fails closed with `EnvelopeError`.
    """
    global _DEFAULT_CIPHER, _DEFAULT_CIPHER_BUILT
    with _DEFAULT_CIPHER_LOCK:
        if _DEFAULT_CIPHER_BUILT:
            return _DEFAULT_CIPHER
        if not org_encryption_enabled():
            return None
        _DEFAULT_CIPHER = _build_default_cipher()
        _DEFAULT_CIPHER_BUILT = True
        return _DEFAULT_CIPHER


def set_default_org_cipher(cipher: OrgEnvelopeCipher | None) -> None:
    """Inject/reset the process cipher (tests and embedded runtimes)."""
    global _DEFAULT_CIPHER, _DEFAULT_CIPHER_BUILT
    with _DEFAULT_CIPHER_LOCK:
        _DEFAULT_CIPHER = cipher
        _DEFAULT_CIPHER_BUILT = cipher is not None


def reset_default_org_cipher() -> None:
    set_default_org_cipher(None)


def evict_org_deks(org_id: str) -> int:
    """Evict any cached DEKs for `org_id` from the process cipher."""
    with _DEFAULT_CIPHER_LOCK:
        cipher = _DEFAULT_CIPHER
    if cipher is None:
        return 0
    return cipher.cache.evict_org(org_id)


@contextmanager
def use_org_cipher(cipher: OrgEnvelopeCipher | None):
    """Temporarily install `cipher` as the process cipher (tests / scoped run)."""
    global _DEFAULT_CIPHER, _DEFAULT_CIPHER_BUILT
    with _DEFAULT_CIPHER_LOCK:
        prev_cipher, prev_built = _DEFAULT_CIPHER, _DEFAULT_CIPHER_BUILT
    set_default_org_cipher(cipher)
    try:
        yield cipher
    finally:
        with _DEFAULT_CIPHER_LOCK:
            _DEFAULT_CIPHER = prev_cipher
            _DEFAULT_CIPHER_BUILT = prev_built
