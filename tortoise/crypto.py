"""Encryption helpers for at-rest secrets (#499, #324 follow-up; #17515 dual-read).

Legacy tokens are Fernet (AES-128-CBC + HMAC-SHA256) under the process-wide
``TORTOISE_ENCRYPTION_KEY``. Since Enc-M1 (#17515) writes can instead use the
per-org AES-256-GCM envelope (``tenv1:`` via :mod:`tortoise.column_crypto`) when
``org_id`` is supplied and ``TORTOISE_ORG_ENCRYPTION`` is enabled. Decryption is
dual-read: a ``tenv1:`` value takes the per-org path, any other value the
legacy Fernet path, so existing ciphertext keeps working after a rollout.
"""
from __future__ import annotations

import base64  # noqa: F401
import os

from cryptography.fernet import Fernet, InvalidToken


def _get_key() -> bytes:
    """Return the Fernet key (32 url-safe base64 bytes) from env.

    Raises RuntimeError if unset — fail-fast, never encrypt with a default.
    """
    raw = os.environ.get("TORTOISE_ENCRYPTION_KEY")
    if not raw:
        raise RuntimeError(
            "TORTOISE_ENCRYPTION_KEY not set — required for token encryption. "
            "Generate with: python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\""
        )
    try:
        return raw.encode() if isinstance(raw, str) else raw
    except Exception as e:
        raise RuntimeError(f"Invalid TORTOISE_ENCRYPTION_KEY: {e}")  # noqa: B904


def encrypt_token(
    token: str,
    *,
    org_id: str | None = None,
    graph_id: str = "",
    table: str = "credentials",
    row_key: str | None = None,
    column: str = "credential_enc",
) -> str:
    """Encrypt a secret at rest. Returns url-safe base64 string.

    With `org_id` and per-org encryption enabled this writes a `tenv1:` envelope;
    otherwise it keeps the legacy Fernet format.
    """
    if token is None:
        raise ValueError("Cannot encrypt None")
    if org_id:
        from .column_crypto import encrypt_column_text

        encrypted = encrypt_column_text(
            token,
            org_id=org_id,
            graph_id=graph_id,
            table=table,
            row_key=row_key or org_id,
            column=column,
        )
        if encrypted != token:
            return encrypted
    f = Fernet(_get_key())
    return f.encrypt(token.encode("utf-8")).decode()


def decrypt_token(
    encrypted: str,
    *,
    org_id: str | None = None,
    graph_id: str = "",
    table: str = "credentials",
    row_key: str | None = None,
    column: str = "credential_enc",
) -> str:
    """Decrypt a stored secret (dual-read: per-org envelope or legacy Fernet).

    Raises ValueError on tamper/malformed input.
    """
    if not encrypted:
        raise ValueError("Cannot decrypt empty ciphertext")
    from .envelope_crypto import is_envelope_text

    if is_envelope_text(encrypted):
        if not org_id:
            raise ValueError(
                "Decryption failed — per-org encrypted token requires an org_id"
            )
        from .column_crypto import decrypt_column_text

        try:
            return decrypt_column_text(
                encrypted,
                org_id=org_id,
                graph_id=graph_id,
                table=table,
                row_key=row_key or org_id,
                column=column,
            )
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Decryption failed: {e}")  # noqa: B904
    f = Fernet(_get_key())
    try:
        return f.decrypt(encrypted.encode("utf-8")).decode("utf-8")
    except InvalidToken as e:
        raise ValueError(f"Decryption failed — token tampered or wrong key: {e}")  # noqa: B904
    except Exception as e:
        raise ValueError(f"Decryption failed: {e}")  # noqa: B904


def decrypt_token_for(
    encrypted: str,
    *,
    org_id: str | None = None,
    graph_id: str = "",
    table: str = "credentials",
    row_key: str | None = None,
    column: str = "credential_enc",
) -> str:
    """Call `decrypt_token` with org context only when per-org encryption applies.

    Legacy callers/tests monkeypatch `decrypt_token` with a one-argument double;
    with encryption off (the default) this keeps that call shape unchanged while
    an enabled deployment (or any `tenv1:` value) passes the full AAD context.
    """
    from .envelope_crypto import is_envelope_text, org_encryption_enabled

    if is_envelope_text(encrypted) or (org_id and org_encryption_enabled()):
        return decrypt_token(
            encrypted, org_id=org_id, graph_id=graph_id, table=table,
            row_key=row_key, column=column,
        )
    return decrypt_token(encrypted)
