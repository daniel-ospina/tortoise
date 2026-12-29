"""Hosted backup/restore pipeline (#305) — product-ization of the RDB-first restore (#171).

Why a logical dump, not an RDB file:
- Production is FalkorDB Cloud (managed). We cannot BGSAVE-and-copy the RDB over the
  wire (no shell on the server). A logical Cypher export (nodes + edges + props) captures
  the complete graph and restores through the same client API — works against FalkorDB
  Cloud, self-hosted Docker, and embedded FalkorDBLite alike.
- The self-hosted RDB path (BGSAVE file copy) remains `scripts/daily-backup.sh` +
  `tortoise/backup.py` (#101/#171). This module is the hosted/multi-tenant equivalent:
  AES-256-GCM encrypted archives in Cloudflare R2 (S3-compatible), registry metadata,
  verified restore into a temp graph followed by an atomic swap (delete live → copy temp).

Pipeline (per org graph):
  create_backup:  dump_graph → encrypt (AES-256-GCM) → upload dump.enc + manifest.json
                  → stamp Org.backup_latest_at in the registry graph.
  restore_backup: download → sha256 verify vs manifest → decrypt → load into temp
                  graph → verify node+edge counts against the AUTHENTICATED payload
                  → empty-backup-over-live guard → pre-restore safety copy of the
                  live graph → delete live → GRAPH.COPY temp → live → boolean-index
                  audit (#3154 — GRAPH.COPY can drop the `false` postings of a
                  copied boolean index)
                  → cleanup.
                  Both GRAPH.COPY copies run over the restore's OWN read bound
                  (#3813) — an ordinary request's socket_timeout forbids a copy
                  longer than 60s at any legal configuration.
                  Any verification failure leaves the live graph untouched; a swap
                  failure leaves the verified temp + pre-restore copies recoverable.
  prune_backups:  keep N daily + M weekly (newest-first).

Env (restore):
- TORTOISE_RESTORE_SWAP_TIMEOUT_S — explicit read bound (seconds) for the
  restore's GRAPH.COPY copies. Default 120, clamped to [60, 3600]. See
  _restore_swap_timeout_s.
- TORTOISE_RESTORE_SWAP_SETTLE_S — how long, after that read bound expires,
  the restore keeps polling the copy's DESTINATION for its outcome before
  reporting a timeout (#4233). Default: the read bound. See
  _restore_swap_settle_s.

Env:
- TORTOISE_BACKUP_KEY — base64 32-byte ACTIVE key for AES-256-GCM (encrypt
  + decrypt; required). Managed by the secret store (#2318): a RETAINED
  previous key (TORTOISE_BACKUP_KEY_PREVIOUS, or an older file-store version)
  is kept as a DECRYPT candidate during a rotation overlap window — see
  _decrypt_candidate_keys. Sweep archives additionally carry
  REGISTRY_STREAM_KEY(_PREVIOUS) (#661) — Fly-only, never in GitHub.
- R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET — R2 storage config.
  (R2Storage lazy-imports boto3 — install with `pip install "tortoise[backups]"`.)
"""
from __future__ import annotations

import base64
import contextlib
import errno
import gzip
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol  # noqa: UP035

from tortoise.backup_ledger import (
    BACKUP_OBJECT_SUFFIXES,
    LEDGER_SUFFIX,
    MANIFEST_SUFFIX,
    BackupVerificationError,
    LedgerObject,
    build_ledger,
    object_digest,
    serialize_ledger,
    verify_ledger,
)
from tortoise.fork_slot import (
    ForkSlotRecovery,
    ForkSlotWedgedError,
    fork_slot_is_wedged,
    is_fork_refusal,
    recover_fork_slot,
)
from tortoise.index_catalogue import (  # #3154/#3441: the ONE presence check
    index_catalogue_has_field,
)
from tortoise.vector_write import (  # #4520: the ONE clear-then-set vector seam
    EMBEDDING_PROPERTY,
    clear_then_set_prefix,
    require_served_store_labels,  # #11641: the ONE bound on WHERE a vector may be stored
    set_embedding_clause,
)

logger = logging.getLogger(__name__)

DUMP_FORMAT = "tortoise-logical-dump-v1"
# #3895: writer revision. Rev 1 = node list filtered, edge list NOT (an artifact
# whose edges may reference nodes it does not carry — the unrestorable shape).
# Rev 2 = both halves restricted to ONE node set: a rev-2 artifact cannot
# contain a dangling edge, so a reader that finds one has CORRUPTION.
_DUMP_REVISION = 2
_MAGIC = b"TB1"
_NONCE_LEN = 12
_AES_KEY_SIZE = 32  # AES-256
_LABEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DUMP_ID_PROP = "__dump_id"  # temp internal-id bridge during restore; removed after edges link
_EMBED_BATCH = 400  # rows per UNWIND vecf32 re-encode query (falkordb inlines params)

#: The labels a RESTORED vector may land on — and therefore the label set
#: `tortoise.embed_writer_register` declares for `restore_graph` (#11641).
#:
#: The dump carries its own labels (`CREATE (n:{safe_labels})`), so before `#11641` the restore's
#: stored label was "whatever the file says" and the register had to declare `LABELS_AT_RUNTIME`,
#: holding `#5090` DoD row 2 at PARTIAL. The label is now BOUNDED: a node carrying an ``embedding``
#: whose labels include none of these is refused in the pre-mutation validation pass, so the vector
#: restore can only ever run label-scoped against a label `run_vector_query` serves.
#:
#: ⛔ Refusing is the fail-closed direction, and it IS a new restriction — saying otherwise would
#: hide a DR-relevant behaviour change. An artifact written before D10 still holds
#: ``(:Document {id, …})`` with an ``embedding``, so a dump that restored before `#11641` is now
#: REFUSED unless the caller passes `allow_unserved_vectors=True` (the explicit, non-silent
#: repair-on-read path — it keeps the node, drops the vector and reports it, so
#: `migrate_kinds.relabel_legacy_documents(sdk)` can still run on the restored graph). The
#: restriction exists because a vector on a label no query path reaches is paid for and unreadable
#: (`#5090` row 2's whole subject), and restoring one silently preserves a defect that a backup is
#: the last chance to notice. The check runs in the SAME pre-mutation pass as `#3895`'s
#: dangling-edge validation, so a refusal leaves the target graph untouched and the import endpoint
#: maps it to a 422 + quarantine — never a partial restore.
#:
#: ⛔ This tuple is a MIRROR of the query path's vocabulary, and it is pinned as one in BOTH
#: directions (`tests/test_11641_runtime_vector_label.py`): a label added to
#: `tortoise.security.VALID_ENTITY_TYPES` reds here instead of silently widening what the restore
#: writes, and a label dropped from it reds instead of leaving a declaration over a dead label.

#: `(label, id-prop)` shaped so the register's constant pin can read it (the `LABEL_EVIDENCE`
#: pin, deleted with `tests/test_embed_writer_register.py` in `#14948` wave 2) —
#: ⚠️ only the LABEL element was re-derived there; the id-prop is the label's PRIMARY identity key
#: (`projection._CANONICAL_ENTITY_ID_PROPS`), carried so the shape is the register's, and it is NOT
#: what this restore matches on (the restore matches `__dump_id`, above).
_VECTOR_RESTORE_LABELS: tuple[tuple[str, str], ...] = (
    ("Point", "id"),
    ("Subject", "id"),
    ("Object", "id"),
    ("Source", "id"),
    ("Event", "eventId"),
)

#: The label set the vector restore is bound to, derived once from the declaration above.
_VECTOR_RESTORE_LABEL_SET = frozenset(label for label, _prop in _VECTOR_RESTORE_LABELS)

#: The report entry minted for a dump node whose `labels` bag is EMPTY — the second
#: shape `dropped_vector_labels` can carry besides a record label and `<relationship:TYPE>`.
#: ⛔ It is NOT a relabel-repairable target (`#12015` review round 4): a node with no label
#: cannot be matched by `relabel_legacy_documents()`, whose only route is `MATCH (n:Document)`,
#: so the operator warning must not promise a relabel for it — while the label ADD
#: (`SET n:Source`) does reach it, which is why the warning names that route as well
#: (`#12015` review round 7). Declared BELOW both constants above so it cannot inherit their
#: `#:` docstring (round 7 measured it inserted mid-chain, which silently made the
#: served-label bound the documentation of a `str`). The mint and the remedy clause read
#: THIS constant, so the two cannot drift apart.
_UNLABELLED_DUMP_ENTRY = "<unlabelled>"


class RestoreVerificationError(RuntimeError):
    """Restore was rejected by a verification guard (corrupt/forged/unsafe
    backup, or an empty backup over live data). Distinct from transient
    storage/DB failures so the API can map it to 4xx, not 503."""


class StorageUnavailable(RuntimeError):
    """A FOREIGN storage fault — a boto/S3/R2 transport failure.

    The message INTERPOLATES the caught exception and a storage identifier
    (object key, prefix, bucket), so it describes our storage layout and must
    never reach a tenant-facing body (#15356).

    ⛔ It is deliberately NOT used for the graph-copy/swap arms
    (`Restore swap failed … verified temp graph … intact`): those stay plain
    ``RuntimeError`` so the SAFETY statement they carry is relayed to the
    customer, with the foreign text removed from the message instead.

    This module raises two very different populations as ``RuntimeError``, and
    they need opposite treatment at an API boundary:

    * **this class** — a foreign fault, text is the leak: genericise the detail
      and keep the full text server-side under a quotable reference.
    * **a plain ``RuntimeError``** — CURATED by this layer (`TORTOISE_BACKUP_KEY`
      / `R2_*` / `TORTOISE_BACKUP_STORAGE` missing, the fork-wedged restore
      safety state). Those name no tenant data and are the operator's ONLY
      remedy, so a boundary must RELAY them.

    Uniformly genericising ``RuntimeError`` was the regression this subtype
    exists to prevent: a self-hoster with no `R2_*` set was told
    "Backup failed (err_…)" instead of which variables to set.
    Distinct-from-``RuntimeError`` is what makes the two separable at the seam;
    it is still a ``RuntimeError``, so every existing ``except RuntimeError``
    keeps catching it.
    """


# ── key + encryption (AES-256-GCM) ───────────────────────────────────────────


def _get_backup_key() -> bytes:
    """Return the ACTIVE 32-byte AES-256-GCM key from TORTOISE_BACKUP_KEY (base64).

    #2318: this is the ENCRYPT key (the rotation overlap window keeps a
    retained previous key only for DECRYPT — see ``_decrypt_candidate_keys``).

    Fail loudly — never encrypt with a default.
    """
    raw = os.environ.get("TORTOISE_BACKUP_KEY", "")
    if not raw:
        raise RuntimeError(
            "TORTOISE_BACKUP_KEY not set — required for hosted backups. Generate with: "
            "python -c \"import base64,secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())\""
        )
    try:
        key = base64.b64decode(raw.strip(), validate=True)  # tolerate trailing newline
    except Exception as e:
        # #2796 review (R2/R4, third site): never echo the raw value — a
        # malformed key is still secret material, and this message can reach
        # logs / /status.graph_failures. Fingerprint only (secret_store contract).
        got = hashlib.sha256(raw.strip().encode()).hexdigest()[:8]
        # #15356 round-3 P2: no `{e}`. This is a plain `RuntimeError`, and the
        # tenant-facing `backups_create` arm RELAYS that population (it is the
        # curated one there), so an interpolated binary-decode error would ride
        # into a response body — the one place the new invariant was not
        # literally true. The fingerprint already identifies the key, and the
        # cause travels via `from e` for the boundary's `exc_info=True` log.
        raise RuntimeError(
            f"TORTOISE_BACKUP_KEY must be base64-encoded (got <{got}>...)"
        ) from e
    if len(key) != _AES_KEY_SIZE:
        raise RuntimeError(
            f"TORTOISE_BACKUP_KEY must decode to {_AES_KEY_SIZE} bytes (got {len(key)})"
        )
    return key

def _decrypt_candidate_keys(explicit: bytes | None = None) -> tuple[bytes, ...]:
    """Active-first, fingerprint-deduped decrypt candidate chain (#2318).

    Rotation retention (#2318): during the overlap window a role holds TWO
    keys — the active (encrypt) key and the retained previous key (the
    ``*_PREVIOUS`` env var or an older file-store version). Decrypt must try
    both for BOTH roles: the #661 cross-role seam is preserved (a sweep
    archive restores through the user-backup path and vice versa) and an
    archive encrypted under a rotated-out key stays decryptable in-app for as
    long as the old key is retained.

    Order: the explicit key first (the caller's chosen role), then the config
    chains (backup role, then registry_stream role — when the sweep config is
    enabled). When NO explicit key is given (auto mode: the hosted
    user-facing restore endpoint passes key=None) and the config is disabled,
    the raw env-level chains apply (sweep-disabled / selfhost restores, so a
    manually-rotated TORTOISE_BACKUP_KEY + ``_PREVIOUS`` still decrypts). An
    explicit key stays authoritative when the config is disabled — pre-#2318
    semantics: decrypt fails if the supplied key is wrong (an env key never
    silently substitutes for an explicitly-chosen key). No key material is
    ever logged — candidates are identified by fingerprint only.
    """
    from . import secret_store as ss
    from .backup_config import load_config as _load_cfg

    out: list[bytes] = []
    seen: set[str] = set()

    def _add(key: bytes) -> None:
        fp = ss.key_fingerprint(key)
        if fp not in seen:
            seen.add(fp)
            out.append(key)

    if explicit is not None:
        _add(explicit)
    try:
        cfg = _load_cfg()
    except Exception:
        cfg = None
    if cfg is not None and cfg.enabled:
        for chain in (cfg.backup_key_chain, cfg.registry_stream_key_chain):
            for key in chain:
                _add(key)
    elif explicit is None:
        # Auto mode (no explicit key): env-level chains cover sweep-disabled /
        # selfhost restores — including a manually-rotated *_PREVIOUS key.
        env_store = ss.EnvKeyStore()
        for role_name in ss.ROLES:
            for key in env_store.candidates(role_name):
                _add(key)
    return tuple(out)


def _try_decrypt_with_chain(blob: bytes, keys: tuple[bytes, ...]) -> bytes:
    """Decrypt with the first candidate that authenticates. Raises ValueError
    (tamper/wrong key) when none match."""
    last: ValueError | None = None
    for candidate in keys:
        try:
            return decrypt_backup(blob, key=candidate)
        except ValueError as e:
            last = e
    if last is not None:
        raise last
    raise ValueError("Backup decryption failed — no decrypt key available")


def decrypt_backup_with_rotation(blob: bytes, key: bytes | None = None) -> bytes:
    """Decrypt with the active key, then the #2318 candidate chain.

    The ONE definition of "this artifact may be older than the current key" for
    the BACKUP artifact families — the graph archives (:func:`restore_backup`)
    and the record (:mod:`tortoise.record_backup`) BOTH call this, so a second
    family cannot quietly implement only the first half (#9601 review, P1; the
    graph path was migrated at review cycle 11, P3 — it had still been inlining
    its own copy, which made the "one definition" claim false for the
    load-bearing family). A bare :func:`decrypt_backup` resolves the ACTIVE key
    only, so after a ``TORTOISE_BACKUP_KEY`` rotation every retained artifact
    encrypted under the rotated-out key stops restoring — and, reported as
    tamper, at the exact moment the artifact is needed.

    ⚠️ NOT the whole tree: the export/import pair
    (:func:`tortoise.export.open_payload`,
    :mod:`tortoise.hosted_api`'s import verifier) keeps calling the bare
    primitive on purpose — its key is identified by a fingerprint carried IN the
    artifact header (an explicit key, not a rotating env key), so a candidate
    chain there would authenticate a different key than the artifact declares.

    Raises ``ValueError`` (the primitive's own class, so callers keep their
    wrong-key/tamper arm) when NO candidate authenticates.
    """
    candidates = _decrypt_candidate_keys(key)
    if not candidates:
        raise ValueError("Backup decryption failed — no decrypt key available")
    return _try_decrypt_with_chain(blob, candidates)


def encrypt_backup(data: bytes, key: bytes | None = None) -> bytes:
    """Encrypt backup payload. Returns magic || nonce(12) || ciphertext."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = key or _get_backup_key()
    nonce = os.urandom(_NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, data, None)
    return _MAGIC + nonce + ct


def decrypt_backup(blob: bytes, key: bytes | None = None) -> bytes:
    """Decrypt a backup blob. Raises ValueError on tamper / wrong key / bad magic.

    Reads BOTH the v1 single-buffer format (`TB1`) and the v2 chunked stream
    format (`TB2`) so artifacts written before #16225 keep restoring.
    """
    from io import BytesIO

    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if blob.startswith(_STREAM_MAGIC):
        out = BytesIO()
        decrypt_backup_stream(BytesIO(blob), out, key=key)
        data = out.getvalue()
        if data.startswith(_GRAPH_GZIP):
            return gzip.decompress(data[len(_GRAPH_GZIP) :])
        return data
    key = key or _get_backup_key()
    if not blob.startswith(_MAGIC) or len(blob) < len(_MAGIC) + _NONCE_LEN + 1:
        raise ValueError("Not a tortoise backup blob (bad magic or truncated payload)")
    nonce = blob[len(_MAGIC): len(_MAGIC) + _NONCE_LEN]
    ct = blob[len(_MAGIC) + _NONCE_LEN:]
    try:
        return AESGCM(key).decrypt(nonce, ct, None)
    except InvalidTag as e:
        raise ValueError(
            "Backup decryption failed — file tampered or wrong TORTOISE_BACKUP_KEY"
        ) from e


# ── v2 chunked backup stream (#16225) ────────────────────────────────────────
#
# #16225: AESGCM.encrypt takes the WHOLE plaintext in one call, and
# cryptography refuses an input over 2**31 - 1 bytes with OverflowError. A
# record dump can cross that bound, and reading/encrypting it as one buffer
# also breaks the <64 MiB RSS target. The v2 format is an independently
# authenticated chunk stream so encrypt and decrypt are bounded-RAM:
#
#   TB2 | chunk_size(u32 BE) | base_nonce(12)
#   chunk[0] chunk[1] …   (each AES-256-GCM ciphertext || tag(16))
#
# Every chunk derives its nonce by XOR-ing the chunk index into the last 8
# bytes of base_nonce, and binds its INDEX + FINAL FLAG in AAD. A truncated
# stream therefore fails the final chunk's AAD (or its tag) instead of
# restoring a partial dump. The chunk size is in the header so a reader never
# has to guess the writer's chunk boundaries.

# Authenticated inside TB2, so a reader never infers compression from a
# manifest field or a generic gzip signature (record dumps are binary).
_GRAPH_GZIP = b"tortoise-graph-gzip-v1\x00"
_STREAM_MAGIC = b"TB2"
_STREAM_AAD_PREFIX = b"tortoise-backup-stream-v1:"
_STREAM_HEADER = struct.Struct(">3sI12s")
_STREAM_HEADER_LEN = _STREAM_HEADER.size  # 19
_MAX_CHUNK_SIZE = 64 * 1024 * 1024
_BACKUP_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB
_MAX_CHUNK_INDEX = 0xFFFFFFFFFFFFFFFF


def _chunk_nonce(base_nonce: bytes, index: int) -> bytes:
    if index < 0 or index > _MAX_CHUNK_INDEX:
        raise ValueError("backup chunk index out of range")
    tail = (int.from_bytes(base_nonce[4:], "big") ^ index).to_bytes(8, "big")
    return base_nonce[:4] + tail


def _chunk_aad(index: int, final: bool) -> bytes:
    return _STREAM_AAD_PREFIX + index.to_bytes(8, "big") + (b"\x01" if final else b"\x00")


def _read_exact(reader, size: int, prefix: bytes = b"") -> bytes:
    """Read up to `size` bytes, tolerating short reads on pipes/sockets.

    Returns the bytes collected before EOF; `len(result) < size` means EOF.
    """
    out = bytearray(prefix)
    while len(out) < size:
        chunk = reader.read(size - len(out))
        if not chunk:
            break
        out.extend(chunk)
    return bytes(out)


def encrypt_backup_stream(reader, writer, *, key: bytes | None = None,
                          chunk_size: int = _BACKUP_CHUNK_SIZE) -> dict:
    """Encrypt a readable binary stream into the v2 chunked format.

    Peak plaintext memory is at most two `chunk_size` buffers (read-ahead so
    the final flag is known before sealing). Returns ciphertext sha256, byte
    count, and chunk count.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if chunk_size < 1 or chunk_size > _MAX_CHUNK_SIZE:
        raise ValueError(f"chunk_size must be in 1..{_MAX_CHUNK_SIZE}")
    key = key or _get_backup_key()
    aes = AESGCM(key)
    base_nonce = os.urandom(_NONCE_LEN)
    header = _STREAM_HEADER.pack(_STREAM_MAGIC, chunk_size, base_nonce)
    writer.write(header)
    digest = hashlib.sha256(header)
    total_bytes = len(header)

    index = 0
    current = _read_exact(reader, chunk_size)
    while True:
        following = _read_exact(reader, chunk_size)
        final = not following
        nonce = _chunk_nonce(base_nonce, index)
        ct = aes.encrypt(nonce, current, _chunk_aad(index, final))
        writer.write(ct)
        digest.update(ct)
        total_bytes += len(ct)
        if final:
            break
        current = following
        index += 1
        if index > _MAX_CHUNK_INDEX:
            raise ValueError("backup too large for the v2 chunk index")
    writer.flush()
    return {"sha256": digest.hexdigest(), "bytes": total_bytes, "chunks": index + 1}


def decrypt_backup_stream(reader, writer, *, key: bytes | None = None) -> None:
    """Decrypt a v2 chunked stream to `writer`; raises ValueError on tamper."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    header = _read_exact(reader, _STREAM_HEADER_LEN)
    if len(header) < _STREAM_HEADER_LEN:
        raise ValueError("Not a tortoise backup blob (bad magic or truncated payload)")
    magic, chunk_size, base_nonce = _STREAM_HEADER.unpack(header)
    if magic != _STREAM_MAGIC:
        raise ValueError("Not a tortoise backup stream (bad magic)")
    if chunk_size < 1 or chunk_size > _MAX_CHUNK_SIZE:
        raise ValueError(f"backup stream header carries an invalid chunk_size {chunk_size}")
    key = key or _get_backup_key()
    aes = AESGCM(key)

    index = 0
    carry = b""
    chunk_bytes = chunk_size + 16  # AES-GCM tag
    while True:
        body = _read_exact(reader, chunk_bytes, prefix=carry)
        carry = b""
        if len(body) < chunk_bytes:
            # EOF before a full chunk: this must be the FINAL chunk.
            try:
                plaintext = aes.decrypt(
                    _chunk_nonce(base_nonce, index),
                    body,
                    _chunk_aad(index, True),
                )
            except InvalidTag as e:
                raise ValueError(
                    "Backup decryption failed — file tampered or wrong TORTOISE_BACKUP_KEY"
                ) from e
            writer.write(plaintext)
            writer.flush()
            return
        peek = reader.read(1)
        final = not peek
        try:
            plaintext = aes.decrypt(
                _chunk_nonce(base_nonce, index),
                body,
                _chunk_aad(index, final),
            )
        except InvalidTag as e:
            raise ValueError(
                "Backup decryption failed — file tampered or wrong TORTOISE_BACKUP_KEY"
            ) from e
        writer.write(plaintext)
        if final:
            writer.flush()
            return
        carry = peek
        index += 1
        if index > _MAX_CHUNK_INDEX:
            raise ValueError("backup stream exceeds the v2 chunk index bound")


def encrypt_backup_file(src_path: str | os.PathLike[str],
                        dst_path: str | os.PathLike[str],
                        *, key: bytes | None = None,
                        chunk_size: int = _BACKUP_CHUNK_SIZE) -> dict:
    """Encrypt a file on disk into the v2 chunked format, bounded-RAM."""
    with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
        return encrypt_backup_stream(src, dst, key=key, chunk_size=chunk_size)


def _validate_stream_header(path: str | os.PathLike[str]) -> None:
    with open(path, "rb") as fh:
        header = _read_exact(fh, _STREAM_HEADER_LEN)
    if len(header) < _STREAM_HEADER_LEN:
        raise ValueError("Not a tortoise backup blob (bad magic or truncated payload)")
    magic, _chunk_size, _nonce = _STREAM_HEADER.unpack(header)
    if magic != _STREAM_MAGIC:
        raise ValueError("Not a tortoise backup stream (bad magic)")


def decrypt_backup_stream_with_rotation(
    src_path: str | os.PathLike[str],
    dst_path: str | os.PathLike[str],
    *,
    key: bytes | None = None,
) -> None:
    """Decrypt a v2 file with the candidate rotation chain, bounded-RAM.

    The rotation rule is the same one :func:`decrypt_backup_with_rotation`
    defines: the explicit key first, then the configured candidate chain. The
    plaintext lands at `dst_path` only after one candidate authenticated it —
    a failed candidate leaves no partial output behind.
    """
    import tempfile

    _validate_stream_header(src_path)
    candidates = _decrypt_candidate_keys(key)
    if not candidates:
        raise ValueError("Backup decryption failed — no decrypt key available")
    dst = os.fspath(dst_path)
    parent = os.path.dirname(dst) or "."
    os.makedirs(parent, exist_ok=True)
    last: ValueError | None = None
    for candidate in candidates:
        fd, tmp = tempfile.mkstemp(prefix=".backup-dec-", dir=parent)
        os.close(fd)
        try:
            with open(src_path, "rb") as src, open(tmp, "wb") as out:
                decrypt_backup_stream(src, out, key=candidate)
            os.chmod(tmp, 0o600)
            os.replace(tmp, dst)
            return
        except ValueError as e:
            last = e
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    raise last if last is not None else ValueError(
        "Backup decryption failed — no decrypt key available"
    )


def storage_upload_from_path(storage, key: str, path: str | os.PathLike[str],
                             content_type: str | None = None) -> None:
    """Upload a file, using the store's streaming uploader when it has one."""
    upload_file = getattr(storage, "upload_file", None)
    if callable(upload_file):
        upload_file(key, path, content_type)
        return
    with open(path, "rb") as fh:
        storage.upload(key, fh.read(), content_type)


def storage_download_to_path(storage, key: str,
                             path: str | os.PathLike[str]) -> None:
    """Download an object to a file, streaming when the store supports it."""
    download_file = getattr(storage, "download_to_file", None)
    if callable(download_file):
        download_file(key, path)
        return
    with open(path, "wb") as fh:
        fh.write(storage.download(key))


# ── logical graph dump / restore ─────────────────────────────────────────────


def _sanitize_label(lbl: str) -> str:
    """Allow only safe identifier labels/edge types (blocks Cypher injection)."""
    if not isinstance(lbl, str) or not _LABEL_RE.match(lbl):
        raise ValueError(f"Unsafe graph label/type: {lbl!r}")
    return lbl


def _coerce_dump_id(value, what: str) -> int:
    """Strict int coercion for a dump's ids (``dump_id`` / ``src`` / ``dst``).

    #3895 review P1: a non-integer id in a dump is CORRUPTION. The bare
    ``int()`` this replaces raised ``TypeError`` on a list/dict, which the
    import endpoint does not catch (it maps ``ValueError``/``KeyError`` to a
    422 + quarantine) — so a malformed artifact became a 500 with no
    quarantine record instead of a pre-restore rejection.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"Malformed dump {what}: {value!r} is not an integer id"
        )
    return value


def _dump_node(internal_id, labels, props) -> dict:
    """One export-shaped node row (``__dump_id`` bridge + JSON-safe props)."""
    return {
        "dump_id": int(internal_id),
        "labels": [str(l) for l in (labels or [])],  # noqa: E741
        "props": dict(props or {}),
    }


# ── #5062: dump reads are TOTAL OR FAIL ─────────────────────────────────────
# The node/edge reads used to be single unpaged queries, so a graph larger than
# FalkorDB's server-global RESULTSET_SIZE (default 10000) exported a silently
# truncated artifact whose node_count was the writer's own len(nodes) (#4515).
# They are now keyset-paged, and the paged read is cross-checked against the
# store's OWN aggregate count — a page boundary alone cannot prove totality when
# a server is tuned BELOW the page size.

#: Keyset page size. Must sit well UNDER RESULTSET_SIZE so a page is never
#: truncated; the independent aggregate count below is the load-bearing guard.
_DUMP_PAGE_SIZE = 1000

#: Keyset-paged reads, ordered on the internal `id()`. The comparison is
#: ``>=`` against a cursor the caller has ALREADY advanced past the last row it
#: saw — never ``>`` against a negative start (see ``_paged_rows``).
#:
#: ⛔ This was ``id(n) > $cursor`` with ``cursor = -1``, and that form is silently
#: WRONG for NODE ids on the v6 Rust core of FalkorDB as served by
#: ``falkordb/falkordb:latest`` (``MODULE LIST`` ``graph`` ver **60002**, measured
#: here; ``docs/evidence/7846-indexed-graph-restore/README.md`` maps **60001** to
#: ``falkordb/falkordb:6.0.1``, which this note does NOT claim to have probed).
#: Measured 2026-10-19 against live servers holding 3 nodes, the pinned v4 core
#: (``42006``) and one v6 server (``60002``):
#:
#:     nodes:                           v4 (42006)   v6 (60002)
#:     id(n) > -1    (the old form)        3 rows      0 rows   (!!)
#:     id(n) >= 0    (the shipped form)    3 rows      3 rows
#:     id(n) > 0                           2 rows      2 rows
#:     id(n) > -2                          0 rows      0 rows
#:     id(n) > -4294967296                 0 rows      0 rows
#:     id(n) > -9223372036854775808        0 rows      0 rows
#:     id(n) >= -1  (the tempting fix)     0 rows      0 rows
#:
#: The two cores disagree at exactly one point — ``> -1`` on a NODE id, the value
#: the old code sent — and that is the whole defect. Every operand below ``-1``
#: answers 0 rows on BOTH cores, and v4 does not answer monotonically (``> -1``
#: yields rows, ``> -2`` does not), so the mechanism is not established by these
#: measurements and is deliberately not guessed at here. Nor does it generalise
#: to relationship ids: on both cores ``id(r) > -1``, ``id(r) > -2`` and
#: ``id(r) >= -1`` all return every edge. ``>= -1`` is not a fix either — it
#: returns 0 node rows on v4 as well.
#:
#: Consequence of the old form was concrete: the FIRST node page was empty on the
#: v6 server measured, so any node that was not an edge endpoint disappeared from
#: the export and the fail-closed guard refused — **a graph holding an isolated
#: node could not be backed up on that engine**, with a message that blamed a
#: truncated read (#9226).
#:
#: ⛔ And the SHIPPED form needs a guard of its own on the same engine: for a
#: graph ABSENT from the registry, ``id(n) >= 0`` returns a phantom row
#: ``(0, [], {})`` while ``MATCH (n)`` returns nothing and the store's own counts
#: are 0 (an empty-but-PRESENT graph reads as 0 rows on both cores). ``dump_graph``
#: therefore skips the **node page** only when a `MATCH (n)` existence probe —
#: which cannot produce the phantom — finds no node at all; see
#: ``_graph_has_any_node``.
#:
#: The probe's OWN statement has its own measured row set (same v6 core, 60002;
#: absent graph vs empty-but-PRESENT graph):
#:
#:     statement                                          absent   present
#:     keyset page (id(n) >= 0 … RETURN id(n),…)          [[0,[],{}]]  []
#:     MATCH (n) RETURN id(n) LIMIT 1  (shipped probe)     []       []
#:     MATCH (n) RETURN count(n)                          [[0]]    [[0]]
#:
#: Two consequences, and both are why the probe has this exact shape. The
#: phantom belongs to the keyset PROJECTION, not to `MATCH (n)` as a clause —
#: the probe projects `id(n)` too and still answers 0 rows on the absent graph,
#: so it is measured, not assumed, that a `MATCH (n)` that never pages cannot
#: fabricate the phantom. And the aggregate CANNOT serve as the probe: `count(n)`
#: answers one `0` row in BOTH cases, so it cannot tell an absent graph from an
#: empty-present one — existence here must be judged by ROWS RETURNED, not by a
#: count. Do not "simplify" the probe to `count(n)` without re-measuring this.
#:
#: ⚠️ The phantom is MEASURED on the NODE read ONLY, so the guard is deliberately
#: scoped to it. On the same absent graph, 60002 answers the EDGE page
#: (``_DUMP_EDGE_PAGE_QUERY``) and the reconcile ``id(n) IN $ids`` read with 0
#: rows — no phantom — so guarding the edge read would change nothing on the
#: engine as measured and would cost a real recovery: when the probe sees an
#: empty graph and a writer creates the first nodes AND their edge inside the
#: read window, the unconditional edge page is what pulls those endpoints back
#: (#9226 review). Do not "tidy" the edge read behind the probe without
#: re-measuring the engine first.
#:
#: The blast radius of the old form is NOT "no backup on v6": ``dump_graph``
#: reconciles edge endpoints by id (#3895), so a graph whose nodes are all edge
#: endpoints dumped COMPLETE even pre-fix (measured on 60002: 3 nodes / 2 edges).
#: It is a graph containing an ISOLATED node that could not be dumped — the node
#: is absent from the (empty) first page and no edge pulls it back, so the totality
#: guard refuses, and the message blamed a truncated read.
#: Offsetting the cursor instead of negating it is engine-independent: an
#: integer `id` is non-negative, so ``id >= 0`` is the true first page on both
#: cores and ``id >= last + 1`` is exactly the old ``id > last``.
_DUMP_NODE_PAGE_QUERY = (
    "MATCH (n) WHERE id(n) >= $cursor "
    "RETURN id(n), labels(n), properties(n) ORDER BY id(n) LIMIT $batch"
)
_DUMP_EDGE_PAGE_QUERY = (
    "MATCH (a)-[r]->(b) WHERE id(r) >= $cursor "
    "RETURN id(a), id(b), type(r), properties(r), id(r) "
    "ORDER BY id(r) LIMIT $batch"
)
#: One row (an aggregate) — RESULTSET_SIZE cannot truncate it (#4233).
_COUNT_ALL_EDGES_QUERY = "MATCH ()-[r]->() RETURN count(r)"


def _paged_rows(g, query: str, key_index: int, *, batch: int | None = None):
    """Yield every row of ``query``, keyset-paged on the ``id()`` ordering key.

    ``query`` must select that key as column ``key_index`` and take ``$cursor`` /
    ``$batch``. An increasing-id cursor is stable against concurrent inserts and
    deletes — unlike SKIP, which re-counts a moving set.

    The page predicate is ``id(...) >= $cursor`` and the cursor is advanced to
    ``last + 1`` — so the first call sends ``0``, the inclusive lower bound of the
    id space, and never a negative value. That is not cosmetic: a NEGATIVE
    comparison against a NODE ``id()`` answers 0 rows on the v6 Rust core (it does
    not for relationship ids — measured), so every node that was not an edge
    endpoint vanished from the first page and a graph holding one could not be
    dumped at all (#9226 — see ``_DUMP_NODE_PAGE_QUERY``). Advancing past the last
    row keeps the paging identical on both cores because ids are non-negative
    integers, so ``>= last + 1`` is exactly the old ``> last``.

    ``batch`` defaults to the CURRENT ``_DUMP_PAGE_SIZE``, read here rather than
    in the signature. A def-time default would bind at import, so a runtime
    retune of the module constant — which is exactly how
    ``tests/test_9226_dump_paging_v6.py`` pins a small page size to make the live
    dump take MORE THAN ONE page — would be silently ignored: the dump would
    page at 1000, finish on the ``len(rows) < batch`` branch, and never exercise
    the ``last + 1`` advance at all.
    """
    if batch is None:
        batch = _DUMP_PAGE_SIZE
    cursor = 0
    while True:
        rows = g.query(
            query, params={"cursor": cursor, "batch": batch}
        ).result_set
        if not rows:
            return
        for row in rows:
            current = int(row[key_index])
            if current < cursor:
                raise ValueError("Graph backup page did not advance in ID order")
            cursor = current + 1
            yield row
        if len(rows) < batch:
            return


def _independent_counts(g) -> tuple[int, int]:
    """The STORE's own data-node and edge counts — server-side aggregates (one
    row each), so they are immune to RESULTSET_SIZE. This is the reference a dump
    must not fall short of; the dump's own ``len(nodes)`` never is (#4515)."""
    nodes = _data_node_count(g)
    edges = int(g.query(_COUNT_ALL_EDGES_QUERY).result_set[0][0])
    return nodes, edges


_NODE_EXISTS_QUERY = "MATCH (n) RETURN id(n) LIMIT 1"


def _graph_has_any_node(g) -> bool:
    """True when the graph holds at least one node — one row, never a phantom.

    The probe is deliberately ``MATCH (n)`` and NOT the keyset predicate: on v6
    (``60002``, MEASURED — see the matrix in ``_DUMP_NODE_PAGE_QUERY``'s notes)
    ``id(n) >= 0`` fabricates a ``(0, [], {})`` row for a graph ABSENT from the
    engine registry, while THIS statement — measured verbatim, not assumed from
    the clause's shape — answers 0 rows for BOTH the absent graph and the
    empty-but-present one. ``dump_graph`` skips the node page only on that 0-row
    answer, so the skip cannot hide real nodes — including the bookkeeping nodes
    an exclusion count would otherwise report as 0. A node created after this
    probe is caught by the post-read check below.

    The verdict is the RESULT SET's emptiness (``bool``), never an aggregate:
    ``MATCH (n) RETURN count(n)`` is measured to answer one ``0`` row in BOTH
    cases, so it would answer True for an empty graph and never skip anything.
    """
    return bool(g.query(_NODE_EXISTS_QUERY).result_set)


def dump_graph(g, graph_name: str | None = None) -> dict:
    """Export the complete graph (nodes + edges + props) as a JSON-safe dict.

    Uses internal ids only as a temporary bridge (``__dump_id``) — restore rewires
    edges before removing the bridge, so the export is fully portable.

    #1625: internal bookkeeping (EpMeta/GraphEventMeta/TeamMeta label-wide,
    # plus Meta nodes whose `key` is one of the projection's RUNTIME WATERMARKS
    # — `hosted_api._EXPORT_SKIP_META_KEYS`: the R2/R3 FTS-migration markers and
    # the #15734 `:Event` identity heal) is EXCLUDED — runtime markers, not
    # content; exporting them inflates node_count and restore recreates them
    # spuriously. Meta {key:'calibration_milestone'} is DATA (Gate B state)
    # and is NOT excluded (key-scoped).

    #3895 — BOTH halves are exported over the SAME node set. The node list is
    filtered by ``_is_export_skip_node``, so the edge list must be restricted
    to it as well: an edge whose endpoint is not in the exported node set can
    never be re-linked on restore (``restore_graph``'s
    ``MATCH (a {__dump_id:$s}), (b {__dump_id:$d})`` binds nothing, the edge is
    silently lost, and the integrity gate refuses the whole artifact). Before
    this fix the node loop filtered and the edge loop did not — a
    9997-node / 10000-edge production artifact exported 313 edges that
    referenced omitted nodes and was unrestorable *by construction*:

    ``Edge restore incomplete: 9687/10000 linked — dump references missing
    nodes``.

    Two distinct ways an endpoint can be absent from the node list:

    1. **Export-skipped bookkeeping.** The endpoint is one of the singleton
       runtime markers #1625 excludes (``GraphEventMeta`` / ``TeamMeta`` /
       ``EpMeta`` / ``Meta{point_fts_v2|event_fts_v2}``). The edge is dropped
       and COUNTED (``skipped_edge_count``) — never silently. These markers
       are not addressable by any edge-creating API (they carry no ``id`` /
       ``eventId`` / ``url``, the keys ``create_edge``/``create_operator``
       resolve endpoints by), so no *user* edge can have a marker endpoint.
       This is the documented zero-relationship guard (``GraphEventMeta``
       and ``GraphEvent`` nodes carry no edges; plan 2026-08-08-432).

    2. **Read-window race.** The endpoint is real content CREATED between
       the node read and the edge read (two separate queries — each is its
       own transaction). Dropping it would be user-data loss, so such
       endpoints are RECONCILED: re-read by ``id()`` and appended to the
       node list before edges are filtered. This also makes the export
       robust to a truncated node result-set (an endpoint absent from the
       node snapshot is recovered rather than lost).

    ``node_count`` and ``edge_count`` therefore describe the SAME node set
    — every exported edge has BOTH endpoints in ``nodes``, so a fresh dump
    always links ``len(edges)/len(edges)``.

    #3902: the ``:GraphEventMeta`` label stays excluded from ``nodes``
    (#1625), but its counter is carried as the top-level ``event_meta`` key
    (``{last_seq, first_seq}``) — it is the event log's ordering watermark,
    not a runtime marker, and a restore that loses it re-issues a colliding
    ``seq``. Absent when the graph has no counter node yet.
    """
    nodes, edges = [], []
    with contextlib.closing(sqlite3.connect("")) as index:
        meta = _read_graph(g, graph_name, index, nodes.append, edges.append)
    return {**meta, "nodes": nodes, "edges": edges}


class BackupIncompleteError(ValueError):
    """A graph read cannot safely be published."""


class BackupSizeExceeded(RuntimeError):
    """Local staging space or the operator's byte budget was exhausted."""


def _check_space(directory: Path, required: int = 0) -> None:
    # Leave headroom for other users of the temporary filesystem.
    if shutil.disk_usage(directory).free < required + (64 << 20):
        raise BackupSizeExceeded("insufficient temporary disk space for graph backup")


_ENDPOINT_QUERY = "MATCH (n) WHERE id(n) IN $ids RETURN id(n), labels(n), properties(n)"
_VOLATILE_NODE_PROPS = {
    "embedding",
    "updatedAt",
    "updated_at",
    "lastSeen",
    "lastDreamedAt",
    "last_used_at",
    "accessCount",
    "lastAccessedAt",
    "retrievalCount",
    "lastRetrievedAt",
}


def _node_fingerprint(node: dict) -> str:
    props = node["props"]
    identity = {k: props[k] for k in ("id", "eventId", "url") if props.get(k)}
    if not identity:
        identity = {k: v for k, v in props.items() if k not in _VOLATILE_NODE_PROPS}
    payload = json.dumps([sorted(node["labels"]), identity], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _verify_endpoints(g, index) -> None:
    # FalkorDB can reuse a deleted node's internal ID without changing counts.
    refs = index.execute("SELECT id, fp FROM ids WHERE included = 1 AND referenced = 1 ORDER BY id")
    while batch := refs.fetchmany(_EMBED_BATCH):
        expected = dict(batch)
        for row in g.query(_ENDPOINT_QUERY, params={"ids": list(expected)}).result_set:
            node = _dump_node(*row)
            if _node_fingerprint(node) != expected.pop(node["dump_id"], None):
                raise BackupIncompleteError("concurrent node ID reuse detected during graph dump")
        if _first_live_node_id(g, set(expected)) is not None:
            raise BackupIncompleteError("incomplete endpoint identity read during graph dump")


def _read_graph(g, graph_name, index, emit_node, emit_edge, *, directory=None) -> dict:
    """Share reconciliation and completeness checks across both dump sinks."""
    from tortoise.hosted_api import _is_export_skip_node

    # Only the current query page lives in Python. NULL denotes an endpoint
    # awaiting reconciliation, 0 a skipped marker, and 1 an exported node.
    index.execute(
        "CREATE TABLE ids (id INTEGER PRIMARY KEY, included INTEGER, "
        "referenced INTEGER DEFAULT 0, fp TEXT)"
    )
    index.execute("CREATE TABLE edges (src INTEGER, dst INTEGER, body TEXT)")
    node_count = excluded = read_edges = edge_count = 0

    def _collect(internal_id, labels, props) -> None:
        nonlocal node_count, excluded
        node = _dump_node(internal_id, labels, props)
        include = not _is_export_skip_node(node["labels"], node["props"])
        index.execute(
            "INSERT INTO ids(id, included, fp) VALUES (?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET included = excluded.included, fp = excluded.fp",
            (node["dump_id"], include, _node_fingerprint(node) if include else None),
        )
        if include:
            emit_node(node)
            node_count += 1
        else:
            excluded += 1
        if directory and (node_count + excluded) % _DUMP_PAGE_SIZE == 0:
            _check_space(directory)

    # #5062: the store's independent counts, read BEFORE the content pages —
    # the floor this read must meet. Re-read after, and use the looser bound so
    # concurrent deletes do not turn a faithful dump into a false failure.
    source_count_start = _independent_counts(g)

    # ⛔ An existence probe decides whether there is anything to page. On v6
    # (60002) a NODE read of a graph that is ABSENT from the engine registry
    # fabricates one row — `id(n) >= 0` returns the phantom `(0, [], {})` while
    # `MATCH (n)` returns nothing and the aggregate counts 0 nodes. Paging such a
    # graph would export that phantom as a node (`node_count: 1`, then
    # `restore_graph` materialises it), and `len(nodes) < source_node_count` is
    # one-sided so the guard would not catch it. The probe is the `MATCH (n)`
    # statement itself (measured 0 rows on 60002, absent AND empty-present — the
    # matrix is in `_DUMP_NODE_PAGE_QUERY`'s notes); it also keeps a
    # bookkeeping-only graph on the normal path, so `excluded_node_count` still
    # reports its exclusions.
    #
    # The probe gates the NODE page alone, and that is measured rather than
    # assumed: on the same absent graph the EDGE page and the reconcile read both
    # answer 0 rows on 60002, so there is no phantom to keep out of `raw_edges`.
    # Leaving the edge read unconditional also preserves the mid-read recovery
    # below — a graph whose first nodes (and their edge) are created after this
    # probe still exports COMPLETE instead of being refused.
    nodes_skipped_as_empty = False
    if _graph_has_any_node(g):
        node_rows = _paged_rows(g, _DUMP_NODE_PAGE_QUERY, 0)
    else:
        node_rows = ()
        nodes_skipped_as_empty = True
    for internal_id, labels, props in node_rows:
        _collect(internal_id, labels, props)

    for src, dst, rtype, props, _rid in _paged_rows(g, _DUMP_EDGE_PAGE_QUERY, 4):
        s, d = int(src), int(dst)
        index.executemany(
            "INSERT INTO ids(id, referenced) VALUES (?, 1) ON CONFLICT(id) DO UPDATE SET referenced = 1",
            [(s,), (d,)],
        )
        index.execute(
            "INSERT INTO edges VALUES (?, ?, ?)",
            (s, d, json.dumps([str(rtype), dict(props or {})])),
        )
        read_edges += 1
        if directory and read_edges % _DUMP_PAGE_SIZE == 0:
            _check_space(directory)

    # Finish the edge read before reconciling, including endpoints created
    # during later pages. Never build a graph-sized set of missing IDs.
    cursor = 0
    while chunk := [
        row[0]
        for row in index.execute(
            "SELECT id FROM ids WHERE id >= ? AND included IS NULL ORDER BY id LIMIT ?",
            (cursor, _EMBED_BATCH),
        )
    ]:
        cursor = chunk[-1] + 1
        unresolved = set(chunk)
        for internal_id, labels, props in g.query(
            _ENDPOINT_QUERY,
            params={"ids": chunk},
        ).result_set:
            if int(internal_id) in unresolved:
                _collect(internal_id, labels, props)
                unresolved.remove(int(internal_id))

        # Still unresolved AFTER a reconcile that asked for them by id. Two
        # readings, and they must not be conflated:
        #   * the node is LIVE but the read did not return it (a truncated
        #     node result-set, or a failed/truncated reconcile) — the export
        #     is TORN and dropping the edge would silently lose real data
        #     in an artifact that then restores "green";
        #   * the node is GONE (deleted between the two reads) — its edge is
        #     stale, so dropping it is faithful to the live graph.
        # Probe for existence to tell them apart. A probe is ONE row, so it
        # cannot itself be truncated; a probe error propagates: never classify
        # an edge on a read we could not complete.
        live = _first_live_node_id(g, unresolved)
        if live is not None:
            raise ValueError(
                f"dump_graph({graph_name}): node id {live} is LIVE but was not "
                "returned by the node/reconcile read — refusing to write a "
                "dump that silently drops the edge(s) incident to it. Re-run "
                "the backup (a torn read must never look green)."
            )

    _verify_endpoints(g, index)
    dropped_skipped = dropped_stale = 0
    for s, d, body, src_ok, dst_ok in index.execute(
        "SELECT e.src, e.dst, e.body, a.included, b.included FROM edges e "
        "JOIN ids a ON a.id = e.src JOIN ids b ON b.id = e.dst ORDER BY e.rowid"
    ):
        if src_ok and dst_ok:
            rtype, props = json.loads(body)
            emit_edge({"src": s, "dst": d, "type": rtype, "props": props})
            edge_count += 1
            if directory and edge_count % _DUMP_PAGE_SIZE == 0:
                _check_space(directory)
        elif src_ok == 0 or dst_ok == 0:
            dropped_skipped += 1
        else:
            dropped_stale += 1
    if edge_count + dropped_skipped + dropped_stale != read_edges:
        raise ValueError("Incomplete graph backup edge index")
    if dropped_skipped or dropped_stale:
        # Non-silent: the drop is logged AND persisted in the dump/manifest
        # (the manifest is plaintext, the dump is encrypted — an operator
        # must be able to audit this without the backup key).
        logger.warning(
            "dump_graph(%s): dropped %d edge(s) incident to export-skipped "
            "bookkeeping nodes and %d stale edge(s) whose endpoint was "
            "confirmed absent (deleted mid-read) — dump stays internally "
            "consistent (node_count=%d, edge_count=%d)",
            graph_name,
            dropped_skipped,
            dropped_stale,
            node_count,
            edge_count,
        )
    # ── #5062 totality: the read is complete or it FAILS. Comparing the paged
    # read against the store's own aggregate count is what makes an unpaged
    # read's silent truncation impossible rather than merely fixed at one call
    # site — a short page below the server's cap is indistinguishable from the
    # end of the data, and only an independent count can tell.
    source_count_end = _independent_counts(g)
    source_node_count = min(source_count_start[0], source_count_end[0])
    source_edge_count = min(source_count_start[1], source_count_end[1])
    if nodes_skipped_as_empty and node_count < source_count_end[0]:
        # The probe found no node, and the dump collected FEWER data nodes than
        # the store NOW holds: a writer created the graph's first node(s) inside
        # the read window and they were not all captured. `min(start, end)` below
        # resolves to 0 for this branch (the start count was 0), so every
        # totality guard would pass a PARTIAL artifact and record it
        # `source_node_count: 0` — refused explicitly instead.
        #
        # Why not ``not nodes`` (the obvious reading of "refuse the empty dump"):
        # the edge page is unconditional and its endpoints are reconciled, so a
        # node-page-skipped read CAN be complete (probe empty; a writer then
        # creates A, B and A→B; the reconcile returns both — that dump must be
        # written, #9226 review P3). But the SAME recovery is partial when an
        # ISOLATED node appears beside the edge's endpoints: A and B come back
        # through the reconcile and C does not, so `not nodes` would emit a
        # 2-node dump for a 3-node graph, silently. Comparing against the END
        # count closes the CREATE-ONLY race: complete → no refusal, empty or
        # partial → refuse.
        #
        # Two limits are deliberate. (1) This compares CARDINALITY, not
        # membership, so an interleaving that deletes as well as creates can still
        # slip through (recover A+B, the writer deletes B and adds isolated C, end
        # count 2 == node_count 2). Closing that needs an id-SET comparison — a
        # second full node read — and it is the same accepted limitation as the
        # ``min(start, end)`` bound on the guard below, so it is named rather than
        # paid for. (2) It compares against the END count with no ``min(start,
        # end)``, so a node created after the reconcile still refuses a dump the
        # ordinary path would accept: stricter than the guard below, chosen
        # because in THIS branch every node is a creation and the two cannot be
        # told apart. ``nodes`` and ``source_count_end[0]`` are the same
        # population (both apply the export-skip predicate), and a node captured
        # then deleted mid-read only makes ``node_count`` larger, which cannot
        # trip this.
        raise ValueError(
            f"dump_graph({graph_name}): the graph held no nodes when the read "
            f"began but holds {source_count_end[0]} now, and this dump captured "
            f"{node_count} of them — refusing to write a partial dump for a "
            "graph that gained content mid-read (a torn read must never look "
            "green)."
        )
    if node_count < source_node_count:
        raise ValueError(
            f"dump_graph({graph_name}): exported {node_count} data nodes but the "
            f"graph holds {source_node_count} — the read was TRUNCATED "
            "(RESULTSET_SIZE) or torn. Refusing to write a silently partial dump."
        )
    if read_edges < source_edge_count:
        raise ValueError(
            f"dump_graph({graph_name}): exported {read_edges} edges but the "
            f"graph holds {source_edge_count} — the read was TRUNCATED or torn. "
            "Refusing to write a silently partial dump."
        )

    # #3902: read the counter LAST, after the content snapshot — a concurrent
    # append after the event read bumps last_seq ahead of the dumped events
    # (a gap, never a collision); reading it first could carry a counter
    # BELOW an event that the dump captured.
    event_meta = _read_event_meta(g)
    return {
        "format": DUMP_FORMAT,
        # #3895: the writer revision. Rev 2 = node and edge sets restricted to
        # ONE node set (edges are a subset of nodes by endpoint), so a rev-2
        # artifact CANNOT contain a dangling edge — a reader seeing one has
        # CORRUPTION, not a legacy artifact, and must not salvage it.
        "dump_revision": _DUMP_REVISION,
        "dumped_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
        "graph_name": graph_name,
        # node_count/edge_count are counted over the SAME node set — every
        # edge has both endpoints in ``nodes`` (#3895).
        "node_count": node_count,
        "edge_count": edge_count,
        # #5062: the STORE's own counts for the same read, so the ledger can
        # prove the artifact is not short of the source. The dump's own counts
        # above are never the reference for whether the dump is complete.
        "source_node_count": source_node_count,
        "source_edge_count": source_edge_count,
        # The RAW edge rows read (before the #3895 export-skip filter). The
        # manifest's edge_count is the RESTORABLE edge count, legitimately
        # below this when skip-node-incident edges are dropped and counted.
        "read_edge_count": read_edges,
        # Audit trail for the exclusions (never silent).
        "excluded_node_count": excluded,
        "skipped_edge_count": dropped_skipped,
        "unresolved_edge_count": dropped_stale,
        # #3902: the event-log counter, read OUTSIDE the node set above.
        **event_meta,
    }


def _read_event_meta(g) -> dict:
    """The per-graph event-log counter as the #3902 ``event_meta`` block.

    ``:GraphEventMeta`` is excluded from the dump's node set by #1625
    (runtime bookkeeping must not inflate ``node_count``), but ``last_seq``
    is NOT runtime-only: it is the per-graph monotonic ``seq`` handed to
    ``event_store.next_seq``, and ``first_seq`` is the purge cursor floor.
    A restore that drops it rebuilds the ``:GraphEvent`` log and leaves
    ``next_seq`` to MERGE a fresh counter at 1 — colliding with the restored
    ``seq`` 1 and under-counting every later event (``poll_events`` cursors
    and subscribers depend on the ordering key).

    Returns ``{}`` for a graph with no counter node (never emitted an event),
    so the dump shape is unchanged for those graphs.
    """
    rows = g.query(
        "MATCH (m:GraphEventMeta) RETURN max(m.last_seq), max(m.first_seq)"
    ).result_set
    if not rows or rows[0][0] is None:
        return {}
    last_seq, first_seq = rows[0]
    last_seq = int(last_seq)
    return {
        "event_meta": {
            "last_seq": last_seq,
            # A counter node always carries both (next_seq sets them
            # together); the fallback keeps the _refresh_first_seq contract
            # (first_seq = last_seq + 1 when the log is empty) for a
            # hand-written/legacy node missing it.
            "first_seq": int(first_seq) if first_seq is not None else last_seq + 1,
        },
    }


def _restore_event_meta(g, event_meta) -> None:
    """#3902: re-establish the per-graph event-log counter after a restore.

    ``:GraphEventMeta`` is excluded from the dump's node set (#1625), so the
    counter must be carried EXPLICITLY (``dump["event_meta"]``) and written
    back here — otherwise ``next_seq`` MERGEs a fresh counter at 1 and
    collides with the restored ``seq`` 1, after which every event is
    under-counted by the restored event count (``poll_events`` cursor
    ordering, subscription delivery and the ``first_seq`` purge watermark all
    assume ``seq`` is per-graph monotonic and unique).

    New dumps carry ``{last_seq, first_seq}`` and are written back exactly.
    OLD dumps — every backup written before this fix — carry nothing, so the
    counter is re-derived from the restored ``:GraphEvent`` log:
    ``last_seq = max(restored seq)``, ``first_seq = min(restored seq)``. The
    next ``next_seq`` then returns ``max(restored seq) + 1`` instead of a
    colliding 1.

    An empty log with no carried counter leaves the ``:GraphEventMeta`` node
    absent, exactly like a graph that never emitted an event: ``next_seq``
    creates it at 1 and ``_refresh_first_seq``'s empty-log contract
    (``first_seq = last_seq + 1``) still holds. An empty log WITH a carried
    counter (everything purged) restores the exact watermark — e.g.
    ``last_seq=3, first_seq=4``, so ``next_seq`` continues at 4.

    Runs in the temp graph, so the later ``GRAPH.COPY`` temp→live carries the
    watermark (it is written before ``restore_graph`` returns, i.e. before
    the caller's count verification and swap).
    """
    rows = g.query(
        "MATCH (e:GraphEvent) RETURN max(e.seq), min(e.seq)"
    ).result_set
    max_seq, min_seq = (rows[0] if rows else (None, None))
    max_seq = int(max_seq) if max_seq is not None else None
    min_seq = int(min_seq) if min_seq is not None else None

    last_seq: int | None = None
    first_seq: int | None = None
    if isinstance(event_meta, dict) and event_meta.get("last_seq") is not None:
        last_seq = int(event_meta["last_seq"])
        carried_first = event_meta.get("first_seq")
        first_seq = int(carried_first) if carried_first is not None else last_seq + 1
    elif max_seq is not None:  # old dump — re-derive from the restored log
        last_seq = max_seq
        first_seq = min_seq

    if last_seq is None:
        return  # old dump, no events, no counter — nothing to seed
    if max_seq is not None:
        # Monotonicity guard: whatever the dump claims, the ordering key must
        # never sit below the restored log's top seq — that IS the collision
        # this fix exists to prevent.
        last_seq = max(last_seq, max_seq)
    g.query(
        "MERGE (m:GraphEventMeta) SET m.last_seq = $last, m.first_seq = $first",
        params={"last": last_seq, "first": first_seq},
    )


def _first_live_node_id(g, ids: set[int]) -> int | None:
    """First id in ``ids`` that EXISTS in ``g`` right now, else None.

    Used only to tell a TORN read (node live, not returned) from a STALE edge
    (node deleted between the two reads) — #3895. One id per query, each
    returning a single ``count()`` row: a one-row result cannot be truncated,
    so this cannot itself miss a live node the way a chunked ``IN $ids`` could.
    A query error propagates — the caller must never classify an edge on a read
    it could not complete.
    """
    for node_id in sorted(ids):
        n = g.query(
            "MATCH (n) WHERE id(n) = $id RETURN count(n)", params={"id": node_id}
        ).result_set[0][0]
        if int(n) > 0:
            return node_id
    return None


def _require_served_restore_labels(
    node_rows, edge_rows=(), *, allow_unserved_vectors: bool = False,
) -> tuple[set[int], frozenset[int]]:
    """``#11641`` — a restored vector may only land on a label the read path serves.

    Runs in `restore_graph`'s PRE-MUTATION validation pass, beside ``#3895``'s dangling-edge check
    and for the same reason: a dump is caller-supplied, so a defect in it must be a ``ValueError``
    before the target graph is touched (the import endpoint maps that to a 422 + quarantine), never
    a partial restore.

    A node carrying an ``embedding`` whose labels include NONE of :data:`_VECTOR_RESTORE_LABELS`
    would be written somewhere ``run_vector_query`` cannot reach — a vector paid for and unreadable,
    which is exactly what ``#5090`` DoD row 2 is scored on. Restoring it silently would preserve
    that defect through the one operation that could notice it.

    A node with SEVERAL labels is fine as long as one of them is served: Cypher's ``MATCH (n:Point)``
    matches a node that also carries ``:Foo``, so such a vector *is* reachable, and the restore binds
    the write to the served label (see the vector pass below).

    ⛔ ``allow_unserved_vectors`` is a REPAIR-ON-READ path, not a convenience, and it exists for the
    same reason ``allow_dangling_edges`` does: an artifact ALREADY WRITTEN by a pre-fix writer must
    stay recoverable, and a refusal that cannot be lifted turns a recovery into an outage at DR time.
    The population is real and documented, not hypothetical — every graph written before D10 still
    holds ``(:Document {id, …})`` (`tests/test_5140_d10_relabel_migration.py`), ``:Document`` was a
    vector store before ``#4524``, and the repair is ``migrate_kinds.relabel_legacy_documents(sdk)``
    run ON THE RESTORED GRAPH. Refusing the whole dump makes that repair unreachable, so this flag
    DROPS the unserved vector, KEEPS the node (so the relabel can still run) and REPORTS every label
    it dropped — never silently, and never as the default.

    ⛔ AND A RELATIONSHIP IS THE SAME DEFECT WITH NO LABEL AT ALL (review round 7). The dump's edge
    rows carry a property bag too — ``CREATE (a)-[r:{type}]->(b) SET r = $p`` writes it verbatim —
    so an edge whose props hold an ``embedding`` lands a vector on a RELATIONSHIP: no label, nothing
    ``run_vector_query`` can reach, and it arrived through the DEFAULT path while every node-level
    claim above read true. The artifact is not exotic: the bag is caller-supplied exactly as the
    nodes are, and ``dump_graph`` round-trips whatever it is given. So the edge rows are scanned by
    the same rule, and a relationship type joins the dropped-label report as ``<relationship:TYPE>``.

    Returns ``(dump node ids whose vector must be stripped, dump edge indexes whose vector must be
    stripped)`` — both empty unless ``allow_unserved_vectors``. The ids are returned rather than the
    props being mutated here, because a validator that edits the artifact it validated is how a
    refusal and a repair start disagreeing about what was checked.

    ⛔ IT DOES NOT RETURN THE LABEL REPORT, and the reason is `#11641` round 10's P2-2 finding: this
    pass is PRE-MUTATION, so it cannot know which flagged EDGE will actually be stripped — an edge
    whose endpoint never materialises is skipped by the write loop before its strip, and the flagged
    labels then described a vector that was never dropped (`dropped_vectors: 0` beside
    `dropped_vector_labels: ['<relationship:SUPPORTS>']`, measured on a dump whose only edge was
    dangling). `restore_graph` derives the labels from the rows the strip LOOPS actually touched, so
    the two keys describe one set.
    """
    # The declaration must still name labels the query path serves. Fail closed at the seam, not
    # only in a test: a vocabulary that shrank under this constant would otherwise turn every
    # restore into a write against a label nothing can read.
    require_served_store_labels(
        _VECTOR_RESTORE_LABEL_SET, writer="tortoise.hosted_backup::restore_graph")
    strip: set[int] = set()
    strip_edges: set[int] = set()
    for dump_id, labels, props in node_rows:
        if not isinstance(props.get(EMBEDDING_PROPERTY), list):
            continue
        if _VECTOR_RESTORE_LABEL_SET.intersection(labels):
            continue
        if allow_unserved_vectors:
            strip.add(dump_id)
            continue
        raise ValueError(
            f"Malformed dump node {dump_id!r}: it carries a vector on label(s) "
            f"{list(labels)!r}, none of which `run_vector_query` serves "
            f"({sorted(_VECTOR_RESTORE_LABEL_SET)}). Restoring it would store a vector no "
            "read path can reach, so the artifact is refused before the target graph is "
            "touched (#11641). An OPERATOR can still recover the artifact: "
            "`restore_backup(..., allow_unserved_vectors=True)` restores every other node and edge, "
            "drops only this vector and reports it, so `relabel_legacy_documents()` can repair the "
            "label afterwards — the path a pre-D10 `:Document` dump needs. That lever is deliberately "
            "NOT exposed on the customer import route, for the same reason "
            "`allow_dangling_edges` is not (#3895): it is a repair an operator runs after seeing the "
            "drop, not a customer-side option that would hide it."
        )
    for index, (src, dst, rel_type, props) in enumerate(edge_rows):
        if not isinstance(props, dict) or not isinstance(
                props.get(EMBEDDING_PROPERTY), list):
            continue
        if allow_unserved_vectors:
            strip_edges.add(index)
            continue
        raise ValueError(
            f"Malformed dump edge {src!r}->{dst!r} ({rel_type}): it carries a vector in its "
            "property bag, and a RELATIONSHIP has no label at all — so no `entity_type` reaches it "
            "and `run_vector_query` never looks there. Restoring it would store a vector no read "
            "path can reach, so the artifact is refused before the target graph is touched "
            "(#11641). An OPERATOR can still recover the artifact: "
            "`restore_backup(..., allow_unserved_vectors=True)` restores every node and edge, drops "
            "only this vector and reports it. That lever is deliberately NOT exposed on the "
            "customer import route, for the same reason `allow_dangling_edges` is not (#3895)."
        )
    return strip, frozenset(strip_edges)


#: The labels a coverage-gated ``embedding`` can be attached to, in the order the
#: writer census scans them. A ``:Point``'s vector is RECORD TRUTH (`#5004`), and since
#: `#13971` that is exactly why its restored GRAPH copy is gated: the record holds it, and
#: the in-graph `:Point` index is RETIRED (`#13330`), so re-writing the property on a DR
#: restore would undo a strip that has already run. Gating it keeps the two stores
#: consistent — the strip's own writer census asks this function for every label it
#: stores, and an ungated restore is a writer that puts 37k vectors back on the next DR.
_GATED_RESTORE_LABELS: tuple[str, ...] = ("Object", "Subject", "Event", "Source", "Point")

#: Gated labels whose restore drop is HELD: their counters may keep the vector, but may
#: not yet drop it (`#14560` review F5). **Empty since `#13971`.**
#:
#: ⛔ THE COUNTERS ARE AGGREGATES AND THE DELETE IS PER ROW. `#5004` forbids re-encoding
#: a dropped restored vector, so the only sound evidence for a DELETE is "the record
#: holds THIS row" — the PER-ID ask `record_read.point_vector_keys`, which `#14552`
#: landed for the fold and `#13971` wires into this door. `:Point` was held here while
#: that ask was outstanding: `#14560` made `operator`'s denominator kind-aware, so BOTH
#: of `:Point`'s counters could answer stop on a strong aggregate for the first time and
#: the label whose ~39.6k vectors are the whole reason the gate exists had no per-row
#: evidence behind it. `_restore_retires_vector` now asks per id, and an id the record
#: does not hold keeps the vector, so the hold has nothing left to protect WHERE THE ASK
#: CAN BE TAKEN (a caller with an ambient tenant; see `restore_graph`'s reachability note
#: — this module installs no scope, so on the hosted per-request lanes the gate answers
#: keep and every vector is written).
#:
#: ⚠️ THIS IS NOT AN UN-GATING OF `:Point`: the label stays in
#: :data:`_GATED_RESTORE_LABELS`, so the strip's own writer census still asks and the
#: strip's counterweight is untouched. The set stays (rather than being deleted) because
#: the SDK door reads it as its own hold (`sdk._point_drop_hold`) and a future label may
#: need it. A hold costs bytes on a rare restore; the opposite error costs the vector.
_RESTORE_DROP_HELD: frozenset[str] = frozenset()


def _gated_labels_of(node_labels) -> list[str]:
    """The gated labels a restored node actually carries (order-stable, deduped)."""
    present = set(node_labels or ())
    return [label for label in _GATED_RESTORE_LABELS if label in present]


def _restore_point_vector_keys(keys) -> frozenset[str]:
    """Which restored `:Point` ids the RECORD already answers with a vector (`#13971`).

    THE PER-ID ASK this door needed before it could drop a `:Point` vector. An aggregate
    `record_vectors >= graph_vectors` is not evidence about the row a restore would
    delete: a GRAPH-ONLY id has no record row at all, so a pop takes the only copy and
    `#5004` forbids re-encoding it (`#11395`). `record_read.point_vector_keys` answers the
    row question, and `projection._record_point_vector_keys` is its one armed caller —
    this is a thin LAZY delegate, never a second predicate.

    ⛔ FAIL-CLOSED, IN THE DIRECTION THAT KEEPS THE VECTOR. An unarmed deployment, no
    tenant on this call, an unreachable record and a raised read all answer
    ``frozenset()`` = "the record holds none of these" = every restored `:Point` vector is
    written. That is the conservative direction for a RESTORE (the store it may be
    rebuilding from is the record, and a DR verb normally holds no tenant scope), and it
    is the same answer the fold's own caller gives.

    Lazily imported for the same reason :func:`_restore_retires_vector` imports the gate
    per call: a DR verb must not be taken down by an arming module it cannot read.
    """
    try:
        from tortoise.projection import _record_point_vector_keys

        return _record_point_vector_keys(keys)
    except Exception:  # noqa: BLE001, RUF100 — unknown keeps the graph copy
        logger.warning(
            "#13971: the record could not be asked which restored `:Point` ids it holds "
            "a vector for — every restored `:Point` vector is written, so no graph-only "
            "id loses its only copy", exc_info=True)
        return frozenset()


def _restore_retires_vector(node_labels, *, node_id=None,
                           record_point_ids=None) -> bool:
    """ONE decision for a node: may its restored vector be dropped?

    ⛔ ``all``, NOT ``any`` (#13854 review, F4). The vector serves EVERY gated label
    the node carries, so it may go only when each of them says stop. ``:Source`` is
    the shape this rule was first written for — its vector serves both ``document``
    and ``source``, two populations — and a ``:Subject`` that also carries
    ``:Object`` is the same node with the same property. The two errors are not
    symmetric: keeping a redundant vector costs bytes on a rare restore, while
    dropping one the record does not hold costs the vector — the `#11395` outcome
    no writer may produce.

    A node with NO gated label answers ``False``, and so does one carrying a label no
    gate covers, or an unreadable/unknown answer, because the predicate behind it is
    conservative.

    ⛔ EVERY ASK IS ``require_substantive`` (`#14560`). This function DROPS a restored
    vector and `#5004` forbids re-encoding it, so a TRIVIAL coverage verdict — one whose
    count compared two zeroes and therefore proved nothing about THIS node's row — must
    not license the drop (`#13798`'s marker exists for exactly this consumer). ⚠️ Until
    `#14560` the `:Point` pair was protected by an accident instead: `operator`'s graph
    denominator was its parent `:Point` label, so that conjunct could never answer stop.
    The denominator is kind-aware now (which is what lets the strip's `:Point` gate open at
    all), so the door states the rule it actually needs.

    ⛔ AND `:Point` NEEDS A THIRD FACT THE AGGREGATES CANNOT SUPPLY (`#13971`): the
    RECORD must hold THIS node's row. `require_substantive` closes the VACUOUS aggregate;
    the SUFFICIENT one is still an aggregate, and this is the label it reaches with real
    counts — while a GRAPH-ONLY `:Point` id has no record row at all, so the pop would
    delete its only copy and `#5004` forbids re-encoding it (`#11395`). The caller
    therefore passes ``node_id`` (the restored node's `id` property) and
    ``record_point_ids`` (the record's own answer for the dump's ids), and the arm
    retires only when the id is IN that set. ⚠️ ``record_point_ids=None`` means the read
    was never taken — the gate answer flipped mid-pass, or the caller is a direct
    predicate call — and that keeps the vector, the conservative direction.
    """
    from tortoise.projection.entities import _derived_mirror_required

    def _required(entity_type: str) -> bool:
        """The gate, asked in the form a DELETE may act on."""
        return _derived_mirror_required(entity_type, require_substantive=True)

    # ⛔ A NON-GATED label means the vector may not be a mirror at all (#13854 review, P1):
    # a restored ``:Session:Object`` node carries a :Session's OWN vector, which no counter
    # is authority over, so the ``object`` counter's stop cannot retire it. Keep it, and
    # report nothing. ⚠️ THE EXAMPLE HERE USED TO BE ``:Point:Object`` and no longer can be
    # (`#13971`): ``:Point`` IS gated now, so such a node is decided by the ``point`` /
    # ``operator`` pair as well as the Object one — leaving the old sentence in place read as
    # an instruction to un-gate ``:Point``.
    if set(node_labels or ()) - set(_GATED_RESTORE_LABELS):
        return False
    if "Object" in node_labels and _required("object"):
        return False
    if "Subject" in node_labels and _required("subject"):
        return False
    if "Event" in node_labels and _required("event"):
        return False
    if "Source" in node_labels and (_required("document") or _required("source")):
        return False
    # `:Point` is ONE label serving TWO entity types (`point`, `operator`), so — exactly
    # like `:Source` — the vector may go only when BOTH counters answer stop (`#13971`).
    # ⛔ AND BOTH ANSWERS ARE STILL AGGREGATES, so the per-ID ask is a THIRD conjunct: a
    # restored vector for an id the record holds no row for has no stored value behind it
    # (`CREATE ... SET n = $p` into a required-empty graph), and `#5004` forbids
    # re-encoding what is dropped.
    if "Point" in node_labels:
        if "Point" in _RESTORE_DROP_HELD:
            return False
        if _required("point") or _required("operator"):
            return False
        if not (isinstance(node_id, str) and node_id
                and record_point_ids is not None
                and node_id in record_point_ids):
            return False
    return bool(_gated_labels_of(node_labels))


def _extract_extra_skos_schemes(
    dump: Mapping[str, Any],
    existing_nodes: Iterable[tuple[Sequence[str], Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    """Return deduplicated ``:ConceptScheme`` property bags from ``dump["skos_schemes"]``.

    Record-sourced logical snapshots (``export_snapshot_from_record``) carry
    ``:ConceptScheme`` rows in top-level ``snapshot["skos_schemes"]`` rather
    than in ``snapshot["nodes"]``, whereas FalkorDB ``dump_graph`` already emits
    them as ``:ConceptScheme`` nodes. This helper validates the top-level list
    fail-closed and returns only schemes not already present in ``existing_nodes``.
    """
    raw_schemes = dump.get("skos_schemes")
    if raw_schemes is None:
        return []
    if not isinstance(raw_schemes, list):
        raise ValueError(f"Malformed dump: skos_schemes is not a list ({raw_schemes!r})")

    existing_ids: set[str] = set()
    existing_slugs: set[str] = set()
    for labels, props in existing_nodes:
        if "ConceptScheme" not in labels:
            continue
        sid = props.get("id")
        if isinstance(sid, str) and sid.strip():
            existing_ids.add(sid.strip())
        slug = props.get("slug")
        if isinstance(slug, str) and slug.strip():
            existing_slugs.add(slug.strip())

    from tortoise.ids import deterministic_scheme_id

    extra: list[dict[str, Any]] = []
    for raw in raw_schemes:
        if not isinstance(raw, dict):
            raise ValueError(f"Malformed dump skos_scheme entry: {raw!r}")
        if _DUMP_ID_PROP in raw:
            raise ValueError(
                f"skos_scheme props contain reserved property {_DUMP_ID_PROP!r} — "
                "refusing to clobber it during restore"
            )
        props: dict[str, Any] = {}
        for k, v in raw.items():
            if v is None:
                continue
            if k == "governance_mode":
                props.setdefault("governanceMode", v)
            elif k == "created_at":
                props.setdefault("createdAt", v)
            elif k == "updated_at":
                props.setdefault("updatedAt", v)
            else:
                props[k] = v

        slug_raw = props.get("slug")
        slug = slug_raw.strip() if isinstance(slug_raw, str) and slug_raw.strip() else None
        sid_raw = props.get("id")
        sid = sid_raw.strip() if isinstance(sid_raw, str) and sid_raw.strip() else None
        if not sid and slug:
            sid = deterministic_scheme_id(slug)
            props["id"] = sid
        if not sid and not slug:
            raise ValueError(
                f"Malformed dump skos_schemes entry carries neither id nor slug: {raw!r}"
            )
        if (sid and sid in existing_ids) or (slug and slug in existing_slugs):
            continue
        if sid:
            props["id"] = sid
            existing_ids.add(sid)
        if slug:
            props["slug"] = slug
            existing_slugs.add(slug)
        props.setdefault("role", "topic")
        props.setdefault("governanceMode", "open")
        if slug:
            props.setdefault("title", slug)
        extra.append(props)
    return extra


def restore_graph(g, dump: dict, *, allow_dangling_edges: bool = False,
                  allow_unserved_vectors: bool = False) -> dict:
    """Rebuild the graph from a logical dump into graph handle ``g``.

    Returns ``{"nodes": N, "edges": M}``; with ``allow_dangling_edges=True``
    the returned dict additionally carries ``dropped_edges`` and
    ``dropped_edge_endpoints``, and with ``allow_unserved_vectors=True`` it
    ALWAYS carries ``dropped_vectors`` and ``dropped_vector_labels`` (zero and
    empty when nothing was dropped — unlike ``dropped_edges``, which appears only
    when something was, so a caller reading either key needs no guard). ⛔ The
    two describe the SAME set: the labels are derived from the rows the strip
    loops actually touched, so a flagged row the write loop skips (a dangling
    edge) appears in NEITHER — it is what ``dropped_edges`` reports.

    Raises ValueError on unsafe labels/types, unsupported dump format, or an
    edge whose endpoint is not in the dump's node list. The last one is the
    #3895 integrity gate: a pre-fix dump exported edges over EVERY node while
    its node list omitted the export-skip bookkeeping classes, so edges
    incident to those markers reference nodes the dump does not carry and the
    ``MATCH`` binds nothing. Dropping them silently would be partial data
    loss invisible to verification — hence the refusal.

    ``allow_dangling_edges`` is the explicit, non-silent repair-on-read path
    for artifacts ALREADY WRITTEN by the pre-#3895 writer (the fixed writer
    cannot retroactively add the omitted nodes to a file that exists). It
    restores every linkable edge, DROPS the unlinkable ones, and reports the
    exact count + endpoint ids in the return value (the callers surface them
    in the restore/drill record). It is never the default: a dump whose
    dangling edge is NOT explained by the export-skip class (genuine
    corruption) must keep failing closed, and the reader cannot prove
    provenance for a pre-fix artifact.

    #3902: after the edge phase the per-graph event-log counter is re-seeded
    (see ``_restore_event_meta``) so a subsequent ``next_seq`` cannot collide
    with a restored ``seq``. New dumps carry it exactly; old dumps (no
    ``event_meta`` key) have it re-derived from the restored ``:GraphEvent``
    log.

    ``allow_unserved_vectors`` is the SAME repair-on-read shape for ``#11641``'s
    vector bound: an artifact may carry a vector on a label no read path serves
    (every graph written before D10 still holds ``:Document``), and a refusal
    that cannot be lifted would make that artifact — and the relabel migration
    that repairs it — unreachable at DR time. It restores every other node and
    edge, DROPS the unserved vectors, KEEPS the nodes so the migration can still
    run, and reports the count + the labels of the vectors it ACTUALLY dropped. Never the default,
    and not revision-gated (see the note at the check itself).

    ⛔ The bound covers the dump's EDGE property bags as well as its nodes, and
    the strict path refuses both. A relationship carries no label at all, so an
    ``embedding`` in an edge bag is unserved by construction — and ``SET r = $p``
    writes the bag verbatim, which made that the one restore shape that could
    still land a vector where nothing queries it (review round 7). Under the flag
    such a vector is dropped from the edge, the edge itself is kept, and its
    relationship type is reported as ``<relationship:TYPE>``.
    """
    if not isinstance(dump, dict) or dump.get("format") != DUMP_FORMAT:
        raise ValueError(
            "Unsupported dump format: "
            f"{dump.get('format') if isinstance(dump, dict) else type(dump)!r}"
        )
    nodes = dump.get("nodes", [])
    edges = dump.get("edges", [])
    # Container types are part of the fail-closed contract: a non-list / a
    # non-dict prop bag is CORRUPTION and must surface as a ValueError (the
    # import endpoint maps ValueError to 422 + quarantine), never as an
    # uncaught TypeError/500 with no quarantine record (#3895 review P1).
    if not isinstance(nodes, list):
        raise ValueError(f"Malformed dump: nodes is not a list ({nodes!r})")
    if not isinstance(edges, list):
        raise ValueError(f"Malformed dump: edges is not a list ({edges!r})")
    # #3895: a rev-2 writer restricts BOTH halves to one node set, so it can
    # never emit a dangling edge. Salvaging a rev-2 artifact would therefore
    # mask CORRUPTION as a legacy artifact — refuse it. Revision is absent on
    # every pre-fix artifact (rev 1) by definition.
    revision = dump.get("dump_revision", 1)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise ValueError(f"Malformed dump dump_revision: {revision!r}")
    if allow_dangling_edges and revision >= _DUMP_REVISION:
        raise ValueError(
            f"allow_dangling_edges is for pre-#3895 artifacts (dump_revision 1); "
            f"this artifact declares dump_revision {revision}, whose writer cannot "
            "emit a dangling edge — a dangling edge here is corruption, not a "
            "legacy artifact. Refusing to salvage it."
        )

    # Validate EVERY node/edge before mutating the target graph: a malformed
    # row or an unsafe relationship type must abort before any node is created
    # (and as a ValueError — the import endpoint maps it to a 422 + quarantine,
    # never an uncaught TypeError/500; #3895 review P1).
    node_rows: list[tuple[int, list[str], dict]] = []
    for n in nodes:
        if not isinstance(n, dict) or "dump_id" not in n:
            raise ValueError(f"Dump node missing dump_id: {n!r}")
        labels = n.get("labels") or []
        if not isinstance(labels, list):
            raise ValueError(f"Malformed dump node labels: {labels!r}")
        safe_labels = [_sanitize_label(l) for l in labels]  # noqa: E741
        raw_props = n.get("props") or {}
        if not isinstance(raw_props, dict):
            raise ValueError(f"Malformed dump node props: {raw_props!r}")
        props = dict(raw_props)
        if _DUMP_ID_PROP in props:
            raise ValueError(
                f"Node props contain reserved property {_DUMP_ID_PROP!r} — "
                "refusing to clobber it during restore"
            )
        node_rows.append((
            _coerce_dump_id(n["dump_id"], "node dump_id"), safe_labels, props))

    edge_rows: list[tuple[int, int, str, dict]] = []
    for e in edges:
        if not isinstance(e, dict) or not all(
                k in e for k in ("src", "dst", "type")):
            raise ValueError(f"Malformed dump edge (missing src/dst/type): {e!r}")
        raw_props = e.get("props") or {}
        if not isinstance(raw_props, dict):
            raise ValueError(f"Malformed dump edge props: {raw_props!r}")
        edge_rows.append((
            _coerce_dump_id(e["src"], "edge src"),
            _coerce_dump_id(e["dst"], "edge dst"),
            _sanitize_label(e["type"]),
            dict(raw_props),
        ))

    extra_schemes = _extract_extra_skos_schemes(
        dump,
        ((labels, props) for _did, labels, props in node_rows),
    )

    # #11641: the VECTOR half of the same pre-mutation validation (#3895's discipline). A node that
    # carries a vector is about to be written label-scoped below, so the label it will be written
    # against must be one `run_vector_query` serves; an EDGE that carries one is refused outright,
    # because a relationship has no label at all and `SET r = $p` writes the bag verbatim. Checked
    # HERE, before any node or edge is written, so a refusal leaves the target untouched and the
    # import endpoint quarantines the artifact.
    # ⛔ NOT revision-gated, unlike `allow_dangling_edges`: a dangling edge was a defect of ONE
    # writer version (rev 2 provably cannot produce one), whereas an unserved vector is a property
    # of the graph's CONTENT and can sit in a dump of ANY revision — a graph written before D10
    # still holds `:Document`. A version gate here would refuse the very artifacts the repair path
    # exists for.
    (strip_vector_ids,
     strip_edge_vector_indexes) = _require_served_restore_labels(
        node_rows, edge_rows,
        allow_unserved_vectors=allow_unserved_vectors)
    strip_scheme_vector_indexes: set[int] = set()
    for s_idx, sp in enumerate(extra_schemes):
        if isinstance(sp.get(EMBEDDING_PROPERTY), list):
            if allow_unserved_vectors:
                strip_scheme_vector_indexes.add(s_idx)
            else:
                raise ValueError(
                    f"Malformed dump skos_scheme {sp.get('id') or sp.get('slug')!r}: "
                    "it carries a vector on label ['ConceptScheme'], which "
                    "`run_vector_query` does not serve (#11641)."
                )

    # ── #13626: the WRITE-STOP for the coverage-gated labels' vectors ──
    # A restore re-materialises a dump, so it is a WRITER of `embedding` on every label it
    # carries — the census names it for `:Object`, `:Subject`, `:Event` and `:Source`
    # (`tortoise.embed_writer_register` declares `stores` for all five), and a strip that
    # ignored it would be undone by the next disaster-recovery restore.
    #
    # ⛔ WHY THIS DOES NOT WEAKEN THE RESTORE. `mirror_required` answers True in EVERY
    # unknown — an unarmed deployment, an unresolvable record DSN, and (the case that
    # matters at DR time) NO TENANT on this call at all. A restore is a maintenance verb,
    # not a request, so it normally holds no tenant scope and the gate answers "keep the
    # vector": the dump is re-materialised verbatim, exactly as before. The gate can only
    # answer False when THIS tenant's record has proved it holds the label's vectors, i.e.
    # when the graph copy is redundant and the record remains the serving store — and
    # even then only the vector is dropped: the node, its labels and every other property
    # are written, and the drop is REPORTED (below/returned) rather than silent.
    #
    # ⛔ `:Source` ASKS BOTH OF ITS TYPES AND DROPS ONLY WHEN BOTH SAY STOP. `:Source` is
    # one node whose vector serves two `entity_type`s (`document` and `source`), and the
    # record's two counts are taken over two different populations, so either answer alone
    # is evidence about only half of it. The conservative combination is the safe one here
    # because the two errors are not symmetric: keeping a redundant vector costs bytes on a
    # restore that happens rarely, while dropping one the record does not hold costs the
    # vector — the `#11395` outcome no writer may produce.
    #
    # ⛔ AND THAT IS THE RULE FOR EVERY CO-LABELLED NODE, NOT ONLY `:Source` (#13854 review,
    # F4). A `:Subject` can also carry `:Object` (`sdk.py`'s `_sibling`), and the SAME
    # argument applies verbatim: the one vector serves both halves, so either answer alone
    # is evidence about one half. The pops below used to be four INDEPENDENT `if`s — i.e.
    # OR across the labels a node carries, where every other writer of this contract drops
    # on AND — so a restored `:Object:Subject` node with `object` verified and `subject`
    # unverified came back with no graph vector while the record may not hold one, the
    # exact "vector in neither store" state `_update_entity`'s per-label rebinding exists
    # to prevent. `_restore_retires_vector` is that ONE decision.
    #
    # ⛔ THE VECTOR IS POPPED FROM `node_rows` ITSELF, not from a copy, because TWO write
    # passes read these rows: the CREATE loop (which stores `props` verbatim, including a
    # plain-list `embedding`) and the `vecf32` pass. A decision taken in one of them would
    # leave the other storing the vector — the strip-race this whole change closes, one
    # pass over. Popping here makes the two passes agree BY CONSTRUCTION, and an absent
    # vector makes the CREATE write no property and drops the row from the `vecf32` pass.
    retired_vectors = 0
    retired_vector_labels: set[str] = set()
    # The ONE predicate, asked through the fold's helper so an unreadable arming module
    # answers "keep the vector" rather than taking a DR verb down.
    from tortoise.projection.entities import _derived_mirror_required
    # ⛔ THE PER-ID ASK, TAKEN ONCE AND ONLY WHERE IT CAN CHANGE ANYTHING (#13971). It is
    # a record read over every `:Point` id the dump would restore — worth one bounded
    # query, but only in the state where the label's drop can actually happen: the hold
    # lifted, the dump carrying list vectors, and BOTH `:Point` counters answering stop
    # SUBSTANTIVELY. In every other state `_restore_retires_vector` has already returned
    # False, so asking the record there would be a query with no possible effect. `None`
    # means "not asked" and keeps every `:Point` vector.
    # ⚠️ REACHABILITY, stated rather than implied: this gate is a CACHE-ONLY verdict on
    # this door (`_derived_mirror_required` passes no graph population, and a restore is
    # not the operator tool that holds one), and it resolves its tenant AMBIENTLY
    # (`record_tenant()`) — this module installs no scope of its own. So the state is reached
    # by a caller INSIDE `use_record_tenant`, or by a process that declared single tenancy
    # with the `TORTOISE_RECORD_ORG_ID`/`_GRAPH_ID` pair (a declaration the hosted lane
    # forbids, `fly.toml`: the multi-tenant lane carries its tenant per request). ⛔ The
    # hosted REST and IMPORT routes carry the tenant BY VALUE on the SDK they open
    # (`hosted_api._bind_record_tenant`) and enter no ambient scope, and they call this door
    # with a raw `db` — so there the gate answers keep, the read is never taken, and every
    # `:Point` vector is WRITTEN. Stated because it is easy to over-read the lift: on those
    # lanes nothing is dropped by this change, which is the conservative direction this door
    # has always had.
    record_point_ids: frozenset[str] | None = None
    if "Point" not in _RESTORE_DROP_HELD:
        _dump_point_ids = [
            _props.get("id") for _nid, _labels, _props in node_rows
            if ("Point" in _labels
                and isinstance(_props.get(EMBEDDING_PROPERTY), list)
                and isinstance(_props.get("id"), str) and _props.get("id"))
        ]
        if (_dump_point_ids
                and not _derived_mirror_required("point", require_substantive=True)
                and not _derived_mirror_required("operator",
                                                 require_substantive=True)):
            record_point_ids = _restore_point_vector_keys(_dump_point_ids)
    _restored_point_ids = (record_point_ids if record_point_ids is not None
                           else frozenset())
    for _node_id, node_labels, node_props in node_rows:
        if not isinstance(node_props.get(EMBEDDING_PROPERTY), list):
            continue
        _node_point_id = (node_props.get("id")
                          if "Point" in node_labels else None)
        # ⛔ ONE DECISION FOR THE NODE, THEN the per-label arms (#13854 review, F4). The
        # guard is `all(...)` over EVERY gated label this node carries; the arms below it
        # are the census's grammar — `tools/strip_graph_entity_vectors.py` reads a
        # write-stop as `if <THIS label's ask>: pop("embedding")`, so a shape that only
        # ASKS inside a helper would be a writer the census must report as STILL EMITTING.
        # They therefore ask once more each, and the duplication can only ever be
        # fail-CLOSED: a predicate that flipped between the two asks on one node would skip
        # a retirement, never take one the guard refused.
        if not _restore_retires_vector(node_labels, node_id=_node_point_id,
                                       record_point_ids=record_point_ids):
            continue
        # ⛔ THE LITERAL `"embedding"`, not this module's `EMBEDDING_PROPERTY` — the
        # strip's writer census reads the removed property BY NAME
        # (`tools/strip_graph_entity_vectors.py::_removes_embedding` accepts `pop("embedding")`
        # and does not resolve a constant), and a form it cannot read is a writer it must
        # report as STILL EMITTING — i.e. a label refused a strip it is entitled to.
        if "Object" in node_labels and not _derived_mirror_required("object"):
            node_props.pop("embedding", None)
        if "Subject" in node_labels and not _derived_mirror_required("subject"):
            node_props.pop("embedding", None)
        if "Event" in node_labels and not _derived_mirror_required("event"):
            node_props.pop("embedding", None)
        if ("Source" in node_labels
                and not _derived_mirror_required("document")
                and not _derived_mirror_required("source")):
            node_props.pop("embedding", None)
        if ("Point" in node_labels
                and not _derived_mirror_required("point")
                and not _derived_mirror_required("operator")
                and _node_point_id in _restored_point_ids):
            node_props.pop("embedding", None)
        if not isinstance(node_props.get(EMBEDDING_PROPERTY), list):
            retired_vectors += 1
            # ⛔ THE LABELS THAT ANSWERED STOP, not every label on the node (#13854
            # review, P3). The list is operator-facing (the result field and the log
            # line), so reporting `Point`/`Subject` for a `:Subject:Object` node whose
            # only stop was `object` is a wrong diagnosis after a DR restore even though
            # no stored byte was wrong. The guard above is the reason this set is exact:
            # a node that retires here had EVERY gated label it carries answer stop, so
            # this set is non-empty by construction — no placeholder fallback, which would
            # only ever MASK a divergence between the guard and this reporter.
            retired_vector_labels.update(_gated_labels_of(node_labels))

    # The function REBUILDS a graph — it does not merge into one. Rejecting a
    # dirty target keeps the returned counts coherent (they describe the dump's
    # content) and keeps the graph-wide `__dump_id` cleanup from clobbering
    # pre-existing nodes (#3895 review P1). Export-skip bookkeeping (the
    # projection's FTS markers) is not content and is tolerated.
    from tortoise.hosted_api import _is_export_skip_node
    for row in g.query("MATCH (n) RETURN labels(n), properties(n)").result_set:
        labels = [str(l) for l in (row[0] or [])]  # noqa: E741
        if not _is_export_skip_node(labels, dict(row[1] or {})):
            raise ValueError(
                "restore_graph target graph is not empty — it rebuilds a graph "
                "from a dump, it does not merge into an existing one. Restore "
                "into a fresh temp graph instead."
            )
    # Baseline AFTER the emptiness check: a tolerated export-skip marker may
    # carry an edge, so the graph's total edge count is not necessarily this
    # restore's count (#3895 review P2).
    baseline_edges = int(g.query(
        "MATCH ()-[r]->() RETURN count(r)").result_set[0][0])

    create_rows: list[tuple[int | None, list[str], dict]] = [
        *node_rows,
        *((None, ["ConceptScheme"], sp) for sp in extra_schemes),
    ]
    for dump_id, labels, props in create_rows:
        props = dict(props)
        if dump_id is not None:
            if dump_id in strip_vector_ids:
                # `allow_unserved_vectors` (#11641): the node is restored WITHOUT its vector, so the
                # migration that relabels it can still run. Popped here rather than only skipped in the
                # vector pass below — the node CREATE would otherwise carry the plain-list value and
                # leave an `embedding` that is neither served nor absent (a plain list also poisons
                # vector search, which is why the vecf32 pass exists at all).
                props.pop(EMBEDDING_PROPERTY, None)
            props[_DUMP_ID_PROP] = dump_id
        elif isinstance(props.get(EMBEDDING_PROPERTY), list):
            props.pop(EMBEDDING_PROPERTY, None)
        if "Concept" in labels and isinstance(props.get("behavior"), Mapping):
            # Older record-sourced dumps serialized public.concept.behavior as a
            # nested dict, which FalkorDB rejects on SET n = $p; normalize to
            # behaviorJson matching _upsert_concept / ConceptCache.load_from_graph.
            beh = props.pop("behavior")
            if beh and "behaviorJson" not in props:
                props["behaviorJson"] = json.dumps(beh, sort_keys=True)
        safe_labels = ":".join(labels)
        if safe_labels:
            g.query(f"CREATE (n:{safe_labels}) SET n = $p", params={"p": props})
        else:
            g.query("CREATE (n) SET n = $p", params={"p": props})  # unlabeled node

    # Re-encode vector props as vecf32 in CHUNKED batches (the falkordb client
    # inlines params into the query header — a single unbounded UNWIND for a
    # large embedding-heavy graph would exceed socket_timeout/redis bulk
    # limits; a plain-list embedding would poison vector search — search_engine
    # documents this).
    #
    # #11641: the write NAMES the label it stores on, taken from the declaration above, instead of
    # matching a bare `(n {__dump_id:r.id})` and letting the node's own label decide where the
    # vector landed. On the STRICT path `_require_served_restore_labels` has already refused any
    # vector-bearing node with no served label, so every row here has one; under
    # `allow_unserved_vectors` the rows it marked instead REACH the `label is None` branch below,
    # which drops the vector and keeps the node. A multi-label node is grouped under its served
    # label either way, which is the label a read queries it by. One statement per label (≤5)
    # rather than one per node.
    embed_rows_by_label: dict[str, list[dict]] = {}
    dropped_vectors = len(strip_scheme_vector_indexes)
    for dump_id, labels, props in node_rows:
        vector = props.get(EMBEDDING_PROPERTY)
        if not isinstance(vector, list):
            continue
        label = next(
            (l for l in labels if l in _VECTOR_RESTORE_LABEL_SET),  # noqa: E741
            None,
        )
        if label is None:
            # `_require_served_restore_labels` refused this above unless the caller opted into the
            # repair path, so here it means "drop the vector, keep the node". The explicit check is
            # not redundant: without it the `None` key reaches `sorted()` below and raises
            # `TypeError`, which the import endpoint does NOT map to a 422 + quarantine (it maps
            # `ValueError`) — so a moved guard would turn a refused artifact into a 500.
            dropped_vectors += 1
            continue
        embed_rows_by_label.setdefault(label, []).append(
            {"id": dump_id, "v": vector})
    for label in sorted(embed_rows_by_label):
        embed_rows = embed_rows_by_label[label]
        for i in range(0, len(embed_rows), _EMBED_BATCH):
            chunk = embed_rows[i:i + _EMBED_BATCH]
            g.query(
                f"UNWIND $rows AS r MATCH (n:{label} {{{_DUMP_ID_PROP}:r.id}}) "
                + clear_then_set_prefix("n", "r.v")
                + "SET " + set_embedding_clause("n", "r.v"),
                params={"rows": chunk},
            )

    # An unpaged bridge read would mistake every endpoint beyond the server
    # result cap for a dangling edge, including on legacy salvage restores.
    bridge_query = (
        f"MATCH (n) WHERE id(n) >= $cursor AND n.{_DUMP_ID_PROP} IS NOT NULL "
        f"RETURN id(n), n.{_DUMP_ID_PROP} ORDER BY id(n) LIMIT $batch"
    )
    present_ids = {int(row[1]) for row in _paged_rows(g, bridge_query, 0)} if node_rows else set()
    if len(present_ids) != len(node_rows):
        raise ValueError("Incomplete or duplicate restore bridge IDs")

    def _linkable(row: tuple[int, int, str, dict]) -> bool:
        return row[0] in present_ids and row[1] in present_ids

    unlinkable = [row for row in edge_rows if not _linkable(row)]
    missing_endpoints = sorted({
        endpoint
        for _s, _d, _t, _p in unlinkable
        for endpoint in (_s, _d)
        if endpoint not in present_ids
    })

    # ⛔ THE REPORTED LABELS DESCRIBE THE VECTORS ACTUALLY STRIPPED — the same set `dropped_vectors`
    # counts — and NOT the rows the pre-mutation pass flagged (`#11641` round 10, P2-2). That pass
    # runs before anything is written, so it cannot know that an edge whose endpoint never
    # materialised is `continue`d below BEFORE its strip; reporting its type made the two keys
    # disagree about one event (`dropped_vectors: 0` beside
    # `dropped_vector_labels: ['<relationship:SUPPORTS>']`, measured). Both are derived from the sets
    # the strip loops themselves walk: every flagged node is created (so its vector IS popped), and a
    # flagged edge is stripped only when it is linkable.
    # ⛔ The EDGE spelling comes from `cache_projection.relationship_target`, its ONE owner
    # (`#12015` review): a format composed independently here and in the projection is how one
    # of them moves and leaves the other's consumer classifying an edge as a record label.
    # Imported at the POINT OF USE, which is this module's own convention for reaching out
    # (`alert_channel`, `record_backup`, `backup_sweep`, `hosted_api` all import from here the
    # same way) — a DR verb should not pull another subsystem's import graph in at module
    # scope. There is no cycle here (`cache_projection` never imports `hosted_backup`), so
    # module scope would also work; this is the lighter of two valid choices, not a constraint.
    from tortoise.cache_projection import is_relationship_target, relationship_target

    dropped_vector_labels = sorted({
        label
        for dump_id, labels, _props in node_rows
        if dump_id in strip_vector_ids
        for label in (labels or (_UNLABELLED_DUMP_ENTRY,))
    } | ({"ConceptScheme"} if strip_scheme_vector_indexes else set()) | {
        relationship_target(edge_rows[index][2])
        for index in strip_edge_vector_indexes
        if _linkable(edge_rows[index])
    })

    for index, (s, d, safe_type, props) in enumerate(edge_rows):
        if s not in present_ids or d not in present_ids:
            continue
        if index in strip_edge_vector_indexes:
            # `_require_served_restore_labels` marked this row: it carries a vector, and a
            # relationship has no label at all, so the vector is unserved by construction. Drop the
            # VECTOR, keep the edge and its other properties — the repair path's contract is "drop
            # only what no read path can reach", and an edge without its embedding is still the edge.
            props = {k: v for k, v in props.items() if k != EMBEDDING_PROPERTY}
            dropped_vectors += 1
        g.query(
            f"MATCH (a {{{_DUMP_ID_PROP}:$s}}), (b {{{_DUMP_ID_PROP}:$d}}) "
            f"CREATE (a)-[r:{safe_type}]->(b) SET r = $p",
            params={"s": s, "d": d, "p": props},
        )

    g.query(f"MATCH (n) WHERE n.{_DUMP_ID_PROP} IS NOT NULL REMOVE n.{_DUMP_ID_PROP}")
    # Delta over THIS restore (the graph may hold tolerated skip-marker edges).
    created_edges = int(g.query(
        "MATCH ()-[r]->() RETURN count(r)").result_set[0][0]) - baseline_edges
    total_edges = len(edge_rows)

    if unlinkable and not allow_dangling_edges:
        # Fail closed. The message names the exact count, the missing endpoint
        # ids, and the only node class a pre-#3895 writer omitted — a bare
        # "dump references missing nodes" is what made this undiagnosable.
        shown = ", ".join(str(x) for x in missing_endpoints[:10])
        more = "" if len(missing_endpoints) <= 10 else \
            f" (+{len(missing_endpoints) - 10} more)"
        raise ValueError(
            f"Edge restore incomplete: {created_edges}/{total_edges} linked — "
            f"{len(unlinkable)} edge(s) reference node id(s) absent from the "
            f"dump's node list [{shown}{more}]. A pre-fix logical dump "
            f"(#3895) exports edges over EVERY node while its node list "
            f"omits the export-skip bookkeeping classes (GraphEventMeta, "
            f"TeamMeta, EpMeta, Meta{{point_fts_v2, event_fts_v2}}), so an "
            f"edge incident to one of those can never be linked. Re-write the "
            f"artifact with the fixed writer for a complete restore, or run the "
            f"pipeline-level salvage repair "
            f"(restore_backup(..., allow_dangling_edges=True)) to restore the "
            f"{created_edges} linkable edge(s) with these {len(unlinkable)} "
            f"reported as dropped — it is not exposed on the customer restore "
            f"route by design."
        )
    # Invariant: the dump's node set and edge set agree (#3895). If the
    # created count disagrees with what the dump promises to link, the dump
    # is internally inconsistent — refuse rather than report a partial
    # restore as complete.
    if created_edges != total_edges - len(unlinkable):
        raise ValueError(
            f"Edge restore incomplete: {created_edges}/"
            f"{total_edges - len(unlinkable)} linkable edge(s) created — "
            f"dump/restore disagree on the edge set"
        )
    if unlinkable:
        logger.warning(
            "restore_graph: dropped %d unlinkable edge(s) referencing "
            "absent node id(s) %s — allow_dangling_edges=True (legacy "
            "pre-#3895 artifact)",
            len(unlinkable), missing_endpoints,
        )
    # #3902: re-seed the per-graph event-log counter AFTER the edge phase and
    # BEFORE the count verification / the caller's temp→live swap, so the
    # GRAPH.COPY carries the watermark into the live graph. The counter node
    # is export-skip state — it is excluded from the node count below.
    _restore_event_meta(g, dump.get("event_meta"))

    # A row per node would truncate at RESULTSET_SIZE on large restores.
    actual_nodes = _data_node_count(g)
    result = {"nodes": int(actual_nodes), "edges": int(created_edges)}
    if unlinkable:
        # Only reachable with allow_dangling_edges=True — the strict path
        # raised above. Reported, never silent.
        result["dropped_edges"] = len(unlinkable)
        result["dropped_edge_endpoints"] = missing_endpoints
    if dropped_vectors:
        # Only reachable with allow_unserved_vectors=True — same rule: the strict
        # path raised before any node was created. Reported, never silent.
        # ⛔ WHAT SURVIVES DIFFERS BY TARGET, AND SO DOES WHAT CAN BE DONE ABOUT IT — and
        # neither half is "repair the vector": the vector is ALREADY STRIPPED above, by
        # the time this line is composed. A node keeps its label (or can be given one), so
        # a relabel makes the NODE served and a RE-EMBED then lands where the read path
        # serves it; a RELATIONSHIP has no label at all and no product read path queries a
        # relationship vector, so that drop is FINAL. (`#12015` reviews rounds 3-10: this
        # block said "a node keeps its label, so a relabel migration repairs its vector"
        # and "only an explicit property clear removes it" — both false for the reason
        # above, which is why the arms below name a re-embed and a label ADD rather than a
        # vector repair.)
        # ⚠️ Logged as well as returned, exactly as `dropped_edges` is: a caller that reads only
        # `counts["nodes"]/["edges"]` would otherwise lose real vectors with nothing in the log.
        node_targets = [t for t in dropped_vector_labels
                        if not is_relationship_target(t)]
        edge_targets = [t for t in dropped_vector_labels
                        if is_relationship_target(t)]
        # ⛔ A NODE entry is NOT automatically relabel-repairable either (`#12015` review
        # round 4). The mint above writes `<unlabelled>` for a dump node whose `labels` bag
        # is EMPTY, and such a node carries no label for a relabel walk to match: the only
        # route, `relabel_legacy_documents()`, is `MATCH (n:Document)`-scoped, so it cannot
        # reach it. Classifying it as a plain node target sent the operator to a no-op —
        # the same defect this clause was being fixed for, one sentinel over.
        unlabelled_targets = [t for t in node_targets if t == _UNLABELLED_DUMP_ENTRY]
        # ⛔ EACH CLASS MAY BE PRESENT INDEPENDENTLY, so the sentence is COMPOSED from what
        # was actually dropped (`#12015` reviews rounds 5, 7 and 8). Three defects lived
        # in the earlier forms: an arm named "the edges kept beside them" over an
        # edge-free drop (a claim outrunning the labels); the concluding clause offered an
        # explicit property clear as the ONLY route for a label-less NODE; and BOTH node
        # arms promised that a label ADD makes "the vector" reachable — which is FALSE at
        # the moment the line is emitted, because the restore DELETES the vector
        # (`props.pop(EMBEDDING_PROPERTY, None)` on every flagged node) and writes nothing
        # back. The label ADD makes the NODE served, so a RE-EMBED lands where the read
        # path serves it; the dropped vector itself is gone, and saying otherwise sends the
        # operator looking for a vector that no step can bring back. The walk is
        # `MATCH (n:Document)`-scoped, so only a `Document` entry can be promised it at
        # all; the walk's label is imported rather than restated, so its scope has one
        # owner (`tortoise/migrate_kinds.py`).
        from tortoise.migrate_kinds import _LEGACY_DOCUMENT_LABEL

        relabel_repairable = [t for t in node_targets if t == _LEGACY_DOCUMENT_LABEL]
        other_labelled = [t for t in node_targets
                          if t not in (_LEGACY_DOCUMENT_LABEL, _UNLABELLED_DUMP_ENTRY)]
        parts: list[str] = []
        if relabel_repairable:
            parts.append("nodes kept so a relabel migration makes them SERVED — the "
                         "dropped vector is GONE, so re-embed after the relabel")
        if other_labelled:
            parts.append(
                "nodes kept whose label no relabel walk matches — the dropped vector "
                "is GONE; add a SERVED label (`SET n:Source`, with the `url` a Source "
                "resolves by) and re-embed")
        if unlabelled_targets:
            parts.append(
                "the nodes the dump gave no label, so NO relabel migration can repair "
                "them — the dropped vector is GONE; add a SERVED label "
                "(`SET n:Source`, with the `url` a Source resolves by) and re-embed")
        if edge_targets:
            # ⛔ AND THE EDGE DROP IS FINAL (`#12015` review round 9). The vector is already
            # gone, so there is nothing left for a property clear to remove, and a
            # relationship vector INDEX serves nothing: every `idx.vector.queryNodes` call
            # site interpolates a NODE label from `ENTITY_TYPE_LABELS`, so no `entity_type`
            # reaches a relationship — which is this module's own definition of unserved,
            # 400 lines up. Do not offer a served-edge route the product does not implement.
            parts.append(
                "edges kept — a relationship carries NO label at all, so NO relabel can "
                "reach the dropped vector, nothing in the product queries a relationship "
                "vector, and no shipped writer can put one back (this change declines a "
                "relation vector at BOTH projection doors, so a re-ingest cannot restore "
                "it either): that drop is FINAL")
        remedy = "; ".join(parts)
        logger.warning(
            "restore_graph: dropped %d vector(s) on unserved target(s) %s — "
            "allow_unserved_vectors=True (%s)",
            dropped_vectors, dropped_vector_labels, remedy,
        )
    if allow_unserved_vectors:
        # Unconditional under the flag, unlike `dropped_edges` above: the docstring promises the
        # returned dict CARRIES these keys, and a caller writing `restored["dropped_vectors"]` — the
        # form `restore_backup`'s own docstring prescribes — got a KeyError on the healthy path where
        # nothing was dropped (review round 7, finding 4).
        result["dropped_vectors"] = dropped_vectors
        result["dropped_vector_labels"] = dropped_vector_labels
    if retired_vectors:
        # #13626: the coverage gate answered "the record already holds these", so the
        # restore kept every node and its other properties and did not re-create the
        # vector. Returned AND logged, exactly as `dropped_edges`/`dropped_vectors` are:
        # a caller reading only `nodes`/`edges` must not be the only record of it. These
        # are deliberately NOT folded into `dropped_vectors` — that key means "a vector no
        # read path serves, dropped by the repair-on-read path", whose remedy (relabel +
        # re-embed) is the opposite of this one (the vector is SERVED, from the record).
        result["retired_vectors"] = retired_vectors
        result["retired_vector_labels"] = sorted(retired_vector_labels)
        logger.info(
            "restore_graph: %d node vector(s) on %s NOT re-created — the record has "
            "proved it holds this tenant's vectors for those labels (#13610 option 2); "
            "the nodes and all other properties were restored",
            retired_vectors, sorted(retired_vector_labels))
    return result


# ── storage (S3-compatible / in-memory) ──────────────────────────────────────


class BackupStorage(Protocol):
    def upload(self, key: str, data: bytes, content_type: str | None = None) -> None: ...
    def download(self, key: str) -> bytes:
        """Return the object's bytes.

        ⛔ MUST be safe to call concurrently: `list_backups` issues up to
        `_LIST_MANIFEST_MAX_INFLIGHT` of these at once from a thread pool. A
        stateful or single-threaded implementation (a cursor, a shared mutable
        request builder, a non-reentrant client) breaks the first time an org's
        backups are listed, not at construction. Both shipped implementations are
        safe: `R2Storage` shares one boto3 client (thread-safe for calls) and
        `MemoryStorage` reads a dict.
        """
        ...
    def list(self, prefix: str) -> list[str]: ...
    def delete(self, key: str) -> None: ...
    def create_if_not_exists(self, key: str, data: bytes) -> bool: ...
    def head_bucket(self) -> None:
        """Bucket-scoped reachability probe: return normally iff the substrate ANSWERED.

        #8422: the ONE thing an object/prefix operation cannot tell you. A
        ``list()`` failure conflates "the store does not answer" (network, DNS,
        revoked key) with "the store answers but this credential may not list"
        — two DR tiers that need different recovery evidence (#3147). A
        bucket-scoped HEAD is answered BEFORE any prefix or key is consulted, so
        a caller that sees it return has positive evidence the substrate is
        REACHABLE and the failure it just hit belongs to the listing/measurement
        tier.

        Raise on failure (never return a bool): every implementation already
        normalises its errors to an exception, and a boolean would let a caller
        read "not implemented" as "reachable". A store that cannot probe at all
        should simply not define this method — callers treat its ABSENCE as "no
        evidence", which is the conservative direction (see
        ``backup_watcher._r2_bucket_reachable``).
        """
        ...


def _r2_endpoint_from_env() -> str:
    account = os.environ.get("R2_ACCOUNT_ID", "").strip()
    if not account:
        return ""
    return f"https://{account}.r2.cloudflarestorage.com"


def _r2_config_from_env() -> tuple[str, str, str, str]:
    """Resolve the DEFAULT R2 settings from env, as
    ``(endpoint, access_key_id, secret_access_key, bucket)``.

    The endpoint is DERIVED from ``R2_ACCOUNT_ID`` (see
    ``_r2_endpoint_from_env``), so the tuple changes iff any ``R2_*`` var does.
    It is BOTH what ``R2Storage.__init__`` builds the default store from AND the
    cache key ``hosted_api._backup_storage`` keys its process-wide store on
    (#3968) — one function, so the key and the store can never disagree about
    what "the same R2 config" means."""
    return (
        _r2_endpoint_from_env(),
        os.environ.get("R2_ACCESS_KEY_ID", ""),
        os.environ.get("R2_SECRET_ACCESS_KEY", ""),
        os.environ.get("R2_BUCKET", ""),
    )


def _is_no_such_key_error(e: Exception) -> bool:
    """True when ``e`` is a botocore ClientError for a missing S3/R2 key."""
    try:
        from botocore.exceptions import ClientError
    except ImportError:
        return False
    if not isinstance(e, ClientError):
        return False
    return str(e.response.get("Error", {}).get("Code", "")) == "NoSuchKey"


class R2Storage:
    """Cloudflare R2 (S3-compatible) backup store. boto3 lazy-imported."""

    def __init__(
        self,
        *,
        endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        bucket: str | None = None,
    ):
        env_endpoint, env_ak, env_sk, env_bucket = _r2_config_from_env()
        self._endpoint = endpoint_url or env_endpoint
        self._ak = access_key_id or env_ak
        self._sk = secret_access_key or env_sk
        self._bucket = bucket or env_bucket
        if not all([self._endpoint, self._ak, self._sk, self._bucket]):
            raise RuntimeError(
                "R2 not configured — set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, "
                "R2_SECRET_ACCESS_KEY, R2_BUCKET"
            )
        self._client = None
        # #13097: the manifest pool makes 8 simultaneous first-callers routine, so
        # this lazy init needs to be atomic. Without the lock a cold start builds
        # up to one boto3 client PER THREAD (each with its own urllib3 pool), and
        # since every thread then returns whatever `self._client` currently holds,
        # several clients end up in concurrent use while the rest are dropped
        # unclosed — splitting the connection budget and re-paying construction
        # (credential chain + config load) on the first request after a deploy.
        self._client_lock = threading.Lock()

    def _s3(self):
        # Double-checked: the fast path (already built) must not take the lock.
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                import boto3
            except ImportError as e:
                raise RuntimeError(
                    "boto3 not installed — install with: pip install 'tortoise[backups]'"
                ) from e
            self._client = boto3.client(
                "s3",
                endpoint_url=self._endpoint,
                aws_access_key_id=self._ak,
                aws_secret_access_key=self._sk,
                region_name="auto",
                # #13097: pinned explicitly — see `_STORAGE_MAX_POOL_CONNECTIONS`.
                config=_s3_client_config(),
            )
        return self._client

    def upload(self, key: str, data: bytes, content_type: str | None = None) -> None:
        kwargs = {"ContentType": content_type} if content_type else {}
        # #15356 review round 9 P2: the CLIENT is resolved OUTSIDE the guarded
        # region. `_s3()`'s own failures are CURATED ("boto3 not installed —
        # install with: pip install 'tortoise[backups]'"), and that sentence is
        # a self-hoster's only remedy — wrapping it as `StorageUnavailable`
        # would genericise it at the tenant-facing route. A genuine transport
        # fault still lands in the `except` below and becomes the FOREIGN type.
        s3 = self._s3()
        try:
            s3.put_object(Bucket=self._bucket, Key=key, Body=data, **kwargs)
        except Exception as e:
            raise StorageUnavailable(f"R2 upload failed for {key}: {e}") from e

    def upload_file(self, key: str, path: str | os.PathLike[str],
                    content_type: str | None = None) -> None:
        """Stream a file to R2 with multipart transfer — bounded RAM (#16225)."""
        s3 = self._s3()
        extra = {"ContentType": content_type} if content_type else None
        try:
            kwargs = {"ExtraArgs": extra} if extra else {}
            s3.upload_file(os.fspath(path), self._bucket, key, **kwargs)
        except Exception as e:
            raise StorageUnavailable(f"R2 upload failed for {key}: {e}") from e

    def download_to_file(self, key: str, path: str | os.PathLike[str]) -> None:
        """Stream an R2 object to a file in bounded chunks (#16225)."""
        s3 = self._s3()
        try:
            resp = s3.get_object(Bucket=self._bucket, Key=key)
            body = resp["Body"]
            try:
                with open(path, "wb") as fh:
                    while True:
                        chunk = body.read(1024 * 1024)
                        if not chunk:
                            break
                        fh.write(chunk)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
        except Exception as e:
            if _is_no_such_key_error(e):
                raise KeyError(key) from e
            raise StorageUnavailable(f"R2 download failed for {key}: {e}") from e

    def create_if_not_exists(self, key: str, data: bytes) -> bool:
        """Create ``key`` ONLY if it does not exist (S3 ``IfNoneMatch='*'``).

        Returns True on create, False if the object already exists. This is the
        dedup linearization point for the alert store — the R2 object is the
        authority, so a simultaneous creator/adopter race resolves here.

        Fallback (HEAD-check) applies if the store rejects conditional writes:
        the dedup authority must never silently degrade to unconditional puts.
        """
        s3 = self._s3()  # curated config errors escape unwrapped (#15356 r9)
        try:
            s3.put_object(
                Bucket=self._bucket, Key=key, Body=data, IfNoneMatch="*"
            )
            return True
        except Exception as e:
            # 412 PreconditionFailed — the object already exists (the expected
            # race outcome). boto3 surfaces it as a ClientError.
            try:
                from botocore.exceptions import ClientError

                if isinstance(e, ClientError) and str(e.response.get("Error", {}).get("Code", "")) in (
                    "PreconditionFailed",
                    "ConditionalRequestConflict",
                    "412",
                ):
                    return False
            except ImportError:
                pass
            # Fallback (HEAD-check) for any client that rejected the
            # conditional write — boto3 412s are handled above; other clients
            # (and the review P3 guard) fall through to a HEAD that confirms
            # existence. An ambiguous HEAD (object missing, read failed) must
            # RAISE — a blind-put would weaken the dedup linearization point.
            try:
                s3.head_object(Bucket=self._bucket, Key=key)
                return False  # exists → not created
            except Exception:
                pass
            raise StorageUnavailable(
                f"R2 create_if_not_exists could not confirm absence for {key}: {e}"
            ) from e

    def download(self, key: str) -> bytes:
        s3 = self._s3()  # curated config errors escape unwrapped (#15356 r9)
        try:
            resp = s3.get_object(Bucket=self._bucket, Key=key)
            return resp["Body"].read()
        except Exception as e:
            # Normalize missing-object to KeyError so the pipeline's clean
            # "Backup object not found" ValueError is uniform across stores.
            if _is_no_such_key_error(e):
                raise KeyError(key) from e
            raise StorageUnavailable(f"R2 download failed for {key}: {e}") from e

    def list(self, prefix: str) -> list[str]:
        s3 = self._s3()  # curated config errors escape unwrapped (#15356 r9)
        try:
            keys: list[str] = []
            paginator = s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
                for obj in page.get("Contents", []):
                    keys.append(obj["Key"])
            return keys
        except Exception as e:
            raise StorageUnavailable(f"R2 list failed for {prefix}: {e}") from e

    def head_bucket(self) -> None:
        """Bucket-scoped HEAD — the reachability tier's own probe (#8422).

        Deliberately NOT the account-level ``list_buckets``: R2's S3 API does
        not reliably support it from an object-scoped access key (the same
        reason the DR driver uses ``aws s3api head-bucket``,
        ``.github/scripts/registry-cron.sh``). Bucket-scoped means the call is
        answered by the bucket endpoint before any PREFIX or KEY is consulted,
        so it is the reachability question and not the listing one.

        Raises (never returns a bool) so a caller cannot mistake a failure for
        a verdict: ``backup_watcher`` treats "returned" as the only positive
        evidence and files the unlistable tier on it.
        """
        s3 = self._s3()  # curated config errors escape unwrapped (#15356 r9)
        try:
            s3.head_bucket(Bucket=self._bucket)
        except Exception as e:
            raise StorageUnavailable(
                f"R2 head_bucket failed for {self._bucket}: {e}") from e

    def delete(self, key: str) -> None:
        s3 = self._s3()  # curated config errors escape unwrapped (#15356 r9)
        try:
            s3.delete_object(Bucket=self._bucket, Key=key)
        except Exception as e:
            raise StorageUnavailable(f"R2 delete failed for {key}: {e}") from e


class MemoryStorage:
    """In-memory BackupStorage — tests / dry-runs."""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    def upload(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self._objects[key] = data

    def download(self, key: str) -> bytes:
        if key not in self._objects:
            raise KeyError(f"object not found: {key}")
        return self._objects[key]

    def upload_file(self, key: str, path: str | os.PathLike[str],
                    content_type: str | None = None) -> None:
        with open(path, "rb") as fh:
            self.upload(key, fh.read(), content_type)

    def download_to_file(self, key: str, path: str | os.PathLike[str]) -> None:
        with open(path, "wb") as fh:
            fh.write(self.download(key))

    def list(self, prefix: str) -> list[str]:
        return sorted(k for k in self._objects if k.startswith(prefix))

    def delete(self, key: str) -> None:
        self._objects.pop(key, None)

    def create_if_not_exists(self, key: str, data: bytes) -> bool:
        if key in self._objects:
            return False
        self._objects[key] = data
        return True

    def head_bucket(self) -> None:
        """Trivially reachable — an in-memory store has no substrate to answer.

        Present so a test double is a full ``BackupStorage``: a watcher test that
        breaks ``list()`` on a ``MemoryStorage`` subclass is simulating the
        LISTING tier, which is exactly the distinction #8422 is about. A double
        that wants to simulate unreachability overrides this to raise.
        """


# ── #2319 bucket-lock immutability + second-region mirror ────────────────────
# R2 bucket locks are prefix-scoped retention RULES (Cloudflare dashboard /
# Wrangler / REST API) — NOT S3 Object Lock: R2's S3 layer does not implement
# GetBucketVersioning / GetObjectLockConfiguration / PutObjectLockConfiguration,
# so lock state can only be READ via the Cloudflare REST API with an
# account-scoped API token (CF_API_TOKEN), never via boto3. When no token is
# configured the verification reports "unverifiable" and the ops runbook
# (docs/ops/registry-backup-dr.md §#2319) is the verification path.
#
# Prune compatibility: R2 locks block DELETE (and overwrite) inside the
# window, so the prune (which deletes day-bucket losers from ~25h old) must
# tolerate locked objects — skip + log + retry on a later run — never abort
# the pool (#2319; the #2304 purge path was already best-effort per object).
_LOCK_PREFIX = "backups/"  # verified prefix; record-backups/ is locked too (#9746), ops/* and quarantine/* never
_LOCK_CF_API = "https://api.cloudflare.com/client/v4"
_LOCK_READ_TIMEOUT_S = 6.0


class LockVerificationError(RuntimeError):
    """The live bucket-lock configuration could not be read (HTTP/transport
    failure, missing CF_API_TOKEN, or an unexpected payload). Callers surface
    it as "unverifiable" + point at the runbook — a lock read failure must
    never block the backup pipeline itself."""


def _is_locked_delete_error(e: Exception) -> bool:
    """Best-effort classification of a delete failure caused by an R2
    bucket-lock retention rule. R2 reports code 10069
    (ObjectLockedByBucketPolicy) and a 403 AccessDenied over the S3 seam.
    Loose string matching is intentional — it only decorates the prune log;
    prune tolerates ALL delete failures identically."""
    msg = str(e).lower()
    markers = (
        "accessdenied", "access denied", "10069",
        "objectlockedbybucketpolicy", "bucket lock", "locked by",
    )
    return any(m in msg for m in markers)


#: The ONLY archive key prefixes. ``backups/`` is the live pool; ``quarantine/``
#: holds suspect non-empty snapshots that tripped DATA_LOSS_CANDIDATE so they
#: are preserved for recovery but never listed as restore points or targeted by
#: retention (it has its OWN bounded prune). Both are validated at every entry
#: point — an arbitrary prefix could escape the archive namespace.
_ARCHIVE_PREFIXES = ("backups", "quarantine")


def _validate_archive_prefix(prefix: str) -> str:
    """Strictly validate an archive prefix against the closed tuple."""
    if prefix not in _ARCHIVE_PREFIXES:
        raise ValueError(
            f"Invalid archive prefix {prefix!r} — must be one of "
            f"{', '.join(_ARCHIVE_PREFIXES)}")
    return prefix


def _delete_backup_objects(storage, backup_id: str, *,
                           prefix: str = "backups") -> bool:
    """Best-effort delete of a backup's ENTIRE object set (#5062).

    Iterates :data:`BACKUP_OBJECT_SUFFIXES` — the ONE home for the object set —
    so a rollback or prune can never leave an orphan ``ledger.json`` that a later
    sweep could read as coverage. ``prefix`` scopes the delete to the live
    ``backups/`` pool or the ``quarantine/`` pool (validated).

    Order is MANIFEST LAST. ``prune_backups`` enumerates the pool by
    ``manifest.json`` alone, so deleting the manifest before an object whose
    delete then failed would make that object unreachable forever: the archive
    is no longer listed, so nothing ever retries it. With the enumeration key
    deleted last, ANY partial delete leaves it behind, the next run re-lists the
    archive, and the already-deleted objects are no-op deletes — the delete
    converges on retry.

    Returns True when every object was deleted. A locked (or otherwise failed)
    delete is logged and returns False — never raises — so the prune keeps
    pruning the rest of the pool (#2319: bucket locks block deletion inside the
    window; the object is retried on a later run once the retention expires).
    """
    _validate_archive_prefix(prefix)
    ok = True
    # The enumeration key is deleted LAST (#5062 review F3) — see the docstring.
    ordered = [s for s in BACKUP_OBJECT_SUFFIXES if s != MANIFEST_SUFFIX]
    ordered.append(MANIFEST_SUFFIX)
    for suffix in ordered:
        key = f"{prefix}/{backup_id}/{suffix}"
        if suffix == MANIFEST_SUFFIX and not ok:
            # An object a delete left behind must stay reachable: the manifest
            # is the ONLY enumeration key, so removing it now would orphan that
            # object from every later run. Leave the archive listed for the
            # retry (the already-deleted objects are no-op deletes then).
            logger.warning(
                "prune: keeping %s — %s still has objects to delete on a "
                "later run", key, backup_id,
            )
            continue
        try:
            storage.delete(key)
        except Exception as e:
            ok = False
            if _is_locked_delete_error(e):
                logger.warning(
                    "prune: %s is bucket-locked (retention window) — "
                    "skipping; retried once the lock expires: %s", key, e,
                )
            else:
                logger.warning("prune delete failed for %s: %s", key, e)
    return ok


def _lock_rules_url(account_id: str, bucket: str) -> str:
    return f"{_LOCK_CF_API}/accounts/{account_id}/r2/buckets/{bucket}/lock"


def _lock_rules_http_get(url: str, headers: dict, timeout: float):
    """GET ``url`` and return the parsed JSON payload. Module-level so tests
    can monkeypatch it (urllib is imported lazily — the lock verification path
    is optional and must not weigh on the core import)."""
    import json as _json
    import urllib.error as _urlerr
    import urllib.request as _urlreq

    req = _urlreq.Request(url, headers=headers)
    try:
        with _urlreq.urlopen(req, timeout=timeout) as resp:
            return _json.loads(resp.read().decode("utf-8"))
    except (_urlerr.HTTPError, _urlerr.URLError, TimeoutError,
            OSError, ValueError) as e:
        raise LockVerificationError(
            f"cannot read R2 bucket-lock rules: {e}") from e


def fetch_r2_bucket_lock_rules(
    account_id: str,
    token: str,
    bucket: str,
    *,
    timeout: float = _LOCK_READ_TIMEOUT_S,
) -> list[dict]:
    """Read the R2 bucket-lock rule configuration via the Cloudflare REST
    API (GET /accounts/{id}/r2/buckets/{bucket}/lock — the ONLY supported
    lock read; R2's S3 layer has no Object-Lock/versioning reads).

    Returns ``result.rules``. Raises LockVerificationError when
    unconfigured, on transport/HTTP failure, or on an unexpected payload.
    """
    if not (account_id and token and bucket):
        raise LockVerificationError(
            "lock verification unconfigured — set R2_ACCOUNT_ID + R2_BUCKET "
            "and an R2-scoped CF_API_TOKEN"
        )
    payload = _lock_rules_http_get(
        _lock_rules_url(account_id, bucket),
        {"Authorization": f"Bearer {token}",
         "Content-Type": "application/json"},
        timeout,
    )
    if not isinstance(payload, dict) or not payload.get("success"):
        # ⛔ NEVER ECHO CLOUDFLARE'S PAYLOAD (#15352). Its error text names the route it
        # failed on — `/accounts/<account_id>/r2/buckets/<bucket>/lock` — so raising with
        # it puts the account id and the bucket name into the exception string.
        #
        # MEASURED, not assumed: `security.redact_error` does NOT strip either one (the
        # route survives verbatim), so a downstream `redact_error` pass is not a control
        # for this shape at all. The bash driver's `redact()` DOES catch the 32-hex account
        # id and a 3+-segment path — but only incidentally, through its generic length rule
        # and its generic path rule, and a bare short bucket name survives it. An incidental
        # catch is not a guarantee, so the payload is removed HERE, where the guarantee can
        # be made, and the codes are kept because they are what a human triages on
        # (CF 7003 = "no route for that URI") and, being integers, they can carry no
        # tenant identity.
        #
        # ⛔ `isinstance(code, int)` is LOAD-BEARING, not tidiness: a `str(e.get("code"))`
        # over arbitrary JSON re-echoes the payload if the vendor ever puts the route in
        # `code` instead of `message` (measured: it reproduces the exact leak this raises
        # exists to remove). Off-schema values degrade to the "no error codes" arm;
        # `bool` is excluded explicitly because it is an `int` subclass, so `True` would
        # otherwise print as a code.
        codes = ""
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, list):
                codes = ",".join(
                    str(e["code"]) for e in errors
                    if isinstance(e, dict)
                    and isinstance(e.get("code"), int)
                    and not isinstance(e.get("code"), bool)
                )
        raise LockVerificationError(
            "Cloudflare API error"
            + (f" (code(s) {codes})" if codes else " (no error codes in the response)")
        )
    result = payload.get("result") or {}
    rules = result.get("rules") if isinstance(result, dict) else None
    if not isinstance(rules, list):
        raise LockVerificationError("unexpected bucket-lock rules payload shape")
    return rules


def _rule_retention_seconds(rule: dict) -> float | None:
    """Retention of ONE enabled rule in seconds: Age → maxAgeSeconds;
    Indefinite / Date (absolute deadline) → infinity (can only extend
    coverage). None when disabled or malformed."""
    if not isinstance(rule, dict) or rule.get("enabled") is False:
        return None
    cond = rule.get("condition")
    if not isinstance(cond, dict):
        return None
    ctype = str(cond.get("type") or "")
    if ctype == "Age":
        try:
            secs = float(cond["maxAgeSeconds"])
        except (KeyError, TypeError, ValueError):
            return None
        if secs != secs:  # NaN — a malformed rule must never lock/compare
            return None
        return secs
    if ctype in ("Indefinite", "Date"):
        return float("inf")
    return None


def effective_lock_seconds(rules, prefix: str = _LOCK_PREFIX) -> float | None:
    """Strictest retention (seconds) among enabled rules COVERING ``prefix``.
    A rule covers the prefix when the rule's ``prefix`` is a key-prefix of it
    (the empty rule prefix covers everything — the #2319 rule is scoped to
    ``backups/`` exactly so the frequently-rewritten ops/* objects are never
    locked). None when no enabled rule covers the prefix."""
    best: float | None = None
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        rp = str(rule.get("prefix") or "")
        if not prefix.startswith(rp):
            continue
        secs = _rule_retention_seconds(rule)
        if secs is None:
            continue
        best = secs if best is None else max(best, secs)
    return best


def verify_bucket_lock(
    rules,
    *,
    expected_days: int,
    prefix: str = _LOCK_PREFIX,
) -> dict:
    """Pure drift check: is the strictest retention covering ``prefix`` >=
    ``expected_days``? Returns the #2319 verification block with
    ``status``: "verified" | "drift" | "absent" (never raises — the caller
    maps LockVerificationError from the transport layer to "unverifiable").
    """
    eff = effective_lock_seconds(rules, prefix=prefix)
    base = {"prefix": prefix, "expected_days": expected_days}
    if eff is None:
        return {
            "status": "absent", **base,
            "detail": "no enabled bucket-lock rule covers the prefix",
        }
    if eff == float("inf"):
        return {
            "status": "verified", **base, "retention_days": None,
            "detail": "an indefinite/date bucket-lock rule covers the prefix",
        }
    retention_days = eff / 86400.0
    if retention_days + 1e-9 >= expected_days:
        return {
            "status": "verified", **base,
            "retention_days": round(retention_days, 3),
            "detail": "strictest retention meets the expected window",
        }
    return {
        "status": "drift", **base,
        "retention_days": round(retention_days, 3),
        "detail": (
            f"strictest retention {retention_days:.2f}d is below the "
            f"expected {expected_days}d window — backups under this prefix "
            "are NOT protected by the configured lock window"
        ),
    }


def _upload_dump(storage, key: str, path: Path) -> None:
    try:
        storage_upload_from_path(storage, key, path)
    except Exception:
        # The server may have persisted the object before the response was lost.
        with contextlib.suppress(Exception):
            storage.delete(key)
        raise


def _copy_dump(
    storage,
    target,
    src: str,
    dst: str,
    *,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dump.enc"
        storage_download_to_path(storage, src, path)
        with path.open("rb") as data:
            digest = hashlib.file_digest(data, "sha256").hexdigest()
        size = path.stat().st_size
        if (expected_sha256 is not None and digest != expected_sha256) or (
            expected_size is not None and size != expected_size
        ):
            raise ValueError(f"source dump mismatch for {src}")
        if expected_sha256 is None:
            storage_upload_from_path(target, dst, path)
        else:
            _upload_dump(target, dst, path)
        return size, digest


def mirror_backup(storage, mirror, backup_id: str) -> dict:
    """Copy one ACCEPTED backup from ``storage`` to the second-region ``mirror``
    store and read-back verify the ciphertext against the manifest sha256
    (#2319 geo decision c). Keys are preserved byte-for-byte so the mirror
    holds the same restore paths.

    #5062: the mirror carries the WHOLE backup object set — ``dump.enc`` +
    ``manifest.json`` and, when present, ``ledger.json`` (the per-object ledger
    is part of the artifact, so the mirror must not be a coverage-blind copy).
    A pre-ledger artifact simply has no ledger and still mirrors.

    Returns {"backup_id", "mirrored": [keys], "verified": true}. Raises
    RuntimeError on copy or verification failure — callers surface it as a
    per-graph mirror error; the PRIMARY backup is already durable and is
    never affected by a mirror failure (a later run mirrors the next archive).
    """
    dump_key = f"backups/{backup_id}/dump.enc"
    manifest_key = f"backups/{backup_id}/manifest.json"
    ledger_key = f"backups/{backup_id}/{LEDGER_SUFFIX}"
    manifest_raw = storage.download(manifest_key)
    try:
        sha = str((json.loads(manifest_raw) or {}).get("sha256") or "")
    except ValueError:
        sha = ""
    _copy_dump(storage, mirror, dump_key, dump_key)
    mirror.upload(manifest_key, manifest_raw, content_type="application/json")
    mirrored = [dump_key, manifest_key]
    try:
        ledger_raw = storage.download(ledger_key)
    except KeyError:
        ledger_raw = None  # pre-#5062 artifact — no ledger to mirror
    if ledger_raw is not None:
        mirror.upload(ledger_key, ledger_raw, content_type="application/json")
        if mirror.download(ledger_key) != ledger_raw:
            raise RuntimeError(
                f"mirror verification failed for {backup_id}: mirrored "
                f"{LEDGER_SUFFIX} differs from the primary"
            )
        mirrored.append(ledger_key)
    if not sha:
        raise RuntimeError(
            f"mirror verify impossible for {backup_id}: manifest sha256 missing"
        )
    if object_digest(mirror, dump_key)[1] != sha:
        raise RuntimeError(
            f"mirror verification failed for {backup_id}: mirrored dump.enc "
            "sha256 mismatch"
        )
    return {
        "backup_id": backup_id,
        "mirrored": mirrored,
        "verified": True,
    }



# ── pipeline ─────────────────────────────────────────────────────────────────


def _validate_org_id(org_id: str) -> None:
    """Org ids flow into object keys + prefix isolation — reject path-injection."""
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", org_id):
        raise ValueError(f"Invalid org_id {org_id!r} — must be [A-Za-z0-9_-]")


def _validate_graph_id(graph_id: str) -> None:
    """#2313: graph ids flow into object keys (the graph key segment) —
    reject path-injection with the same charset as org ids."""
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", graph_id):
        raise ValueError(f"Invalid graph_id {graph_id!r} — must be [A-Za-z0-9_-]")


# ── #669 backup seam (plan Task 5, P1-3) ────────────────────────────────────
# The backup pipeline talks to the control plane through ONE seam (an adapter
# exposing ``query()``): pre-#669 the FalkorDB registry graph handle (Cypher
# dialect), post-#669 the Supabase control plane (PostgREST dialect —
# ``SupabaseControlPlane`` or a fake mirroring its interface). The dialect is
# auto-detected so the registry path keeps working for selfhost while hosted
# passes the Supabase source through the same seam.


def _is_supabase_source(source) -> bool:
    """Dialect check for the backup seam.

    The registry source is a FalkorDB graph handle whose ``query(cypher)``
    returns a result-set object; the Supabase source exposes
    ``query(table, ...)`` returning row dicts. Both name their method
    ``query`` — the first positional parameter name is the discriminator
    (``q`` for FalkorDB, ``table`` for PostgREST). An un-inspectable query
    (or a ``*args`` stub) is treated as the registry dialect — the failure
    path is unchanged for every existing test stub.
    """
    try:
        import inspect
        first = next(iter(inspect.signature(source.query).parameters.values()))
    except Exception:  # noqa: BLE001, RUF100
        return False
    return first.name == "table"


def source_dialect(source) -> str:
    """#2823: the seam dialect actually resolved for this run.

    ``"supabase"`` (PostgREST control plane) or ``"registry"`` (FalkorDB
    ``registry_control_plane`` handle). Recorded on every sweep roll-up so
    ``/v1/internal/backups/status`` answers *"which control plane did the sweep
    enumerate?"* — the question that took 31 days to answer for #2823, because
    a wrong-dialect read is indistinguishable from an empty deployment in the
    run result.
    """
    return "supabase" if _is_supabase_source(source) else "registry"


def _compose_backup_id(org_id: str, backup_id_ts: str,
                        graph_id: str | None = None) -> str:
    """#2313: the UNPREFIXED composite backup id stored in manifests.

    Legacy shape (graph_id None — org-era callers, pre-#2313 artifacts):
    ``{org_id}/{ts}_{rnd}`` — byte-identical to the historical manifest
    contract. Per-graph shape: ``{org_id}/{graph_id}/{ts}_{rnd}``. Object
    keys are ``backups/`` + this id (every consumer prefixes it itself).
    """
    seg = f"{graph_id}/" if graph_id is not None else ""
    return f"{org_id}/{seg}{backup_id_ts}"


def _parse_backup_key(key: str, *,
                      prefix: str = "backups") -> tuple[str, str | None, str]:
    """#2313: parse a backup object key into (org_id, graph_id, id_ts).

    Accepts both shapes under ``prefix`` (``backups`` or ``quarantine``):
    ``{prefix}/{org}/{ts}_{rnd}/{file}`` (legacy, graph_id None) and
    ``{prefix}/{org}/{graph}/{ts}_{rnd}/{file}`` (per-graph). ``id_ts`` is the
    ``{ts}_{rnd}`` token — feed it to ``_compose_backup_id`` to rebuild the
    manifest ``backup_id``. Raises ValueError on a malformed key.
    """
    _validate_archive_prefix(prefix)
    parts = key.split("/")
    if len(parts) == 4 and parts[0] == prefix:
        return parts[1], None, parts[2]
    if len(parts) == 5 and parts[0] == prefix:
        return parts[1], parts[2], parts[3]
    raise ValueError(f"malformed backup key {key!r}")


def _stamp_backup_latest(source, org_id: str, ts: str) -> None:
    """Seam: stamp ``backup_latest_at`` on the org's control-plane row.

    Registry mode: SET on the Org graph node. Supabase mode: PATCH the
    ``teams`` row (the ``id`` filter pins the exact org). Raises on failure
    — the callers (create_backup/restore_backup) keep the best-effort
    contract (#669 P3: a control-plane blip must not fail an
    otherwise-durable backup).
    """
    if _is_supabase_source(source):
        source.query(
            "organizations", method="PATCH", filters=[("id", "eq", org_id)],
            json_body={"backup_latest_at": ts},
        )
    else:
        source.query(
            "MATCH (t:Team {id:$id}) SET t.backup_latest_at = $ts",
            params={"id": org_id, "ts": ts},
        )


def _stamp_backup_restored(source, org_id: str, ts: str | None = None) -> None:
    """Seam: stamp ``backup_restored_at`` on the org's control-plane row.

    Same dialect split as ``_stamp_backup_latest``. Drills never reach it
    (restore_backup's ``drill`` flag skips the end-stamp entirely).
    """
    ts = ts or datetime.now(timezone.utc).isoformat()  # noqa: UP017
    if _is_supabase_source(source):
        source.query(
            "organizations", method="PATCH", filters=[("id", "eq", org_id)],
            json_body={"backup_restored_at": ts},
        )
    else:
        source.query(
            "MATCH (t:Team {id:$id}) SET t.backup_restored_at = $ts",
            params={"id": org_id, "ts": ts},
        )


def _stage_graph(g, graph_name, directory: Path, key, max_bytes: int) -> tuple[dict, dict]:
    """Write one logical JSON document, then seal it before any upload."""
    _check_space(directory)
    archive = directory / "graph.gz"
    with (
        contextlib.closing(sqlite3.connect(directory / "index")) as index,
        archive.open("wb") as raw,
    ):
        raw.write(_GRAPH_GZIP)
        with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=1) as out:

            def write(data: bytes) -> None:
                if max_bytes and out.tell() + len(data) > max_bytes:
                    raise BackupSizeExceeded("graph backup exceeds configured JSON byte budget")
                out.write(data)

            write(b'{"nodes":[')
            first = True
            writing_edges = False

            def emit(row):
                nonlocal first
                if not first:
                    write(b",")
                write(json.dumps(row, separators=(",", ":")).encode())
                first = False

            def start_edges():
                nonlocal first, writing_edges
                if not writing_edges:
                    write(b'],"edges":[')
                    first = writing_edges = True

            def emit_edge(row):
                start_edges()
                emit(row)

            meta = _read_graph(g, graph_name, index, emit, emit_edge, directory=directory)
            start_edges()
            write(b"]," + json.dumps(meta).encode()[1:])

    (directory / "index").unlink()
    size = archive.stat().st_size
    chunks = (size + _BACKUP_CHUNK_SIZE - 1) // _BACKUP_CHUNK_SIZE
    expected_size = size + _STREAM_HEADER_LEN + 16 * chunks
    _check_space(directory, expected_size)
    facts = encrypt_backup_file(
        archive, directory / "dump.enc", key=key, chunk_size=_BACKUP_CHUNK_SIZE
    )
    if facts["bytes"] != expected_size or (directory / "dump.enc").stat().st_size != expected_size:
        raise BackupSizeExceeded("incomplete staged graph backup")
    return meta, facts


def create_backup(
    proj,
    registry,
    storage: BackupStorage,
    *,
    org_id: str,
    graph_name: str | None = None,
    graph_id: str | None = None,
    key: bytes | None = None,
    prefix: str = "backups",
    max_bytes: int = 0,
) -> dict:
    """Dump → encrypt → upload an org graph backup; stamp registry metadata.

    ``proj``: FalkorProjection bound to the org graph.
    ``registry``: Graph handle of the control_plane registry (Org node lives there).
    ``graph_id`` (#2313): when set, the artifact is keyed under the graph
    segment (``backups/{org}/{graph}/{ts}/…``) and the manifest records it;
    None keeps the legacy org-level key shape byte-for-byte (pre-#2313
    callers and artifacts unchanged).
    Returns the plaintext manifest (also stored in R2 for listing).
    """
    _validate_org_id(org_id)
    if graph_id is not None:
        _validate_graph_id(graph_id)
    _validate_archive_prefix(prefix)
    graph_name = graph_name or getattr(getattr(proj, "g", None), "name", f"org_{org_id}")
    ts = datetime.now(timezone.utc)  # noqa: UP017
    # Millisecond + random suffix — two backups for the same org within one
    # millisecond must not collide on the same object key (silent overwrite).
    backup_id_ts = (
        f"{ts.strftime('%Y%m%dT%H%M%S')}{ts.microsecond // 1000:03d}Z_{secrets.token_hex(4)}"
    )
    backup_id = _compose_backup_id(org_id, backup_id_ts, graph_id=graph_id)
    dump_key = f"{prefix}/{backup_id}/{BACKUP_OBJECT_SUFFIXES[0]}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            dump, facts = _stage_graph(proj.g, graph_name, directory, key, max_bytes)
            _upload_dump(storage, dump_key, directory / "dump.enc")
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            raise BackupSizeExceeded("graph backup index exhausted temporary disk") from exc
        raise
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise BackupSizeExceeded("graph backup exhausted temporary disk") from exc
        raise
    manifest = {
        "backup_id": backup_id,
        "org_id": org_id,
        "graph_name": graph_name,
        "created_at": dump["dumped_at"],
        # #3895: node_count and edge_count are counted over the SAME node set
        # (every exported edge has both endpoints in the exported node list) —
        # the manifest is plaintext and readable without the backup key, so an
        # operator can trust the pair and audit the exclusions directly.
        "node_count": dump["node_count"],
        "edge_count": dump["edge_count"],
        "excluded_node_count": dump.get("excluded_node_count", 0),
        # #3895: the writer revision, so a reader can tell a legacy (rev 1)
        # artifact — the only kind eligible for salvage — from a rev-2 one,
        # whose writer cannot emit a dangling edge (a dangling edge there is
        # corruption).
        "dump_revision": dump.get("dump_revision", 1),
        "skipped_edge_count": dump.get("skipped_edge_count", 0),
        "unresolved_edge_count": dump.get("unresolved_edge_count", 0),
        "sha256": facts["sha256"],
        "format": DUMP_FORMAT,
    }
    if graph_id is not None:
        manifest["graph_id"] = graph_id
    manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
    manifest_key = f"{prefix}/{backup_id}/manifest.json"
    ledger_key = f"{prefix}/{backup_id}/{LEDGER_SUFFIX}"

    try:
        storage.upload(manifest_key, manifest_bytes, content_type="application/json")
    except Exception:
        # Partial-upload orphan: the blob is already durable but has no manifest
        # (never listed, never pruned, unrestorable). Roll the WHOLE object set
        # back — the ledger suffix included (#5062) — so a failed backup leaves
        # no object a later sweep could read as coverage.
        _delete_backup_objects(storage, backup_id, prefix=prefix)
        raise

    # ── #5062: the per-object ledger, then the READ-BACK. Coverage is the
    # destination's answer, never the writer's counters. `source_*` are the
    # store's own aggregate counts (cap-immune, #4515); `dump_*` are the
    # artifact's — recorded side by side so the read-back can prove the artifact
    # is not SHORT of the store.
    written_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    ledger = build_ledger(
        backup_id=backup_id,
        org_id=org_id,
        graph_name=graph_name,
        self_key=ledger_key,
        created_at=dump["dumped_at"],
        written_at=written_at,
        objects=[
            LedgerObject(
                key=dump_key,
                bytes=facts["bytes"],
                sha256=facts["sha256"],
                written_at=written_at,
            ),
            LedgerObject(
                key=manifest_key,
                bytes=len(manifest_bytes),
                sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                written_at=written_at,
            ),
        ],
        source_node_count=dump.get("source_node_count"),
        source_edge_count=dump.get("source_edge_count"),
        dump_node_count=dump["node_count"],
        dump_edge_count=dump["edge_count"],
        read_edge_count=dump.get("read_edge_count"),
    )
    try:
        storage.upload(
            ledger_key, serialize_ledger(ledger), content_type="application/json"
        )
    except Exception:
        # A backup whose ledger never landed has NO read-back coverage — the
        # exact self-reported trap this ledger exists to close. Roll the whole
        # object set back rather than leave a restorable artifact with no proof.
        _delete_backup_objects(storage, backup_id, prefix=prefix)
        raise
    try:
        coverage = verify_ledger(storage, ledger)
    except Exception as e:
        _delete_backup_objects(storage, backup_id, prefix=prefix)
        # #15356: this class carries a curated message and is NOT relayed — the
        # tenant-facing `backups_create` handler has a dedicated
        # `except BackupVerificationError` arm that genericises it behind an
        # `err_` reference (the ledger's coverage text names object keys, so it
        # is carved out of that handler's relay). The foreign text is kept out
        # of the MESSAGE anyway, as defence in depth: the text that IS logged
        # (with `exc_info=True`, and via `from e`) never needs to be in a
        # message an arm could later be reordered to relay.
        raise BackupVerificationError(
            f"backup {backup_id}: read-back verification could not complete "
            "— refusing to report a backup whose coverage was never read back"
        ) from e
    if not coverage.ok:
        _delete_backup_objects(storage, backup_id, prefix=prefix)
        raise BackupVerificationError(
            f"backup {backup_id}: destination contradicts the ledger — "
            f"{coverage.summary()}. Uploaded objects rolled back."
        )
    try:
        _stamp_backup_latest(registry, org_id, dump["dumped_at"])
    except Exception as e:  # backup already durable; the stamp is best-effort (#669 P3)
        logger.warning("backup uploaded but stamp failed for %s: %s", org_id, e)
    # Returned to the caller, never written into the uploaded manifest (whose
    # bytes the ledger already hashed): the read-back proof travels with the run.
    manifest["coverage"] = coverage.as_dict()
    return manifest


# #13097: how many manifest GETs `list_backups` keeps in flight. The listing is
# O(backups) round trips — ONE `download` per manifest — so serial collection is
# what pushed `GET /v1/backups` into the 60 s edge deadline (a 504 that a caller
# cannot tell from "storage down" or "no backups exist"). Measured arithmetic in
# the issue: ~35 manifests/graph under the default retention, org-wide listing
# ≈ 420 sequential GETs at 100-150 ms ≈ 42-63 s.
#
# ⛔ 8, and the number is COUPLED to the S3 client's connection pool, not chosen
# for roundness. An in-flight count above the pool size makes urllib3 close and
# discard the overflow connection on every wave — each dropped connection re-pays
# TCP+TLS, i.e. the exact latency this fixes, plus a "Connection pool is full"
# warning per dropped connection. Staying under the pool keeps every GET of THIS
# invocation on a reused connection.
#
# The pool is therefore pinned EXPLICITLY (`_STORAGE_MAX_POOL_CONNECTIONS`,
# passed to the client as `config=_s3_client_config()`), not inherited from
# botocore's default of 10. Two reasons, and the second is why this is not a
# constant-to-constant comparison:
#   1. that budget is shared, not per call: `_backup_storage()` caches ONE
#      `R2Storage` with ONE client, so concurrent listings and the sweep's writes
#      draw on the same pool — two simultaneous `/v1/backups` requests would
#      saturate a 10-connection default between them;
#   2. a test that compares this constant to a HAND-WRITTEN copy of the library
#      default cannot fail when the real ceiling moves (a botocore change, or a
#      future `Config(...)` added to `_s3()`), so it would report a coupling it
#      does not measure. `test_the_manifest_concurrency_bound_stays_under_the_
#      client_pool` asserts the number the CLIENT IS BUILT WITH instead.
#
# The per-invocation bound stays per invocation on purpose: a process-wide
# semaphore would let one slow listing starve a peer request.
_LIST_MANIFEST_MAX_INFLIGHT = 8

# The connection budget the storage client is BUILT with. Must stay at or above
# `_LIST_MANIFEST_MAX_INFLIGHT` (pinned by the test named above); the headroom
# covers concurrent listings plus the sweep's writes sharing one cached client.
_STORAGE_MAX_POOL_CONNECTIONS = 32


def _s3_client_config():
    """The botocore config every storage client is built with.

    `max_pool_connections` is pinned here rather than left to the library
    default, so the ceiling the manifest pool is coupled to is a property of
    THIS code and is measurable from it. One definition: the client construction
    below and the coupling test both read it.
    """
    from botocore.config import Config

    return Config(max_pool_connections=_STORAGE_MAX_POOL_CONNECTIONS)


def list_backups(storage: BackupStorage, org_id: str,
                 graph_id: str | None = None, *,
                 prefix: str = "backups") -> list[dict]:
    """Return manifests for an org's backups, newest first.

    ``graph_id`` (#2313): when set, lists only that graph's backups (the
    graph key-segment prefix). When None, lists the whole org pool — both
    legacy flat artifacts and per-graph nested ones (manifest-based listing
    carries graph_name/graph_id, so org-wide consumers keep working).

    #13097: the per-manifest GETs run through a BOUNDED pool. Two properties are
    load-bearing and must survive any future edit here:

    * **The result is complete or it raises.** A partial list would read as "this
      org has fewer restore points" — or as none — during the one procedure that
      depends on it, so a storage failure still propagates rather than being
      collected as an empty/short answer (see the comment in ``_fetch``).
    * **Only the unreadable/vanished class is skipped** — a corrupt manifest and a
      concurrently-pruned object are ordinary states of a live bucket, not an
      outage, and on the SUCCESS path they are logged (`logger.warning`) exactly
      as before. On the FAILURE path `Executor.map` SUBMITS every key up front and
      CANCELS only what is still QUEUED, and that cancel fires only once the
      in-INPUT-order iterator reaches the failing key — so keys a freed worker had
      already picked up still run. Measured over 40 keys, non-failing keys 10 ms,
      the FIRST key in `storage.list()` order failing with `PermissionError`
      (`_LIST_MANIFEST_MAX_INFLIGHT` forced to the column value):

      | first-key delay | w=2 | w=4 | w=8 | w=16 |
      |---|---|---|---|---|
      | 0 ms | 2–3 | 5 | 9 | 17 |
      | 50 ms | 7 | 17 | 37 | 40 |

      Read cells, not a rule — this paragraph has now outlived three prose
      summaries of this table, and each summary was false in a different
      direction, so the cells are the statement. Two facts about the table itself:
      the 0 ms / w=2 cell is a RACE (both 2 and 3 observed across runs), and the
      50 ms row moves 7 → 17 → 37 → 40 with `w` alone, so a number quoted from it
      means nothing without its column. Measured separately: a backend that stalls
      every request (all keys 500 ms, w=8) issues 9 of 40 downloads — it does not
      drain. `map`'s `with` block then
      waits for the in-flight batch before the exception reaches the caller, so a
      decisive failure can arrive up to one download CALL later than the serial
      loop, which never started the keys after the failing one. ⚠️ That call is not
      one timeout: `_s3()` passes neither a timeout nor a retry config, so botocore's
      own defaults apply (60 s connect / 60 s read, cited at `hosted_api.py`'s #3820
      note) and its default retries are wrapped INSIDE a single `get_object`, so the
      worst case is a multiple of one timeout, not one. That wait is
      deliberate: returning while workers still hold connections would move the
      load onto a request that has already failed.
      ⛔ Do NOT replace this table with a conclusion. Three attempts were wrong and
      are recorded here so they are not re-invented: "keys already submitted still
      run" (they are cancelled); "at most `_LIST_MANIFEST_MAX_INFLIGHT` still runs"
      (it quoted a 9 against a bound of 8); "depends on the delay, NOT on the
      worker count" (the drain rate IS the worker count). Any replacement must
      carry its own measurement.
    """
    _validate_org_id(org_id)
    if graph_id is not None:
        _validate_graph_id(graph_id)
    _validate_archive_prefix(prefix)
    listing_prefix = (
        f"{prefix}/{org_id}/{graph_id}/" if graph_id is not None
        else f"{prefix}/{org_id}/")
    keys = [k for k in storage.list(listing_prefix)
            if k.endswith("/manifest.json")]

    def _fetch(key: str) -> dict | None:
        """One manifest, or None when it is the skipped (unreadable) class.

        Storage/network failures (AccessDenied, timeouts) are deliberately NOT
        caught: a partial outage must not masquerade as "no backups exist"
        during disaster recovery. KeyError (concurrently pruned object) and the
        decode errors are the same unreadable-manifest class and are skipped.

        The SHAPE check is part of that same rule, not a second one: `None` is
        this function's "skip" sentinel, so a manifest body of JSON `null`
        (which is a legal `json.loads` result) must take the documented skip path
        explicitly — otherwise it would be silently dropped by the sentinel, while
        a non-dict body such as `[1,2]` would instead reach the sort and raise
        `AttributeError`. One rule for malformed manifests, whichever shape.
        """
        try:
            manifest = json.loads(storage.download(key))
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError, KeyError) as e:
            logger.warning("unreadable/vanished backup manifest %s: %s", key, e)
            return None
        if not isinstance(manifest, dict):
            logger.warning(
                "backup manifest %s is not an object (%s) — skipped",
                key, type(manifest).__name__)
            return None
        return manifest

    if not keys:
        return []
    if len(keys) == 1:
        # One GET: a pool would cost more than the download it wraps.
        loaded: list[dict | None] = [_fetch(keys[0])]
    else:
        workers = min(_LIST_MANIFEST_MAX_INFLIGHT, len(keys))
        # ⛔ `map` (not `as_completed`): it yields in INPUT order, so which
        # exception surfaces first — and therefore which error a caller sees — is
        # identical to the serial loop this replaced. `as_completed` would make
        # the reported failure depend on network timing.
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="list-backups") as pool:
            loaded = list(pool.map(_fetch, keys))
    out = [m for m in loaded if m is not None]
    out.sort(key=lambda m: str(m.get("created_at", "")), reverse=True)
    return out


def _audit_copied_boolean_indexes(
    g,
    *,
    graph_name: str,
    stage: str,
    raise_on_failure: bool = True,
) -> bool:
    """#3154: verify + repair boolean predicates after a ``GRAPH.COPY``.

    FalkorDB's ``GRAPH.COPY`` can copy a boolean RANGE index on
    ``Point.is_operator`` without its ``false`` posting entries — observed on
    docker FalkorDB 4.20.4 when the source's index set carries the boolean
    index in its SDK-created position (a composite-ONLY source copies
    healthy). The destination's index then has no entry for ``false``, so
    ``n.is_operator = false`` matches ZERO rows on such a copy while
    ``NOT n.is_operator`` and ``n.is_operator = true`` stay correct and
    ``typeof(n.is_operator)`` still reports Boolean (the DATA is intact — the
    index is corrupt). The restore/import swap (``temp → live``) and the
    pre-restore safety copy are both GRAPH.COPYs, so an un-audited copy
    can silently degrade EP anchor selection, the calibration gate and dedup on
    the restored graph.

    The repair is PRESENCE-based, never count-based: a copy destination can
    hold a poisoned boolean index while the counts happen to agree — a graph
    with no ``false`` rows at copy time hides the lost postings, and the
    NEXT non-operator write then reads 0 (verified: 5 ``true`` nodes + a
    boolean index copied, then one ``false`` node created → `= false` 0 vs
    `NOT` 1). Any boolean index found is therefore dropped, and the DROP
    succeeding is itself the presence signal (an absent index raises "no
    such index" in O(1)).

    A boolean index is DETECTED BY PRESENCE (`CALL db.indexes()`), not by
    comparing two predicate counts: those counts come from separate
    non-atomic queries, so a concurrent non-operator write landing between
    them is indistinguishable from corruption (measured: 35/40 false
    "corruption" raises on a graph with NO index while a writer ran). The
    count probe is retained for diagnostics only and gates nothing.

    Dropping is the only repair. A copy destination that carries an index set
    rebuilds the boolean index CORRUPT: after ``DROP INDEX``, a fresh
    ``CREATE INDEX`` on ``is_operator`` still reads 0 for `= false` (measured
    on docker FalkorDB 4.20.4 — the single index, the ``(is_operator,
    lastDreamedAt)`` composite, and a copy of an already-sanitized source all
    reproduce it). A graph built from scratch with no indexes is healthy,
    which is why the logical-dump restore path is safe today. This mirrors
    #522's embedded policy: the full label scan for `= false` is correct, and
    ``_ensure_indexes`` no longer creates the index on any backend.

    Returns ``True`` when a boolean index was present and dropped. Raises
    ``RuntimeError`` when the predicates are still inconsistent after the
    drop — a caller must not report a successful copy that silently degrades
    belief state. Never raises when ``raise_on_failure`` is False.
    """
    def _index_has_is_operator() -> bool:
        """Is there a ``:Point`` index whose field list includes
        ``is_operator``?  PRESENCE, read from the index catalogue — not a
        predicate count.

        Matched by EXACT field name, never by substring: ``row[1]`` is the
        list of indexed field names, and ``"is_operator" in str(row[1])``
        would also match an unrelated property such as ``is_operator_flag``.
        That false positive is never cleared by the drop (which only targets
        the two known boolean-index forms), so the re-check would report
        "still present" and raise — the same post-swap user-visible failure
        as the count race this function replaced (#3154 review P2).

        #3441: the match itself is the ONE shared definition
        (``tortoise.index_catalogue``), imported here instead of restated, so
        this site and ``projection._ensure_indexes``' embedded repair sweep
        cannot drift apart — restating it is how the repair sweep kept the
        substring form after this site was fixed.
        """
        return index_catalogue_has_field(
            g.query("CALL db.indexes()").result_set, "is_operator",
            label="Point")

    def _probe() -> tuple[int, int]:
        """Diagnostic only — NEVER gates the repair. Two separate count()
        queries are not atomic, so a concurrent non-operator write landing
        between them desynchronises them indistinguishably from corruption
        (measured: 35/40 false "corruption" raises on a graph with NO index
        while a writer ran). Hence presence-based detection above/below, and
        this is used solely to describe what was found."""
        indexed = int(g.query(
            "MATCH (n:Point) WHERE n.is_operator = false RETURN count(n)"
        ).result_set[0][0])
        truth = int(g.query(
            "MATCH (n:Point) WHERE NOT n.is_operator RETURN count(n)"
        ).result_set[0][0])
        return indexed, truth

    def _drop_boolean_indexes() -> bool:
        """Unconditionally drop every known boolean-index form. Returns True
        when a DROP actually removed something.

        Only "no such index" is swallowed: treating EVERY failure as
        "absent" silently skips the repair on a genuine drop error, which is
        the silent-failure class #3154 exists to close.
        """
        dropped = False
        for stmt in ("DROP INDEX ON :Point(is_operator)",
                     "DROP INDEX ON :Point(is_operator, lastDreamedAt)"):
            try:
                g.query(stmt)
                dropped = True
            except Exception as e:
                if "no such index" not in str(e).lower():
                    logger.warning(
                        "#3154: DROP INDEX failed on %s after %s (%s): %s",
                        graph_name, stage, stmt, e,
                    )
                # else: absent — the healthy case (O(1), no startup penalty)
        return dropped

    # Presence FIRST, so nothing below depends on a racy count comparison.
    try:
        if not _index_has_is_operator():
            return False
    except Exception as e:
        logger.warning(
            "#3154: could not enumerate indexes on %s after %s: %s",
            graph_name, stage, e,
        )
        return False

    indexed = truth = None
    try:
        indexed, truth = _probe()
    except Exception as e:
        # A probe failure must not suppress the drop (it gates nothing now).
        logger.warning(
            "#3154: could not probe boolean predicates on %s after %s: %s",
            graph_name, stage, e,
        )

    present = _drop_boolean_indexes()

    # PRESENCE-based verification: the repair is "the index is GONE", not
    # "two counts agree". A surviving index is the failure, whatever the
    # counts say.
    try:
        still_present = _index_has_is_operator()
    except Exception as e:
        logger.warning(
            "#3154: could not re-check indexes on %s after %s: %s",
            graph_name, stage, e,
        )
        return present

    if still_present:
        msg = (
            f"#3154: a boolean is_operator index on {graph_name} survived the "
            f"{stage} copy's repair and could not be dropped — refusing to "
            "report a successful copy that silently degrades EP/calibration "
            "state (a surviving corrupt index returns ZERO rows for every "
            "`is_operator = false` predicate)"
        )
        if raise_on_failure:
            raise RuntimeError(msg)
        logger.error("%s (raise_on_failure=False)", msg)
        return present

    if indexed is not None and indexed != truth:
        logger.error(
            "#3154: GRAPH.COPY dropped the `false` entries of the boolean "
            "is_operator index on %s (%s) — `= false` read %d rows instead of "
            "%d. Dropped the corrupt index: `= false` predicates now use the "
            "correct label scan (perf cost, not a correctness cost).",
            graph_name, stage, indexed, truth,
        )
    elif present:
        logger.warning(
            "#3154: dropped a boolean is_operator index on %s (%s) after the "
            "copy. The counts agreed, so the index may have been healthy — "
            "but a copied boolean index is not trustworthy (a graph with no "
            "`false` rows hides the lost postings). No engine indexes the "
            "property; `= false` now uses the correct label scan.",
            graph_name, stage,
        )
    return present


def _graph_copy_or_diagnose(
    graph,
    dst_name: str,
    *,
    db,
    site: str,
    copy: Callable[[], None] | None = None,
) -> ForkSlotRecovery | None:
    """``graph.copy(dst_name)``, recovering a wedged module-fork slot (#3845).

    A plain ``GRAPH.COPY`` is the only operation that forks a Redis MODULE
    child. On the embedded lane that child can deadlock in the server's log
    path (see :mod:`tortoise.fork_slot`), permanently occupying the single
    module-fork slot — after which every later copy is refused and the whole
    DR family stays red until a restart.

    Detection is EVIDENCE-based, never a guess:

    * a copy that raises the engine's fork-refusal response (``could not
      fork``) is a wedge by construction; and
    * a copy that failed for ANY other reason (the restore's OWN bound
      excepted — see below) is *also* a wedge when our own daemon is still
      carrying a module-fork child that has outlived
      :data:`_FORK_CHILD_HUNG_AGE_S` — a child that old for a graph this
      small is parked, not working.

    On either signal the hung child(ren) of OUR socket are reaped (which is
    what actually releases the slot — Redis's ``checkChildrenDone`` calls
    ``resetChildState``), and the copy is retried on the freed slot. The retry
    is inherently racy (a fresh fork can lose the same race), so it is BOUNDED:
    when it keeps hitting the wedge the caller gets a
    :class:`ForkSlotWedgedError` rather than an endless loop. Returns the
    recovery when a wedge was handled, ``None`` on the clean path. Any other
    copy failure is re-raised unchanged.

    ``copy`` (#3813): the copy STEP to retry. Defaults to ``graph.copy(dst_name)``
    — the wedge recovery here is otherwise orthogonal to *how* the copy is
    issued. The restore sites pass ``_graph_copy_with_restore_bound`` so the
    copy runs over the restore's own generous read bound while STILL getting
    this detect→reap→retry recovery. On the restore path a CLIENT READ TIMEOUT
    is never treated as a wedge: the server may still be copying, and reaping a
    fork child to retry would issue a SECOND server-side fork while the first
    may still be running (#3813) — as well as misreporting a timeout as a wedge
    (#3845). Only the restore's own bound raises ``RestoreCopyTimeoutError``,
    so the documented default ``copy is None`` path is untouched and keeps
    #3924's ``is_fork_refusal(...) or fork_slot_is_wedged(...)``
    classification (a plain read timeout there is still a wedge candidate).
    """
    last_recovery: ForkSlotRecovery | None = None
    last_exc: BaseException | None = None
    for attempt in range(1, _FORK_COPY_ATTEMPTS + 1):
        try:
            if copy is None:
                graph.copy(dst_name)
            else:
                copy()
            return last_recovery
        except Exception as exc:
            last_exc = exc
            # #3813 x #3845: on the RESTORE path the copy runs over its own
            # generous bound, and only that bound raises
            # ``RestoreCopyTimeoutError`` (chaining the real client timeout as
            # ``__cause__``). A client read timeout there is NEVER a wedge: the
            # server may still be copying, so reaping the fork child and
            # re-issuing would start a SECOND server-side fork while the first
            # may still be running, and would misreport a timeout as a wedge.
            # The check is deliberately the restore's OWN exception TYPE, not
            # ``_is_client_read_timeout``: the documented ``copy is None``
            # default path (#3924) must keep its ``is_fork_refusal(...) or
            # fork_slot_is_wedged(...)`` classification unchanged.
            if isinstance(exc, RestoreCopyTimeoutError):
                raise
            wedged = is_fork_refusal(exc) or fork_slot_is_wedged(
                db, min_age_s=_FORK_CHILD_HUNG_AGE_S)
            if not wedged:
                raise  # an ordinary copy failure — not ours to reinterpret

        # Wedge confirmed. Recover the SLOT (not just this call): until the
        # hung child is reaped, every later GRAPH.COPY on this server is
        # refused, so freeing it is the whole point.
        recovery = recover_fork_slot(db)
        if not recovery.recovered:
            raise ForkSlotWedgedError(
                site=site, dst_name=dst_name, recovery=recovery) from last_exc
        last_recovery = recovery
        logger.warning(
            "#3845: %s fork slot was wedged — released it (%s); retrying "
            "GRAPH.COPY -> %s (attempt %d/%d)",
            site, recovery.detail, dst_name, attempt, _FORK_COPY_ATTEMPTS,
        )

    raise ForkSlotWedgedError(
        site=site, dst_name=dst_name,
        recovery=last_recovery or ForkSlotRecovery(
            wedged=True, detail="every retry re-wedged the slot"),
    ) from last_exc


def _promote_payload_fork_free(
    live_g,
    payload: dict,
    *,
    live_name: str,
    temp_name: str,
    expected_nodes: int,
    expected_edges: int,
    allow_dangling_edges: bool = False,
    allow_unserved_vectors: bool = False,
) -> dict:
    """Install a VERIFIED payload into ``live_g`` with NO ``GRAPH.COPY``.

    The last-resort path when the module-fork slot cannot be released: rebuild
    the live graph from the authenticated payload through the SAME fork-free
    logical path that built the verified temp graph. Correctness is not
    weakened — this never reports success it did not achieve:

    * the live graph must be EMPTY first (the logical restore APPENDS; the
      pre-swap delete is best-effort, so emptiness is re-checked here);
    * the restored counts must match the counts the temp graph was verified
      against — node count exactly, and edges counted together with a legacy
      payload's dropped unlinkable edges exactly as
      :func:`_restore_into_temp_verify_swap`'s temp verification counts them
      (``counts["edges"] + dropped_edges``), with ``allow_dangling_edges``
      threaded through so the SAME payload the temp verify accepted is not
      re-refused here, else it raises; and
    * a failure names the verified temp graph as intact and the live graph as
      NOT restored — the temp graph is never presented as the live one.
    """
    # Fail closed on a non-empty destination: restoring on top of existing
    # nodes would duplicate data while still satisfying the count check only
    # by luck. Re-delete, then confirm emptiness by reading the graph.
    try:
        live_g.delete()
    except Exception as e:
        logger.warning(
            "#3845: live graph delete before fork-free promotion reported: %s", e)
    try:
        rows = live_g.query("MATCH (n) RETURN count(n)").result_set
        live_now = int(rows[0][0]) if rows else 0
    except Exception as e:
        raise RuntimeError(
            f"Restore swap failed (fork slot wedged; fork-free promotion could "
            f"not verify {live_name} is empty) — verified temp graph "
            f"{temp_name} intact"
        ) from e
    if live_now:
        raise RuntimeError(
            f"Restore swap failed (fork slot wedged; {live_name} still holds "
            f"{live_now} nodes — refusing to append the restore) — verified "
            f"temp graph {temp_name} intact"
        )
    promoted = restore_graph(
        live_g, payload, allow_dangling_edges=allow_dangling_edges,
        allow_unserved_vectors=allow_unserved_vectors)
    if (promoted.get("nodes") != expected_nodes
            or promoted.get("edges") + int(promoted.get("dropped_edges", 0))
            != expected_edges):
        raise RestoreVerificationError(
            f"Restore swap failed (fork slot wedged; fork-free promotion "
            f"restored {promoted.get('nodes')}/{expected_nodes} nodes, "
            f"{promoted.get('edges')} edges "
            f"(+{int(promoted.get('dropped_edges', 0))} dropped unlinkable), "
            f"expected {expected_edges} — verified temp "
            f"graph {temp_name} intact"
        )
    return promoted


#: A module-fork child older than this is parked, not working: a healthy
#: ``GRAPH.COPY`` of a DR-sized graph completes in milliseconds. Used only to
#: classify a FAILED copy as a wedge when the engine's refusal text is absent.
_FORK_CHILD_HUNG_AGE_S = 2.0

#: Bounded detect → reap → retry rounds for one copy. The retry forks again and
#: can lose the very race it is recovering from, so an unbounded loop would be
#: the wedge in a different costume; on exhaustion the caller gets a
#: :class:`ForkSlotWedgedError`.
_FORK_COPY_ATTEMPTS = 3


# ── #3813: the restore's GRAPH.COPY must not inherit an ordinary request's
#    read bound ────────────────────────────────────────────────────────────
#
# ``GRAPH.COPY`` is a LONG-RUNNING, SERVER-SIDE operation. FalkorDB forks a
# child that encodes the source graph to a temp file, the parent decodes it
# and installs the destination key, and the CLIENT is blocked for the whole
# copy (FalkorDB ``cmd_copy.c``: ``_Graph_Copy`` → ``RedisModule_Fork``, then
# ``LoadGraphFromFile`` → ``RedisModule_ReplyWithCString(ctx, "OK")``).
#
# On the ordinary client that read is governed by ``socket_timeout``, which
# #2850 deliberately bounds at ``_DB_TIMEOUT_MAX_S`` = 60s: right for an
# ordinary request (a stalled call must not park a thread — or, on the paths
# that call the client synchronously from the event loop, the loop), WRONG for
# a copy that legitimately outlives it. A restore of a large enough graph
# therefore fails at ANY legal configuration — and it fails *misleadingly*:
# when the read bound expires, redis-py tears the connection down mid-parse and
# the originating ``redis.exceptions.TimeoutError: Timeout reading from
# socket`` surfaces as ``ValueError: I/O operation on closed file``. That is a
# CLIENT timeout reported as a dead connection, which the swap then reports as
# a failed copy.
#
# The swap (and the pre-restore safety copy — the same class of operation) run
# on a client whose read bound belongs to the operation: EXPLICIT, generous,
# and still FINITE — ``None``/infinite is redis-py's "block forever", the
# #2850 failure mode this module must not reintroduce.
_RESTORE_SWAP_TIMEOUT_DEFAULT_S = 120.0
#: Floor: must NOT be BELOW ``projection._DB_TIMEOUT_MAX_S`` (60s) — the
#: largest read bound a *legal* ordinary configuration can reach. Equality at
#: 60 is deliberate: an operator who sets exactly the ordinary ceiling gets no
#: restore headroom, by choice. The DEFAULT (120s) is what supplies the
#: headroom the swap exists for.
_RESTORE_SWAP_TIMEOUT_MIN_S = 60.0
#: Ceiling: keeps a wedged copy bounded. It is NOT inside the scheduled
#: drill's committed RTO — the copy bounded here can itself outlive the
#: 900s (``hosted_api._DRILL_RTO_S``) drill RTO.
_RESTORE_SWAP_TIMEOUT_MAX_S = 3600.0


def _restore_swap_timeout_s() -> float:
    """Resolve the restore swap's own GRAPH.COPY read bound, in seconds.

    ``TORTOISE_RESTORE_SWAP_TIMEOUT_S`` (default
    ``_RESTORE_SWAP_TIMEOUT_DEFAULT_S``), clamped to
    ``[_RESTORE_SWAP_TIMEOUT_MIN_S, _RESTORE_SWAP_TIMEOUT_MAX_S]``.

    A non-numeric or non-finite value falls back to the default rather than
    disabling the bound: ``float("inf")`` reaching redis-py's
    ``sock.settimeout`` raises ``OverflowError`` (NOT caught by its
    ``except OSError``), so an unbounded swap would brick the restore instead
    of merely slowing it.
    """
    raw = os.environ.get("TORTOISE_RESTORE_SWAP_TIMEOUT_S")
    if raw is None or not str(raw).strip():
        return _RESTORE_SWAP_TIMEOUT_DEFAULT_S
    try:
        v = float(raw)
    except (TypeError, ValueError):
        logger.warning("TORTOISE_RESTORE_SWAP_TIMEOUT_S=%r is not a number — "
                       "using %ss", raw, _RESTORE_SWAP_TIMEOUT_DEFAULT_S)
        return _RESTORE_SWAP_TIMEOUT_DEFAULT_S
    if not math.isfinite(v) or v <= 0:
        logger.warning("TORTOISE_RESTORE_SWAP_TIMEOUT_S=%r is not a finite "
                       "positive bound — using %ss (a non-finite socket "
                       "timeout means 'block forever')",
                       raw, _RESTORE_SWAP_TIMEOUT_DEFAULT_S)
        return _RESTORE_SWAP_TIMEOUT_DEFAULT_S
    if v < _RESTORE_SWAP_TIMEOUT_MIN_S:
        logger.warning("TORTOISE_RESTORE_SWAP_TIMEOUT_S=%r is below the %.0fs "
                       "floor — a legal ordinary bound already reaches that "
                       "(projection._DB_TIMEOUT_MAX_S); clamping",
                       raw, _RESTORE_SWAP_TIMEOUT_MIN_S)
        return _RESTORE_SWAP_TIMEOUT_MIN_S
    if v > _RESTORE_SWAP_TIMEOUT_MAX_S:
        logger.warning("TORTOISE_RESTORE_SWAP_TIMEOUT_S=%r exceeds the %.0fs "
                       "ceiling — clamping", raw, _RESTORE_SWAP_TIMEOUT_MAX_S)
        return _RESTORE_SWAP_TIMEOUT_MAX_S
    return v


#: Floor for a POSITIVE settle value. Below this a value can only busy-spin
#: (it is not a disable switch — a non-positive value falls back to the read
#: bound, see :func:`_restore_swap_settle_s`).
_RESTORE_SWAP_SETTLE_MIN_S = 0.05


def _restore_swap_settle_s() -> float:
    """Resolve the post-timeout OUTCOME-poll bound, in seconds.

    ``TORTOISE_RESTORE_SWAP_SETTLE_S``. Empty, non-numeric, non-finite and
    non-positive values all fall back to the read bound
    (:func:`_restore_swap_timeout_s`) — a settle of ``0`` is NOT a "disable"
    switch, because a restore that reports a failure without checking the
    operation is the #4233 false-red. A positive value is then clamped to
    ``[0.05, _RESTORE_SWAP_TIMEOUT_MAX_S]`` (each clamp logged, like the
    read bound's resolver).

    Why it exists (#4233): a client read bound ends the blocking READ; it does
    not cancel the server-side ``GRAPH.COPY`` (#3813). Under a contended runner
    the bound can expire while the copy is still progressing, and the wall
    clock alone cannot distinguish that from a genuinely broken copy — so the
    bound is a hypothesis and the destination's node and edge COUNTS are the
    verdict. The
    default equals the read bound, so each COPY's client-side budget is finite
    at 2x that bound; a restore issues the pre-restore safety copy AND the
    swap, and ``_graph_copy_or_diagnose`` may retry a wedged copy.
    """
    raw = os.environ.get("TORTOISE_RESTORE_SWAP_SETTLE_S")
    if raw is None or not str(raw).strip():
        return _restore_swap_timeout_s()
    try:
        v = float(raw)
    except (TypeError, ValueError):
        logger.warning("TORTOISE_RESTORE_SWAP_SETTLE_S=%r is not a number — "
                       "using the read bound", raw)
        return _restore_swap_timeout_s()
    if not math.isfinite(v) or v <= 0:
        logger.warning("TORTOISE_RESTORE_SWAP_SETTLE_S=%r is not a finite "
                       "positive bound — using the read bound", raw)
        return _restore_swap_timeout_s()
    if v < _RESTORE_SWAP_SETTLE_MIN_S:
        logger.warning("TORTOISE_RESTORE_SWAP_SETTLE_S=%r is below the %.2fs "
                       "floor — clamping", raw, _RESTORE_SWAP_SETTLE_MIN_S)
        return _RESTORE_SWAP_SETTLE_MIN_S
    if v > _RESTORE_SWAP_TIMEOUT_MAX_S:
        logger.warning("TORTOISE_RESTORE_SWAP_SETTLE_S=%r exceeds the %.0fs "
                       "ceiling — clamping", raw, _RESTORE_SWAP_TIMEOUT_MAX_S)
        return _RESTORE_SWAP_TIMEOUT_MAX_S
    return v


class RestoreCopyTimeoutError(RuntimeError):
    """A restore GRAPH.COPY outlived its own (generous) read bound (#3813).

    Deliberately its OWN type, with its own wording. A CLIENT read timeout is
    neither a dead connection nor a failed copy — the server may still be
    copying. The message states a TIMEOUT, names the graph that is left intact
    and identifiable, and states that the destination was NOT restored, so a
    timeout can never be read as a successful (or merely failed) swap.
    """

    def __init__(self, *, role: str, timeout_s: float, intact_name: str,
                 dst_name: str) -> None:
        self.role = role
        self.timeout_s = timeout_s
        self.intact_name = intact_name
        self.dst_name = dst_name
        super().__init__(
            f"{role} timed out after {timeout_s:.0f}s — the server-side "
            f"GRAPH.COPY may still be running; {intact_name} intact, "
            f"{dst_name} NOT restored"
        )


def _restore_copy_client(db):
    """A DB client whose READ BOUND belongs to the restore, not a request.

    Derived from ``db``'s OWN connection — same server, same unix socket /
    host+port, same credentials, same db index (the pool's
    ``connection_class`` is preserved, so a unix-domain embedded client stays
    one) — with an explicit generous ``socket_timeout`` (#3813) and NO retry.

    No retry is deliberate on both counts: retrying multiplies the wait, and
    it re-issues the copy (a second server-side fork) while the first may
    still be running.

    #7357 — the client is built through ``guarded_client`` (the #6882 seam) so
    ``GRAPH.COPY`` reaches the same command channel every other in-package
    client does, and picks up the instance-outage note that ``cypher_guard``
    appends when the container restarts/reloads or is OOM-killed mid-request.
    The note is the WHOLE gain on this channel: ``_guard_execute_command``
    inspects only ``_GRAPH_QUERY_COMMANDS`` and ``GRAPH.COPY`` is not one of
    them (it carries no Cypher statement for the ``=~`` operator guard to
    read), so that arm is inert here — same sentence as
    ``acl_graph_users._admin_client``'s. The leg that used to surface BARE is a
    NON-timeout transport failure — ``ConnectionError: Connection closed by
    server``, which ``_is_client_read_timeout`` does not convert — and it now
    says the instance went away rather than reading as a bad write. The
    read-TIMEOUT leg is #4233's and unchanged: ``_graph_copy_with_restore_bound``
    either proves the copy settled or raises ``RestoreCopyTimeoutError`` ("the
    server-side GRAPH.COPY may still be running; <src> intact, <dst> NOT
    restored"), and the note now rides on that error's ``__cause__`` instead of
    replacing it.
    ⛔ The #3813 read bound is NOT touched by this: the pool below is still the
    restore's own (generous ``socket_timeout``, no retry), which is the whole
    reason this client exists rather than reusing an ordinary one.
    """
    import redis as _redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry as _Retry

    base = getattr(db, "connection", None) or getattr(db, "client", None)
    pool = getattr(base, "connection_pool", None)
    if pool is None:
        raise RuntimeError(
            "restore copy needs a redis connection pool to derive its own "
            f"read bound from; {type(db).__name__} exposes none"
        )
    kwargs = dict(pool.connection_kwargs)
    # #3813: the one line that decouples the restore's copy from an ordinary
    # request's read bound. Dropping it puts the copy back on the ordinary
    # client (see tests/test_dr_endpoints.py::TestRestoreSwapReadBound).
    kwargs["socket_timeout"] = _restore_swap_timeout_s()
    kwargs["retry"] = _Retry(NoBackoff(), 0)
    # #6882's ONE construction seam, not a raw ``redis.Redis``: the client's
    # own ``execute_command`` then carries the #7357 outage note. (The #7357
    # note is the whole gain: ``GRAPH.COPY`` is not in
    # ``_GRAPH_QUERY_COMMANDS``, so the ``=~`` operator arm never runs on this
    # channel.) (Not its connection entries either: a plain ``redis.Redis``
    # leaves ``self.connection`` as ``None`` at init, so ``_guard_connection``
    # has nothing to bind — harmless, because execute_command is the only
    # command channel this client exposes.) The pool, its
    # ``connection_class`` and the #3813 bound are passed through untouched.
    from tortoise.cypher_guard import guarded_client

    return guarded_client(_redis.Redis, connection_pool=_redis.ConnectionPool(
        connection_class=pool.connection_class, **kwargs))


def _issue_graph_copy(client, src_name: str, dst_name: str) -> None:
    """``GRAPH.COPY src → dst`` over ``client`` (the swap's single seam).

    Split out so where the bound applies is testable: the bound belongs to the
    CLIENT the command is issued over, not to the command string.
    """
    client.execute_command("GRAPH.COPY", src_name, dst_name)


#: Poll interval for the post-timeout OUTCOME wait. Small enough to catch a
#: copy that lands just after the read bound, large enough not to hammer
#: ``GRAPH.LIST`` for the whole settle window.
_RESTORE_SWAP_SETTLE_POLL_S = 0.25


def _restore_copy_settled(db, src_name: str, dst_name: str) -> bool:
    """True when a timed-out copy's DESTINATION matches the SOURCE's counts.

    For the restore's two copies — whose destination is either freshly deleted
    (the swap) or brand new (the pre-restore safety copy) — a destination the
    copy itself created, holding the source's node AND edge COUNTS, is the
    operation's success condition (#4233). Both counts are re-read LIVE, so a
    torn install (fewer nodes or edges) cannot be accepted. That is COUNT
    parity, not byte/content equality: a destination whose counts match but
    whose content differs would pass — acceptable because it cannot be a
    pre-existing graph (``dst_preexisting`` refuses those) and a torn
    ``GRAPH.COPY`` loses counts.
    (The comparison is what makes the check sound; nothing here relies on the
    engine's install ordering.)

    Assumes a QUIESCED destination: a concurrent writer to a real (non-drill)
    live graph can add nodes between the copy and this probe, which then reads
    as a mismatch — the copy is reported as a timeout (a false NEGATIVE). THE
    CONVERSE IS NOT EXCLUDED: because the evidence is COUNT parity, a
    coincidental match from a concurrent writer (or a same-count different
    content) would be accepted. It cannot be a PRE-EXISTING graph
    (``_graph_present`` refuses those), but it is not a content fingerprint.
    Refusing to settle when ``_graph_present`` cannot read the listing is
    likewise a fail-closed false negative.

    Deliberately never QUERIES a graph ``GRAPH.LIST`` does not name: a Cypher
    read on a missing graph CREATES an empty one (verified on FalkorDB
    4.20.4), and on the swap's freshly-deleted ``live_name`` that would leave
    an empty live graph behind a FAILED restore — the wipe-then-empty class
    the pre-restore safety copy exists to prevent.
    """
    try:
        names = set(db.list_graphs() or [])
        if dst_name not in names or src_name not in names:
            return False
        dst_g = db.select_graph(dst_name)
        src_g = db.select_graph(src_name)
        dst_nodes = int(dst_g.query(
            "MATCH (n) RETURN count(n)").result_set[0][0])
        src_nodes = int(src_g.query(
            "MATCH (n) RETURN count(n)").result_set[0][0])
        if dst_nodes != src_nodes:
            return False
        dst_edges = int(dst_g.query(
            "MATCH ()-[r]->() RETURN count(r)").result_set[0][0])
        src_edges = int(src_g.query(
            "MATCH ()-[r]->() RETURN count(r)").result_set[0][0])
    except Exception:
        return False
    return dst_edges == src_edges


def _graph_present(db, name: str) -> bool:
    """Whether ``name`` exists, FAIL-CLOSED to ``True`` on a probe failure.

    Used only to decide whether a timed-out copy's destination could have been
    produced by that copy: an unreadable listing must never authorize treating
    a pre-existing graph as the copy's output. A probe failure is LOGGED so a
    refusal it causes is distinguishable from a genuinely pre-existing
    destination (both otherwise surface as the same timeout).
    """
    try:
        return name in set(db.list_graphs() or [])
    except Exception as e:
        logger.warning(
            "_graph_present(%s): graph listing failed (%s) — treating it as "
            "PRESENT so an unreadable probe can never authorize a settle",
            name, e,
        )
        return True


def _await_restore_copy_settled(db, src_name: str, dst_name: str) -> bool:
    """Poll :func:`_restore_copy_settled` until the settle bound expires.

    A condition-based wait (#4233): returns as soon as the destination
    matches the source's node and edge counts, so a copy that merely outlived
    the read bound is
    recognised as the SUCCESS it is. A poll can itself block while the server
    is busy finishing the copy (the engine serves no other command from that
    handler), so the wall clock is re-checked after every attempt — a completed
    copy always wins over an expired deadline.
    """
    deadline = time.monotonic() + _restore_swap_settle_s()
    while True:
        if _restore_copy_settled(db, src_name, dst_name):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_RESTORE_SWAP_SETTLE_POLL_S, remaining))


def _is_client_read_timeout(exc: BaseException) -> bool:
    """True when ``exc`` IS — or MASKS — a redis CLIENT read timeout (#3813).

    redis-py's RESP parser closes the socket when a read times out and then
    seeks in the now-closed buffer, so the originating
    ``redis.exceptions.TimeoutError: Timeout reading from socket`` arrives
    chained behind ``ValueError: I/O operation on closed file`` — the exact
    shape the embedded lane produced. Walk ``__cause__``/``__context__`` so
    the classification never depends on which layer's exception surfaced, and
    never on message text.
    """
    import redis as _redis
    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, (TimeoutError, _redis.exceptions.TimeoutError)):
            return True
        e = e.__cause__ or e.__context__
    return False


def _graph_copy_with_restore_bound(db, src_name: str, dst_name: str, *,
                                   role: str, intact_name: str,
                                   settled: list[bool] | None = None) -> None:
    """Run a long GRAPH.COPY for the restore over its own read bound (#3813).

    Runs over the restore's own read bound (#3813). Raises
    ``RestoreCopyTimeoutError`` when that bound expires and the copy's outcome
    is NOT proven complete (see ``settled`` below); keeping the originating
    timeout as ``__cause__`` means callers report a TIMEOUT rather than a dead
    connection or a failed copy.

    ``settled`` (#4233): optional out-param. ``True`` is appended when the
    bound expired but the copy's OUTCOME proved it completed, so a caller can
    surface the overrun (the #3845 ``fork_slot`` precedent) instead of leaving
    it only in the log.
    """
    client = _restore_copy_client(db)
    # A timed-out copy may only be resolved by a destination IT produced. If
    # the destination already existed when the copy was issued (the swap's
    # best-effort live-delete failed), completing is not evidence of success,
    # so the settle check is refused up front. Fail-closed: an unreadable
    # listing counts as present.
    dst_preexisting = _graph_present(db, dst_name)
    try:
        _issue_graph_copy(client, src_name, dst_name)
    except Exception as e:
        if not _is_client_read_timeout(e):
            raise
        # #4233: the read bound is not the operation's verdict — it ends OUR
        # blocking read; the server-side GRAPH.COPY is not cancelled (#3813)
        # and may still be running. Ask the OPERATION what happened before
        # reporting a timeout, so a slow-but-correct copy (a contended runner)
        # cannot false-red a restore that actually succeeded.
        if (not dst_preexisting
                and _await_restore_copy_settled(db, src_name, dst_name)):
            logger.warning(
                "%s: client read bound (%.0fs) expired, but the server-side "
                "GRAPH.COPY completed — %s now matches the source's node and "
                "edge counts",
                role, _restore_swap_timeout_s(), dst_name,
            )
            if settled is not None:
                settled.append(True)
        else:
            raise RestoreCopyTimeoutError(
                role=role, timeout_s=_restore_swap_timeout_s(),
                intact_name=intact_name, dst_name=dst_name,
            ) from e
    finally:
        try:
            # redis-py's ``Redis.close()`` is a NO-OP for the socket when a
            # pool was supplied to the constructor (it returns early on
            # ``auto_close_connection_pool=False``), releasing only a cached
            # ``self.connection`` — which ``close()`` here never set. The
            # derived pool owns the socket, so disconnect it deterministically;
            # otherwise each derived client (one per copy attempt — the
            # pre-restore and swap sites together can build up to 2 ×
            # ``_FORK_COPY_ATTEMPTS`` per restore) leaks its socket until GC.
            client.close()
            client.connection_pool.disconnect()
        except Exception:
            pass


#: The Cypher predicate naming a graph's CONTENT nodes — the complement of
#: ``hosted_api._is_export_skip_node``. This is its ONE textual definition:
#: ``_COUNT_DATA_NODES_QUERY`` below counts the set, and
#: ``backup_sweep.query_label_counts`` breaks the same set down per label for
#: the #661 drift guard's baseline, so the scalar and the per-label surfaces
#: cannot drift apart about which nodes are content (#8595).
_CONTENT_NODE_PREDICATE = (
    "NOT any(l IN labels(n) WHERE l IN $skip_labels) "
    "AND NOT ('Meta' IN labels(n) AND n.key IS NOT NULL "
    "AND n.key IN $meta_keys)"
)

#: The cap-immune data-node count query. Module-level so a test can assert
#: its ONE-ROW AGGREGATE shape (which is what makes it immune to the
#: server-global ``RESULTSET_SIZE`` cap) WITHOUT mutating that server-global
#: setting (#4233).
_COUNT_DATA_NODES_QUERY = (
    f"MATCH (n) WHERE {_CONTENT_NODE_PREDICATE} RETURN count(n)"
)


def _data_node_count(g) -> int:
    from tortoise.hosted_api import (
        _EXPORT_SKIP_LABELS,
        _EXPORT_SKIP_META_KEYS,
    )

    return int(
        g.query(
            _COUNT_DATA_NODES_QUERY,
            params={
                "skip_labels": sorted(str(l) for l in _EXPORT_SKIP_LABELS),  # noqa: E741
                "meta_keys": sorted(str(k) for k in _EXPORT_SKIP_META_KEYS),
            },
        ).result_set[0][0]
    )


def count_data_nodes(db, graph_name: str) -> int:
    """Count a graph's USER nodes — the set :func:`dump_graph` filters to.

    #1625/#4233: the projection's runtime bookkeeping (``EpMeta`` /
    # ``GraphEventMeta`` / ``TeamMeta`` label-wide, plus ``Meta`` nodes whose
    # ``key`` is one of the projection's runtime watermarks —
    # ``_EXPORT_SKIP_META_KEYS``) is not content. Every DR ``node_count``
    surface counts without it — the sweep manifest, the empty-backup-over-live
    guard, drill verification — so re-baseline must too: a projection opened on
    the org graph MERGEs its ``point_fts_v2`` marker into that graph, and a raw
    ``MATCH (n)`` then reports 4 for a 3-point graph (the false-red that blocked
    unrelated PRs). The DATA_LOSS_CANDIDATE detector
    (``backup_sweep._backup_graph``) consumes the same ``node_count``, so excluding
    the marker is also what keeps a marker-only change from reading as data
    loss.

    The count is a server-side AGGREGATE — one row, so it is immune to
    FalkorDB's ``RESULTSET_SIZE`` cap (default 10000), which truncates a
    non-aggregate ``MATCH (n) RETURN labels(n), properties(n)`` read and would
    silently DEFLATE the count for a larger graph. Its skip classes are built
    from the SAME ``_EXPORT_SKIP_LABELS`` / ``_EXPORT_SKIP_META_KEYS``
    constants :func:`_is_export_skip_node` uses, and the Meta branch is
    NULL-SAFE (``n.key IS NOT NULL AND n.key IN …``) to match the predicate's
    Python semantics: a ``:Meta`` node with NO ``key`` is CONTENT there, and
    Cypher three-valued logic would otherwise drop it from the count. The
    equivalence holds for the scalar (string) ``key`` shape the schema writes;
    a LIST-valued key makes the Python predicate raise (its own pre-existing
    defect, #4525) while this count treats it as data. The parity is pinned by
    ``tests/test_dr_endpoints.py::TestDrRebaseline::test_count_data_nodes_matches_the_dump_node_set``.

    #5062 folded #4515: :func:`dump_graph`'s node read is now keyset-paged and
    cross-checked against THIS count, so the two surfaces no longer diverge — a
    dump that falls short of this count fails closed instead of exporting a
    silently truncated artifact, and this is the reference it must meet.
    """
    return _data_node_count(db.select_graph(graph_name))


def _restore_into_temp_verify_swap(
    db,
    payload: dict,
    *,
    live_name: str,
    expected_nodes: int | None = None,
    expected_edges: int | None = None,
    stamp: Callable[[], None] | None = None,
    allow_dangling_edges: bool = False,
    allow_unserved_vectors: bool = False,
) -> dict:
    """Temp-graph restore → verify → atomic swap — the shared stage behind
    ``restore_backup`` and the hosted ``POST /v1/organizations/{org_id}/import``
    endpoint (epic #1230 Task 2).

    ``db``: falkordb Connection handle (e.g. ``sdk._get_proj().db``) — the temp
        graph and the live graph live on the same server.
    ``live_name``: the graph the verified temp graph is swapped INTO.
    ``expected_nodes/expected_edges``: counts to verify against. Default: the
        payload's own ``node_count``/``edge_count`` — callers pass the
        AUTHENTICATED payload (decrypted under a verified key / sha256 chain),
        so verification can never be disabled by editing bookkeeping.
    ``stamp``: optional post-swap callback (control-plane metadata, best-effort
        at the caller): ``restore_backup`` stamps ``backup_restored_at`` via the
        registry; the import endpoint stamps its ``last_import_sha256`` ledger.
    ``allow_dangling_edges`` (#3895): opt-in repair-on-read for artifacts
        written by the pre-fix writer. The restore drops the edges whose
        endpoints the dump omits, verifies the count against the payload with
        those drops accounted for, and returns them in ``restored``
        (``dropped_edges`` / ``dropped_edge_endpoints``). Default False — a
        dangling edge the export-skip class does not explain keeps failing
        closed.

    Flow: restore into ``{live_name}_restore_{ts}_{rnd}`` → verify node+edge
    counts → empty-backup-over-live guard → pre-restore safety copy of the
    live graph → delete live → GRAPH.COPY temp → live → cleanup staging and
    pre-restore copies. Any failure before the swap leaves the live graph
    untouched; a swap failure leaves the verified temp + pre-restore copies
    recoverable. Both GRAPH.COPY copies run over the restore's OWN generous,
    explicit read bound (#3813) — never an ordinary request's, which forbids a
    copy longer than 60s at any legal configuration.
    """
    if expected_nodes is None:
        # #1625: derive the expected count from the AUTHENTICATED dump content
        # (non-skip nodes), not the manifest node_count — a pre-fix backup's
        # node_count includes the R2/R3 Meta markers (old dump_graph filtered
        # nothing), while restore_graph's actual count excludes them. The
        # payload is sha256-authenticated, so this is equally secure and
        # correct for both old and new dumps.
        from tortoise.hosted_api import _is_export_skip_node
        nodes_list = payload.get("nodes")
        if not isinstance(nodes_list, list):
            raise ValueError(
                "Backup payload missing nodes list — refusing to restore "
                "with count verification disabled"
            )
        extra_schemes = _extract_extra_skos_schemes(
            payload,
            (
                (list(n.get("labels") or []), dict(n.get("props") or {}))
                for n in nodes_list
                if isinstance(n, dict)
            ),
        )
        expected_nodes = sum(
            1 for n in nodes_list
            if not _is_export_skip_node(list(n.get("labels") or []),
                                        dict(n.get("props") or {}))
        ) + len(extra_schemes)
    if expected_edges is None:
        expected_edges = payload.get("edge_count")
    if expected_nodes is None or expected_edges is None:
        raise ValueError(
            "Backup payload missing node_count/edge_count — refusing to restore "
            "with count verification disabled"
        )

    ts = datetime.now(timezone.utc)  # noqa: UP017
    # Millisecond + random suffix — two restores of the same graph within one
    # millisecond must not share a staging graph (a retry racing the original
    # would contaminate counts).
    ts_str = f"{ts.strftime('%Y%m%dT%H%M%S')}{ts.microsecond // 1000:03d}Z_{secrets.token_hex(4)}"
    temp_name = f"{live_name}_restore_{ts_str}"
    pre_name = f"{live_name}_pre_restore_{ts_str}"
    temp_g = db.select_graph(temp_name)
    try:
        counts = restore_graph(
            temp_g, payload, allow_dangling_edges=allow_dangling_edges,
            allow_unserved_vectors=allow_unserved_vectors)
    except Exception:
        # validation failure (unsafe label, dangling edge, malformed edge) —
        # drop the staging graph; the live graph was never touched
        try:  # noqa: SIM105
            temp_g.delete()
        except Exception:
            pass
        raise

    # Verify against the DECRYPTED/AUTHENTICATED payload — a tampered manifest
    # can never disable verification (the caller's sha256 chain gates this).
    if counts["nodes"] != expected_nodes:
        # Partial restore — drop the staging graph (unlike the copy-failure
        # path below, this temp graph is a failed partial restore, not a
        # verified recovery copy). Live graph untouched.
        try:  # noqa: SIM105
            temp_g.delete()
        except Exception:
            pass
        raise RestoreVerificationError(
            f"Restore verification failed: {counts['nodes']} nodes restored, "
            f"expected {expected_nodes} — live graph untouched"
        )
    if counts["edges"] + int(counts.get("dropped_edges", 0)) != expected_edges:
        try:  # noqa: SIM105
            temp_g.delete()
        except Exception:
            pass
        raise RestoreVerificationError(
            f"Restore verification failed: {counts['edges']} edges restored "
            f"(+{int(counts.get('dropped_edges', 0))} dropped unlinkable), "
            f"expected {expected_edges} — live graph untouched"
        )

    # Empty-backup guard (issue #101 class): a backup taken after a wipe (0
    # nodes) must not silently REPLACE live data on restore — the operator
    # would see "verified ✓" while the live graph is destroyed again. The live
    # count read FAILS CLOSED: a query failure is NOT treated as "graph
    # missing" — only a confirmed-absent graph (via list_graphs) is safe to
    # proceed on. A read failure must never authorize a destructive delete.
    #
    # #1625: count NON-SKIP nodes (same predicate as dump_graph/expected_nodes)
    # — a live graph holding only internal bookkeeping (the R2/R3 FTS-migration
    # Meta marker) is effectively EMPTY of user data, so an empty content
    # backup must not be rejected for it (the guard exists to protect real
    # data, not runtime markers).
    live_g = db.select_graph(live_name)
    try:
        live_nodes = _data_node_count(live_g)
    except Exception:
        # Fail closed: only a CONFIRMED-absent graph (via GRAPH.LIST) is safe to
        # proceed on. A query failure OR a list_graphs failure (dead connection —
        # exactly the incident-time scenario) aborts with the temp cleaned up;
        # a read failure must never authorize a destructive delete.
        try:
            graph_present = live_name in set(db.list_graphs())
        except Exception:
            graph_present = True  # cannot confirm absence → treat as present
        if graph_present:
            try:  # noqa: SIM105
                temp_g.delete()
            except Exception:
                pass
            raise RestoreVerificationError(  # noqa: B904
                "Cannot verify live graph state before restore — aborting (fail closed)"
            )
        live_nodes = 0  # confirmed absent (dropped graph) — nothing to protect
    if live_nodes > 0 and expected_nodes == 0:
        try:  # noqa: SIM105
            temp_g.delete()
        except Exception:
            pass
        raise RestoreVerificationError(
            f"Refusing to restore an empty backup over a live graph with "
            f"{live_nodes} nodes — live graph untouched"
        )

    # Pre-restore safety copy: before the destructive delete, snapshot the live
    # graph so the swap is reversible even if the process dies mid-window
    # (the 2026-08-05 "wipe followed by any write re-saves the empty state"
    # failure chain). Best-effort — skipped when live is empty/missing.
    fork_slot: ForkSlotRecovery | None = None
    pre_g = None
    pre_settled: list[bool] = []
    if live_nodes > 0:
        try:
            # #3845: a wedged module-fork slot refuses this copy too. The copy
            # is best-effort, but the RECOVERY is not — releasing the slot here
            # is what lets the swap below use a fork at all instead of the
            # fork-free fallback. #3813: a long server-side copy, so the copy
            # STEP runs over the restore's own read bound rather than an
            # ordinary request's socket_timeout. #4233: record an overrun here
            # too, so an RTO breach caused by the pre-restore copy is
            # attributable (it is the other half of the restore's copy budget).
            recovery = _graph_copy_or_diagnose(
                live_g, pre_name, db=db, site="pre-restore safety copy",
                copy=lambda: _graph_copy_with_restore_bound(
                    db, live_name, pre_name,
                    role="Pre-restore safety copy", intact_name=live_name,
                    settled=pre_settled,
                ),
            )
            if recovery is not None:
                fork_slot = recovery
            pre_g = db.select_graph(pre_name)
            # #3154: a boolean index corrupted by this copy would silently
            # break `= false` predicates on the DR fallback copy. Repair and
            # log loudly, but never abort an otherwise-healthy restore over
            # a best-effort safety copy.
            _audit_copied_boolean_indexes(
                pre_g, graph_name=pre_name,
                stage="pre-restore safety copy", raise_on_failure=False,
            )
        except ForkSlotWedgedError as e:
            # Best-effort copy; the swap below still gets its chance (and its
            # own fork-free fallback). Report the wedge distinctly — never as
            # a generic "copy failed".
            fork_slot = e.recovery
            logger.warning("pre-restore safety copy skipped — %s", e)
        except Exception as e:
            logger.warning("pre-restore copy failed (continuing): %s", e)

    # Swap: delete live graph then promote the verified temp graph. Delete is
    # best-effort: the disaster-recovery path restores into a graph that was
    # DROPPED/lost — a missing graph raises on delete but the copy below seeds
    # it. A genuine delete failure surfaces as a copy failure ("destination key
    # already exists") and the verified temp graph remains intact.
    swap_settled: list[bool] = []
    try:
        live_g.delete()
    except Exception as e:
        logger.warning("live graph delete failed (proceeding to copy): %s", e)
    try:
        # #3845: the swap's copy gets the detect→reap→retry wedge recovery;
        # #3813: and it runs over the restore's OWN generous read bound, so a
        # copy that outlives an ordinary request's socket_timeout still
        # completes instead of being torn down.
        recovery = _graph_copy_or_diagnose(
            temp_g, live_name, db=db, site="restore swap",
            copy=lambda: _graph_copy_with_restore_bound(
                db, temp_name, live_name,
                role="Restore swap",
                intact_name=f"verified temp graph {temp_name}",
                # #4233: record a copy that outlived the read bound but was
                # proven complete, so the drill record can attribute an RTO
                # breach (the #3845 fork_slot precedent).
                settled=swap_settled,
            ),
        )
        if recovery is not None:
            fork_slot = recovery
    except RestoreCopyTimeoutError as e:
        # A CLIENT read timeout is NOT a dead connection and NOT a failed copy:
        # the server may still be copying. Say *timeout*, leave the verified
        # temp graph intact and identifiable, and never imply the live graph
        # was restored. Handled BEFORE ForkSlotWedgedError so a timeout is
        # never reinterpreted as a wedge (#3813).
        logger.error(
            "%s — the server-side copy may still be running; verified temp "
            "graph %s intact, live graph %s NOT restored",
            e, temp_name, live_name,
        )
        raise
    except ForkSlotWedgedError as e:
        # The module-fork slot is wedged and could not be released. Do NOT fail
        # the restore on a fork primitive: promote the already-VERIFIED,
        # authenticated payload into the live graph through the fork-free
        # logical path (the one that built the temp graph). The result is
        # re-verified against the same counts before success is reported.
        fork_slot = e.recovery
        logger.warning(
            "#3845: restore swap: fork slot wedged and not recoverable — "
            "falling back to a FORK-FREE promotion of the verified temp "
            "graph %s into %s (%s)", temp_name, live_name, e.recovery.detail,
        )
        try:
            _promote_payload_fork_free(
                live_g, payload,
                live_name=live_name, temp_name=temp_name,
                expected_nodes=expected_nodes, expected_edges=expected_edges,
                allow_dangling_edges=allow_dangling_edges,
                allow_unserved_vectors=allow_unserved_vectors,
            )
        except Exception as promo_exc:
            logger.exception(
                "fork-free promotion failed for %s — temp graph %s intact",
                live_name, temp_name,
            )
            # #15356 review P1: the SAFETY statement ("verified temp graph …
            # intact") is the customer's whole remedy before a retry, so it
            # stays relayed — but the foreign exception's text is NOT
            # interpolated into it. The `logger.exception` above carries it.
            raise RuntimeError(
                f"Restore swap failed (fork slot wedged; fork-free promotion "
                f"failed) — verified temp graph {temp_name} intact"
            ) from promo_exc
    except Exception as e:
        logger.exception(
            "GRAPH.COPY temp→live failed for %s — temp graph %s intact",
            live_name, temp_name,
        )
        # #15356 review P1: keep the safety statement, drop the foreign text.
        raise RuntimeError(
            f"Restore swap failed — verified temp graph {temp_name} intact"
        ) from e
    # #3154: audit the swapped graph BEFORE declaring success — GRAPH.COPY is
    # the corrupting step, and a silently dead `n.is_operator = false` on the
    # live graph disables EP/calibration/dedup without any error. A failure
    # here leaves the verified temp and pre-restore copies intact.
    try:
        _audit_copied_boolean_indexes(
            db.select_graph(live_name), graph_name=live_name, stage="restore swap"
        )
    except RuntimeError:
        logger.exception(
            "#3154: boolean-index audit failed after the swap for %s — "
            "verified temp graph %s and pre-restore copy %s left intact",
            live_name, temp_name, pre_name,
        )
        raise
    # Success: remove the transient staging + pre-restore copies
    for g in (temp_g, pre_g):
        if g is not None:
            try:
                g.delete()
            except Exception as e:
                logger.warning("cleanup of %s failed: %s", getattr(g, "name", "?"), e)

    if stamp is not None:
        try:
            stamp()
        except Exception as e:  # best-effort metadata (#669 P3)
            logger.warning("restore stamp failed for %s: %s", live_name, e)

    result = {
        "restored": counts,
        "restored_at": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
    }
    if pre_settled or swap_settled:
        # #4233: a GRAPH.COPY outlived the restore's read bound and was proven
        # complete by its outcome — either the pre-restore safety copy or the
        # swap. Reported distinctly (the #3845 `fork_slot` precedent) so a
        # drill that breaches the RTO because of it is attributable, not just
        # visible as a longer duration. The WARNING log names which copy.
        result["copy_read_bound_overrun"] = True
    if fork_slot is not None:
        # #3845: report the wedge DISTINCTLY from a slow copy, and what was
        # done about it, so an operator sees "fork slot wedged" rather than a
        # misleading "copy failed".
        result["fork_slot"] = fork_slot.as_dict()
    return result


def restore_backup(
    db,
    registry,
    storage: BackupStorage,
    backup_key: str,
    *,
    org_id: str,
    graph_name: str,
    key: bytes | None = None,
    target_graph: str | None = None,
    drill: bool = False,
    allow_dangling_edges: bool = False,
    allow_unserved_vectors: bool = False,
) -> dict:
    """Restore an org graph from a stored backup: verify → temp graph → swap.

    ``allow_dangling_edges`` (#3895): opt-in repair-on-read for an artifact
    written by the pre-fix dump writer — its edge list references nodes its
    node list omits, so the strict path refuses the whole artifact. With this
    flag the linkable edges are restored, the unlinkable ones are dropped, and
    the exact count + endpoint ids are returned in ``restored``
    (``dropped_edges`` / ``dropped_edge_endpoints``) — never silently. Default
    False: a dangling edge not explained by the export-skip class still fails
    closed.

    ``allow_unserved_vectors`` (#11641): the SAME repair-on-read shape for the
    VECTOR half. ⚠️ The counts are NESTED: this function returns
    ``result = {"restored": <the counts>, …}``, so the key path is
    ``result["restored"]["dropped_vectors"]`` / ``["dropped_vector_labels"]`` — NOT a
    top-level key (``restore_graph``'s own docstring is the one that describes the
    flat dict). Both vector keys are present under the flag even when nothing was
    dropped (``0`` and ``[]``), so a caller needs no guard around them.
    An artifact may carry a vector on a label no read path serves —
    every graph written before D10 still holds ``(:Document {id, …})`` with an
    ``embedding`` — and the strict path refuses the whole artifact. With this flag
    every other node and edge is restored, the unserved vectors are DROPPED, the
    nodes are KEPT so ``migrate_kinds.relabel_legacy_documents(sdk)`` can repair
    the label on the restored graph, and the count + the dropped labels are
    returned in ``dropped_vectors`` / ``dropped_vector_labels`` (logged as well as
    returned). Default False, and deliberately NOT exposed on the customer import
    route, for the same reason ``allow_dangling_edges`` is not: it is a repair an
    operator runs after seeing the drop.

    ``db``: falkordb Connection handle (e.g. ``sdk._get_proj().db``) — temp graph and
    the live graph live on the same server.

    ``target_graph`` (drill mode): when set, ALL live-phase operations (empty-guard
    read, pre-restore safety copy, live delete, swap copy) bind to ``target_graph``
    while the fail-closed graph-ISOLATION checks (manifest + decrypted payload) bind
    to the canonical ``graph_name``. This is what makes a drill scratch-only: it
    restores a real org archive into ``_drill_*`` and can never touch the live org
    graph. Staging/pre-restore names derive from ``target_graph``.

    ``drill``: skips the registry end-stamp (``Org.backup_restored_at``) so a drill
    performs ZERO production writes.

    Flow: restore into ``{live}_restore_{ts}_{rnd}`` → verify node+edge counts
    against the decrypted payload → empty-backup-over-live guard → pre-restore safety
    copy of the live graph → delete live → GRAPH.COPY temp → live → cleanup staging
    and pre-restore copies. Any failure before the swap leaves the live graph
    untouched; a swap failure leaves the verified temp + pre-restore copies intact.
    """
    _validate_org_id(org_id)
    live_name = target_graph or graph_name
    if not backup_key.endswith("dump.enc"):
        raise ValueError("backup_key must reference a dump.enc object")
    # Tenant isolation: the backup must belong to the requesting org.
    # Defense in depth — the API already derives org_id from auth, but the
    # pipeline must not accept a cross-org key (a leaked/guessed key would
    # otherwise restore another tenant's graph into this org's live graph).
    if not backup_key.startswith(f"backups/{org_id}/"):
        raise ValueError(
            f"backup_key does not belong to team {org_id} — cross-team restore rejected"
        )
    try:
        blob = storage.download(backup_key)
    except KeyError as e:
        raise ValueError(f"Backup object not found: {backup_key}") from e

    manifest: dict = {}
    manifest_key = backup_key.replace("/dump.enc", "/manifest.json")
    try:
        parsed = json.loads(storage.download(manifest_key))
        if not isinstance(parsed, dict):
            raise ValueError("manifest is not an object")
        manifest = parsed
    except Exception:
        raise ValueError(
            "Backup manifest unreadable — refusing to restore with verification disabled"
        ) from None
    if not manifest.get("sha256"):
        raise ValueError(
            "Backup manifest missing sha256 — refusing to restore with integrity disabled"
        )
    if hashlib.sha256(blob).hexdigest() != manifest["sha256"]:
        raise ValueError("Backup integrity check failed (sha256 mismatch)")
    # Fail-closed tenant isolation: a missing OR mismatched org_id is rejected.
    if manifest.get("org_id") != org_id:
        raise ValueError(
            f"Backup manifest does not belong to team {org_id} — cross-team restore rejected"
        )
    # Fail-closed graph isolation within the org: the backup belongs to one
    # graph; swapping it into a differently-named graph silently replaces that
    # graph's content with another's.
    if manifest.get("graph_name") and manifest["graph_name"] != graph_name:
        raise ValueError(
            f"Backup graph {manifest['graph_name']!r} does not match requested "
            f"graph {graph_name!r} — cross-graph restore rejected"
        )

    try:
        # ⛔ THE SHARED ROTATION DEFINITION, not an inlined copy (#9601 review
        # cycle 11, P3). This arm used to repeat `decrypt_backup` → on
        # `ValueError` → `_decrypt_candidate_keys` → `_try_decrypt_with_chain`
        # by hand: the same rule in a second place, so a change to the rotation
        # chain landed in :func:`decrypt_backup_with_rotation` and silently did
        # not reach the graph restore path — the failure the helper's docstring
        # says it exists to prevent. The chain's order is the helper's (an
        # explicit key first), and the wrapper keeps this path's own message.
        payload = json.loads(decrypt_backup_with_rotation(blob, key=key))
    except ValueError as e:
        # #661: sweep archives encrypt with REGISTRY_STREAM_KEY, user-facing
        # backups with TORTOISE_BACKUP_KEY — the helper tries the FULL candidate
        # chain (#2318: both roles' active + retained-previous keys, deduped)
        # before failing, so both restore paths accept both archive types AND
        # archives encrypted under a rotated-out key stay decryptable during the
        # overlap window.
        raise ValueError(f"Cannot restore: {e}") from e
    if not isinstance(payload, dict) or payload.get("format") != DUMP_FORMAT:
        raise ValueError("Decrypted payload is not a tortoise logical dump")
    # Authenticated graph isolation (defense in depth beyond the plaintext
    # manifest check): the payload itself must agree on the target graph.
    if payload.get("graph_name") != graph_name:
        raise ValueError(
            f"Backup payload graph {payload.get('graph_name')!r} does not match "
            f"requested graph {graph_name!r} — cross-graph restore rejected"
        )

    result = _restore_into_temp_verify_swap(
        db, payload,
        live_name=live_name,
        stamp=(None if drill else lambda: _stamp_backup_restored(registry, org_id)),
        allow_dangling_edges=allow_dangling_edges,
        allow_unserved_vectors=allow_unserved_vectors,
    )
    result["backup_key"] = backup_key
    return result


def prune_backups(
    storage: BackupStorage,
    org_id: str,
    keep_daily: int = 7,
    keep_weekly: int = 4,
    *,
    keep_hourly: int = 0,
    graph_id: str | None = None,
    prefix: str = "backups",
    pinned_ids: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """Delete old backups: keep ``keep_daily`` newest, plus ``keep_weekly`` weekly
    anchors (one per ISO week) beyond the daily window. Returns deleted backup_ids.

    ``keep_hourly=0`` (default) preserves the legacy behavior byte-for-byte:
    keep ALL backups younger than ``keep_daily`` days.

    ``keep_hourly>0`` (sub-daily cadence) REPLACES the daily keep-all rule:
    keep ALL backups younger than ``keep_hourly`` hours, then one anchor per
    UTC DAY-bucket for ages between ``keep_hourly`` and ``keep_daily`` days
    (bounded by the daily horizon), then the ``keep_weekly`` weekly anchors.
    This bounds an org at hourly cadence to ~24 hourly + ~7 daily-anchors + 4
    weekly (≈35 objects/pool; windows: `docs/retention-and-deletion.md`) — #2373: the anchor granularity was hour-
    buckets (retaining ~172/pool over 7 days), contradicting this docstring,
    the DR runbook, and #2319's lock-window premise; day anchors restore the
    documented intent. Newest-first iteration keeps the newest backup of each
    bucket.

    Delete-path trust: objects are keyed by the STORAGE KEY they were found
    under, never by a manifest's self-declared ``backup_id`` — a forged or
    stale manifest cannot trigger deletion of another (newer) backup's objects.

    ``graph_id`` (#2313): when set, retention is computed over ONLY that
    graph's pool (``backups/{org}/{graph}/`` — independent per-graph
    retention, Option A). When None, the legacy org-wide pool is pruned
    (pre-#2313 flat artifacts); per-graph nested keys are NEVER deleted by a
    org-wide prune (their retention is owned by the per-graph prune). This
    split keeps the pre-#2313 contract byte-identical for existing callers.

    ``prefix`` scopes the prune to the live ``backups/`` pool or the bounded
    ``quarantine/`` pool. ``pinned_ids`` is a retention PIN: any backup_id in
    it is never deleted and is excluded from the returned deleted list.
    """
    _validate_org_id(org_id)
    if graph_id is not None:
        _validate_graph_id(graph_id)
    _validate_archive_prefix(prefix)
    pinned = frozenset(pinned_ids or ())
    now = datetime.now(timezone.utc)  # noqa: UP017
    deleted: list[str] = []
    kept_weekly: set[tuple[int, int]] = set()
    kept_day_buckets: set[tuple[int, int, int]] = set()
    hourly_mode = keep_hourly > 0

    listing_prefix = (
        f"{prefix}/{org_id}/{graph_id}/" if graph_id is not None
        else f"{prefix}/{org_id}/")
    # Newest first by the key-derived backup_id (from the listing prefix).
    manifest_keys = sorted(
        (k for k in storage.list(listing_prefix)
         if k.endswith("/manifest.json")),
        key=lambda k: k,
        reverse=True,
    )
    for key in manifest_keys:
        try:
            _org, _graph, ts = _parse_backup_key(key, prefix=prefix)
        except ValueError:
            logger.warning("skipping malformed manifest key %s", key)
            continue
        if graph_id is not None and _graph != graph_id:
            continue  # org-prefix listing under a graph filter — not ours
        if graph_id is None and _graph is not None:
            continue  # per-graph nested keys belong to the per-graph prune
        backup_id = _compose_backup_id(_org, ts, graph_id=_graph)
        if backup_id in pinned:
            continue  # pinned retention anchor — never pruned
        try:
            parsed = json.loads(storage.download(key))
            manifest = parsed if isinstance(parsed, dict) else {}
        except Exception:
            manifest = {}
        if manifest.get("backup_id") != backup_id:
            logger.warning(
                "manifest backup_id %r does not match key %s — skipping (untrusted)",
                manifest.get("backup_id"), key,
            )
            continue
        created_at = manifest.get("created_at", "")
        try:
            created = datetime.fromisoformat(str(created_at))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)  # naive → assume UTC  # noqa: UP017
        except (ValueError, TypeError):
            # corrupt/naive-mismatch timestamps are deleted — a bad date must
            # never abort pruning of the org's other backups (#2319: a
            # bucket-locked object is skipped + logged, never a pool abort)
            if _delete_backup_objects(storage, backup_id, prefix=prefix):
                deleted.append(backup_id)
            continue

        # Hourly window (sub-daily mode): keep everything younger than
        # keep_hourly hours.
        if hourly_mode:
            age_hours = (now - created).total_seconds() / 3600.0
            if age_hours < keep_hourly:
                continue

        if (now - created).days < keep_daily:
            if hourly_mode:
                # Day anchor (#2373): keep the newest per UTC DAY-bucket
                # within the daily horizon (bounded — no anchors beyond
                # keep_daily days). Iteration is newest-first, so the first
                # backup seen per bucket is the newest and the rest are
                # deleted. Hour-bucket granularity over-retained (~172/pool
                # vs the documented ~35); day anchors implement the
                # docstring/runbook intent.
                bucket = (created.year, created.month, created.day)
                if bucket not in kept_day_buckets:
                    kept_day_buckets.add(bucket)
                    continue
            else:
                continue  # inside daily window — keep (legacy keep-all)
        else:
            iso = created.isocalendar()
            week = (iso.year, iso.week)
            if week not in kept_weekly and len(kept_weekly) < keep_weekly:
                kept_weekly.add(week)
                continue
        # #2319: bucket-lock-tolerant delete — a locked object is skipped +
        # logged (retried once the retention expires); only actually-deleted
        # backups are returned, so over-retention is bounded and the pool
        # never wedges on a locked object.
        if _delete_backup_objects(storage, backup_id, prefix=prefix):
            deleted.append(backup_id)
    return deleted
