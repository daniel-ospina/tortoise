"""Transparent per-org column encryption helpers (Enc-M1, #17515).

The envelope primitives live in :mod:`tortoise.envelope_crypto`; this module is
the thin layer the record/control-plane writers and readers call. Every helper
is **dual-read** and **write-when-enabled**:

* encryption disabled (the default, `TORTOISE_ORG_ENCRYPTION` unset) → write
  plaintext, read plaintext or legacy Fernet exactly as before;
* encryption enabled → write a `v1` envelope rooted at the column's stable row
  key, and a reader transparently decrypts a `tenv1:` value while leaving a
  legacy plaintext row readable.

Journal payload prose leaves (`content`, `quote`, `story_arc`) use the
deterministic envelope variant because `public.journal_event.payload` is
compared for equality by SQL predicates, the SDK commit check, and the replay
collision guard. Structural keys (`event_type` is a column, `state.status`,
`node_label`, `node_key`, ids, coordinates) stay clear so every existing SQL
predicate and index keeps working unchanged.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from hashlib import sha256
from typing import Any

from tortoise.envelope_crypto import (
    EnvelopeError,
    get_default_org_cipher,
    is_envelope_text,
)

__all__ = [
    "JOURNAL_PROSE_KEYS",
    "decrypt_column_text",
    "decrypt_journal_payload",
    "decrypt_snapshot_payload",
    "encrypt_column_text",
    "encrypt_journal_payload",
    "encrypt_snapshot_payload",
    "journal_row_key",
]

JOURNAL_PROSE_KEYS = ("content", "quote", "story_arc")
_JOURNAL_TABLE = "journal_event"
_JOURNAL_COLUMN = "payload"
_JOURNAL_EVENT_COLUMN = "payload.event"
_SNAPSHOT_TABLE = "connector_snapshot_rows"
_SNAPSHOT_COLUMN = "normalized_payload_jsonb"


def encrypt_column_text(
    value: str,
    *,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
) -> str:
    """Encrypt a text column when per-org encryption is enabled."""
    if not isinstance(value, str) or value == "":
        return value
    if is_envelope_text(value):
        return value
    cipher = get_default_org_cipher()
    if cipher is None:
        return value
    return cipher.encrypt_text(
        value,
        org_id=org_id,
        graph_id=graph_id,
        table=table,
        row_key=row_key,
        column=column,
    )


def decrypt_column_text(
    value: Any,
    *,
    org_id: str,
    graph_id: str,
    table: str,
    row_key: str,
    column: str,
) -> Any:
    """Decrypt a `tenv1:` text value; legacy plaintext passes through unchanged."""
    if not isinstance(value, str) or not is_envelope_text(value):
        return value
    cipher = get_default_org_cipher()
    if cipher is None:
        raise EnvelopeError(
            f"{table}.{column} holds an encrypted value but per-org encryption "
            "is not configured — refusing to return ciphertext as plaintext"
        )
    return cipher.decrypt_text(
        value,
        org_id=org_id,
        graph_id=graph_id,
        table=table,
        row_key=row_key,
        column=column,
    )


# ── journal payload prose leaves ─────────────────────────────────────────────


def _strip_prose_and_enc(value: Any) -> Any:
    """The structural projection used to derive the journal row key."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key in ("_enc", *JOURNAL_PROSE_KEYS):
                continue
            out[str(key)] = _strip_prose_and_enc(item)
        return out
    if isinstance(value, list):
        return [_strip_prose_and_enc(item) for item in value]
    return value


def journal_row_key(payload: Mapping[str, Any]) -> str:
    """Stable row key from the structural payload (prose leaves excluded)."""
    structural = _strip_prose_and_enc(payload)
    encoded = json.dumps(
        structural, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return "jr:" + sha256(encoded).hexdigest()[:32]


def _has_prose(mapping: Mapping[str, Any]) -> bool:
    if any(
        isinstance(mapping.get(key), str) and mapping.get(key) != ""
        for key in JOURNAL_PROSE_KEYS
    ):
        return True
    nested = mapping.get("event")
    return isinstance(nested, Mapping) and _has_prose(nested)


def _encrypt_mapping_prose(
    mapping: Mapping[str, Any],
    *,
    cipher: Any,
    org_id: str,
    graph_id: str,
    row_key: str,
    column: str,
) -> dict[str, Any]:
    out = dict(mapping)
    prose = {
        key: out.pop(key)
        for key in JOURNAL_PROSE_KEYS
        if isinstance(mapping.get(key), str) and mapping.get(key) != ""
    }
    if prose:
        encoded = json.dumps(prose, sort_keys=True, separators=(",", ":"))
        out["_enc"] = {
            "v": 1,
            "ct": cipher.encrypt_text_deterministic(
                encoded,
                org_id=org_id,
                graph_id=graph_id,
                table=_JOURNAL_TABLE,
                row_key=row_key,
                column=column,
            ),
        }
    nested = mapping.get("event")
    if isinstance(nested, Mapping):
        out["event"] = _encrypt_mapping_prose(
            nested,
            cipher=cipher,
            org_id=org_id,
            graph_id=graph_id,
            row_key=row_key,
            column=_JOURNAL_EVENT_COLUMN,
        )
    return out


def encrypt_journal_payload(
    payload: Mapping[str, Any], *, org_id: str | None, graph_id: str | None
) -> Mapping[str, Any]:
    """Encrypt journal prose leaves when per-org encryption is enabled.

    Structural keys stay untouched. Returns the payload unchanged (and performs
    no key lookup) when there is no prose to encrypt or encryption is disabled.
    """
    if not org_id or graph_id is None:
        return payload
    cipher = get_default_org_cipher()
    if cipher is None or not _has_prose(payload):
        return payload
    rk = journal_row_key(payload)
    return _encrypt_mapping_prose(
        payload,
        cipher=cipher,
        org_id=org_id,
        graph_id=graph_id,
        row_key=rk,
        column=_JOURNAL_COLUMN,
    )


def _decrypt_mapping_prose(
    mapping: Mapping[str, Any],
    *,
    cipher: Any,
    org_id: str,
    graph_id: str,
    row_key: str,
    column: str,
) -> dict[str, Any]:
    out = dict(mapping)
    enc = out.pop("_enc", None)
    if isinstance(enc, Mapping) and isinstance(enc.get("ct"), str):
        plain = cipher.decrypt_text(
            enc["ct"],
            org_id=org_id,
            graph_id=graph_id,
            table=_JOURNAL_TABLE,
            row_key=row_key,
            column=column,
        )
        prose = json.loads(plain)
        if isinstance(prose, dict):
            for key in JOURNAL_PROSE_KEYS:
                if key in prose:
                    out[key] = prose[key]
    nested = mapping.get("event")
    if isinstance(nested, Mapping):
        out["event"] = _decrypt_mapping_prose(
            nested,
            cipher=cipher,
            org_id=org_id,
            graph_id=graph_id,
            row_key=row_key,
            column=_JOURNAL_EVENT_COLUMN,
        )
    return out


def has_journal_encryption(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    if isinstance(payload.get("_enc"), Mapping):
        return True
    nested = payload.get("event")
    return isinstance(nested, Mapping) and isinstance(nested.get("_enc"), Mapping)


def decrypt_journal_payload(
    payload: Any, *, org_id: str | None, graph_id: str | None
) -> Any:
    """Restore prose leaves of an encrypted journal payload (legacy passes through)."""
    if not isinstance(payload, Mapping) or not has_journal_encryption(payload):
        return payload
    if not org_id or graph_id is None:
        raise EnvelopeError(
            "encrypted journal payload needs org_id and graph_id to decrypt"
        )
    cipher = get_default_org_cipher()
    if cipher is None:
        raise EnvelopeError(
            "encrypted journal payload found but per-org encryption is not configured"
        )
    return _decrypt_mapping_prose(
        payload,
        cipher=cipher,
        org_id=org_id,
        graph_id=graph_id,
        row_key=journal_row_key(payload),
        column=_JOURNAL_COLUMN,
    )


# ── connector snapshot payloads ──────────────────────────────────────────────


def encrypt_snapshot_payload(
    payload: Mapping[str, Any] | None, *, org_id: str, external_coordinate: str
) -> dict[str, Any]:
    """Encrypt `connector_snapshot_rows.normalized_payload_jsonb` when enabled."""
    original = dict(payload or {})
    if isinstance(original.get("_enc"), str) and len(original) == 1:
        return original
    cipher = get_default_org_cipher()
    if cipher is None:
        return original
    encoded = json.dumps(original, sort_keys=True, separators=(",", ":"), default=str)
    return {
        "_enc": cipher.encrypt_text(
            encoded,
            org_id=org_id,
            graph_id="",
            table=_SNAPSHOT_TABLE,
            row_key=external_coordinate,
            column=_SNAPSHOT_COLUMN,
        )
    }


def decrypt_snapshot_payload(
    payload: Any, *, org_id: str, external_coordinate: str
) -> Any:
    """Decrypt a snapshot payload wrapper; plaintext rows pass through unchanged."""
    if not isinstance(payload, Mapping):
        return payload
    sealed = payload.get("_enc")
    if not isinstance(sealed, str) or len(payload) != 1:
        return payload
    cipher = get_default_org_cipher()
    if cipher is None:
        raise EnvelopeError(
            "connector_snapshot_rows payload is encrypted but per-org encryption "
            "is not configured"
        )
    return json.loads(
        cipher.decrypt_text(
            sealed,
            org_id=org_id,
            graph_id="",
            table=_SNAPSHOT_TABLE,
            row_key=external_coordinate,
            column=_SNAPSHOT_COLUMN,
        )
    )
