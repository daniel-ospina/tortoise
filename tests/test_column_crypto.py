"""Tests for Enc-M1 column encryption integration (#17515 PR 2)."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from tortoise import capture_intake as ci
from tortoise import column_crypto as cc
from tortoise import crypto
from tortoise import record_projection as rp
from tortoise import record_read as rr
from tortoise import secret_store as ss
from tortoise import supabase_control as sc
from tortoise.envelope_crypto import (
    EnvelopeError,
    InMemoryOrgKeyRepository,
    OrgEnvelopeCipher,
    is_envelope_text,
    use_org_cipher,
)


def _cipher(repo: InMemoryOrgKeyRepository | None = None) -> OrgEnvelopeCipher:
    env = {ss.ORG_MASTER_KEY_ENV: base64.b64encode(b"\x11" * 32).decode()}
    return OrgEnvelopeCipher(
        repository=repo or InMemoryOrgKeyRepository(),
        provider=ss.EnvKeyWrappingProvider(env),
    )


# ── deterministic journal envelopes ─────────────────────────────────────────


def test_deterministic_envelope_is_stable_and_aad_bound():
    cipher = _cipher()
    ctx = dict(org_id="org1", graph_id="g1", table="journal_event",
               row_key="jr:abc", column="payload")
    a = cipher.encrypt_text_deterministic("same prose", **ctx)
    b = cipher.encrypt_text_deterministic("same prose", **ctx)
    assert a == b and a.startswith("tenv1:")
    assert cipher.decrypt_text(a, **ctx) == "same prose"
    c = cipher.encrypt_text_deterministic("same prose", **{**ctx, "row_key": "jr:other"})
    assert c != a
    with pytest.raises(InvalidTag):
        cipher.decrypt_text(a, **{**ctx, "row_key": "jr:other"})


# ── journal payload prose leaves ────────────────────────────────────────────


def test_journal_payload_encrypts_prose_keeps_structure_and_is_deterministic():
    cipher = _cipher()
    payload = {
        "id": "p1",
        "content": "secret prose",
        "quote": "verbatim quote",
        "story_arc": "arc words",
        "state": {"status": "archived"},
        "node_key": "p1",
    }
    with use_org_cipher(cipher):
        enc = cc.encrypt_journal_payload(payload, org_id="org1", graph_id="g1")
        assert "content" not in enc and "quote" not in enc and "story_arc" not in enc
        assert enc["id"] == "p1"
        assert enc["state"] == {"status": "archived"}
        assert enc["node_key"] == "p1"
        assert enc["_enc"]["ct"].startswith("tenv1:")
        raw = json.dumps(enc)
        assert "secret prose" not in raw and "verbatim quote" not in raw
        assert cc.encrypt_journal_payload(payload, org_id="org1", graph_id="g1") == enc
        assert cc.decrypt_journal_payload(enc, org_id="org1", graph_id="g1") == payload
        cipher.encrypt_text("x", org_id="org2", graph_id="g1", table="t",
                            row_key="r", column="c")
        with pytest.raises(InvalidTag):
            cc.decrypt_journal_payload(enc, org_id="org2", graph_id="g1")


def test_journal_payload_nested_event_prose_and_structural_only_noop():
    cipher = _cipher()
    repo = InMemoryOrgKeyRepository()
    cipher_empty = _cipher(repo)
    structural = {"id": "x", "state": {"status": "live"}, "node_key": "x"}
    with use_org_cipher(cipher_empty):
        assert cc.encrypt_journal_payload(structural, org_id="o", graph_id="g") is structural
        assert repo.load_active("o") is None

    nested = {
        "id": "e1",
        "event": {
            "id": "e2",
            "content": "nested prose",
            "state": {"status": "live"},
        },
    }
    with use_org_cipher(cipher):
        enc = cc.encrypt_journal_payload(nested, org_id="org1", graph_id="g1")
        assert "content" not in enc["event"]
        assert enc["event"]["state"] == {"status": "live"}
        assert isinstance(enc["event"]["_enc"], dict)
        assert cc.decrypt_journal_payload(enc, org_id="org1", graph_id="g1") == nested


def test_journal_payload_legacy_plaintext_passes_through_and_enabled_mismatch_fails():
    cipher = _cipher()
    legacy = {"id": "p1", "content": "legacy clear text", "state": {"status": "live"}}
    with use_org_cipher(None):
        assert cc.decrypt_journal_payload(legacy, org_id="o", graph_id="g") is legacy
        assert cc.encrypt_journal_payload(legacy, org_id="o", graph_id="g") is legacy
    with use_org_cipher(cipher):
        enc = cc.encrypt_journal_payload(legacy, org_id="o", graph_id="g")
        assert cc.decrypt_journal_payload(enc, org_id="o", graph_id="g") == legacy
    with use_org_cipher(None), pytest.raises(EnvelopeError):
        cc.decrypt_journal_payload(enc, org_id="o", graph_id="g")


def test_journal_payload_through_record_projection_wrapper():
    cipher = _cipher()
    record = {"type": "PointAdded", "id": "p1", "content": "secret point text",
              "ts": "2026-12-27T00:00:00Z"}
    with use_org_cipher(cipher):
        raw = rp.journal_payload(record, org_id="org1", graph_id="g1")
        assert "secret point text" not in raw
        decoded = json.loads(raw)
        assert decoded["id"] == "p1"
        assert "_enc" in decoded
        restored = cc.decrypt_journal_payload(decoded, org_id="org1", graph_id="g1")
        assert restored["content"] == "secret point text"
    with use_org_cipher(None):
        plain = json.loads(rp.journal_payload(record, org_id="org1", graph_id="g1"))
        assert plain["content"] == "secret point text"


# ── connector snapshot payloads ─────────────────────────────────────────────


def test_snapshot_payload_roundtrip_and_legacy():
    cipher = _cipher()
    payload = {"count": 99, "email": "secret@example.com"}
    with use_org_cipher(cipher):
        enc = cc.encrypt_snapshot_payload(
            payload, org_id="org1", external_coordinate="coord-1"
        )
        assert set(enc) == {"_enc"}
        assert "secret@example.com" not in json.dumps(enc)
        assert cc.decrypt_snapshot_payload(
            enc, org_id="org1", external_coordinate="coord-1"
        ) == payload
        with pytest.raises(InvalidTag):
            cc.decrypt_snapshot_payload(enc, org_id="org1", external_coordinate="coord-2")
        # Legacy/plaintext rows pass through untouched.
        assert cc.decrypt_snapshot_payload(
            payload, org_id="org1", external_coordinate="coord-1"
        ) == payload
    with use_org_cipher(None):
        assert cc.encrypt_snapshot_payload(
            payload, org_id="org1", external_coordinate="coord-1"
        ) == payload
        with pytest.raises(EnvelopeError):
            cc.decrypt_snapshot_payload(
                enc, org_id="org1", external_coordinate="coord-1"
            )


def test_snapshot_row_insert_encrypts_payload_when_enabled():
    class CaptureCP:
        def __init__(self):
            self.body = None

        def query(self, table, *, select=None, filters=None, method="GET",
                  json_body=None, order=None, limit=None, timeout=None):
            self.body = json_body
            return [dict(json_body, row_id="row-1")]

        def query_with_total(self, table, **kwargs):
            return self.query(table, **kwargs), 1

    cp = CaptureCP()
    cipher = _cipher()
    with use_org_cipher(cipher):
        row = sc.snapshot_row_insert(
            cp, run_id="run-1", org_id="org1", connector_id="conn-1",
            provider="stripe", entity_kind="charge", external_coordinate="ch_1",
            effective_at="2026-12-27T00:00:00Z",
            normalized_payload_jsonb={"amount": 123, "email": "x@example.com"},
        )
        sealed = row["normalized_payload_jsonb"]
        assert set(sealed) == {"_enc"}
        assert "x@example.com" not in json.dumps(sealed)
        assert cc.decrypt_snapshot_payload(
            sealed, org_id="org1", external_coordinate="ch_1"
        ) == {"amount": 123, "email": "x@example.com"}
    with use_org_cipher(None):
        row = sc.snapshot_row_insert(
            cp, run_id="run-1", org_id="org1", connector_id="conn-1",
            provider="stripe", entity_kind="charge", external_coordinate="ch_1",
            effective_at="2026-12-27T00:00:00Z",
            normalized_payload_jsonb={"amount": 123},
        )
        assert row["normalized_payload_jsonb"] == {"amount": 123}


# ── narrative column ────────────────────────────────────────────────────────


def test_narrative_write_encrypts_and_read_decrypts(monkeypatch):
    cipher = _cipher()
    record = {"type": "SessionNarrated", "id": "sess-1", "session_id": "sess-1",
              "ts": "2026-12-27T00:00:00Z",
              "story_arc": "the session narrative prose"}
    with use_org_cipher(cipher):
        statements = rp._narrative_statements(record, "org1", "g1")
        assert len(statements) == 1
        params = statements[0].params
        stored = params[3]
        assert is_envelope_text(stored)
        assert "narrative prose" not in stored

        monkeypatch.setattr(rr, "_narrative_row",
                            lambda conn, org_id, graph_id, sid: (stored, None, None, 2))
        monkeypatch.setattr(rr, "_turns", lambda conn, org_id, graph_id, sid: ())
        text = rr.session_text(object(), org_id="org1", graph_id="g1", session_id="sess-1")
        assert text is not None
        assert text.narrative == "the session narrative prose"

        # Legacy plaintext narrative stays readable with encryption enabled.
        monkeypatch.setattr(rr, "_narrative_row",
                            lambda conn, org_id, graph_id, sid: ("legacy arc", None, None, 2))
        text = rr.session_text(object(), org_id="org1", graph_id="g1", session_id="sess-1")
        assert text is not None and text.narrative == "legacy arc"
    with use_org_cipher(None):
        statements = rp._narrative_statements(record, "org1", "g1")
        assert statements[0].params[3] == "the session narrative prose"
        monkeypatch.setattr(rr, "_narrative_row",
                            lambda conn, org_id, graph_id, sid: (stored, None, None, 2))
        with pytest.raises(EnvelopeError):
            rr.session_text(object(), org_id="org1", graph_id="g1", session_id="sess-1")


# ── staged capture bodies ───────────────────────────────────────────────────


def test_staged_capture_body_encrypts_at_rest_and_dual_reads(tmp_path):
    cipher = _cipher()
    payload = {"turns": [{"role": "user", "content": "very secret turn"}]}
    with use_org_cipher(cipher):
        path, sha = ci.stage_body(
            str(tmp_path), item_id="item-1", org_id="org1", graph="g",
            session_id="sess-1", enqueued_at=1.0, payload=payload,
            graph_id="g1",
        )
        raw = Path(path).read_text()
        assert "very secret turn" not in raw
        header, _sep, body = raw.partition("\n")
        assert "item-1" in header and "graph_id" in header
        assert body.startswith("tenv1:")
        meta = ci.read_staged_meta(path)
        assert meta["org_id"] == "org1" and meta["item_id"] == "item-1"
        assert ci.read_staged_body(path, sha) == payload

        # Legacy plaintext staged body still reads when encryption is enabled.
        legacy = json.dumps(ci._envelope_header(
            item_id="item-2", org_id="org1", graph="g", session_id="s2",
            enqueued_at=1.0, graph_id="g1"), separators=(",", ":"),
            sort_keys=True) + "\n" + json.dumps(payload, separators=(",", ":"))
        legacy_path = tmp_path / "org1" / "item-2.body"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(legacy)
        legacy_sha = hashlib.sha256(legacy.encode("utf-8")).hexdigest()
        assert ci.read_staged_body(str(legacy_path), legacy_sha) == payload
    with use_org_cipher(None):
        path2, sha2 = ci.stage_body(
            str(tmp_path), item_id="item-3", org_id="org1", graph="g",
            session_id="sess-3", enqueued_at=1.0, payload=payload,
            graph_id="g1",
        )
        assert "very secret turn" in Path(path2).read_text()
        assert ci.read_staged_body(path2, sha2) == payload


# ── credential tokens dual-read ─────────────────────────────────────────────


def test_token_encryption_dual_reads_per_org_and_legacy(monkeypatch):
    key = base64.urlsafe_b64encode(b"\x22" * 32).decode()
    monkeypatch.setenv("TORTOISE_ENCRYPTION_KEY", key)
    cipher = _cipher()
    with use_org_cipher(cipher):
        per_org = crypto.encrypt_token(
            "gho_secret", org_id="org1", table="organizations",
            column="github_token_enc",
        )
        assert is_envelope_text(per_org)
        assert crypto.decrypt_token(
            per_org, org_id="org1", table="organizations",
            column="github_token_enc",
        ) == "gho_secret"
        with pytest.raises(ValueError):
            crypto.decrypt_token(per_org)
        legacy = crypto.encrypt_token("legacy-secret")
        assert not is_envelope_text(legacy)
        assert crypto.decrypt_token(legacy) == "legacy-secret"
        assert crypto.decrypt_token(
            legacy, org_id="org1", table="organizations", column="github_token_enc"
        ) == "legacy-secret"
    with use_org_cipher(None):
        plain_legacy = crypto.encrypt_token(
            "still-legacy", org_id="org1", table="organizations",
            column="github_token_enc",
        )
        assert not is_envelope_text(plain_legacy)
        assert crypto.decrypt_token(plain_legacy) == "still-legacy"


# ── org purge crypto-shredding ──────────────────────────────────────────────


def test_purge_org_control_plane_destroys_keys_and_evicts_cache():
    from tests.fake_control_plane import FakeControlPlane

    cp = FakeControlPlane()
    cp.seed("organizations", [{"id": "org_1", "name": "n"}])
    cipher = _cipher()
    with use_org_cipher(cipher):
        cipher.encrypt(b"x", org_id="org_1", graph_id="g", table="t",
                       row_key="r", column="c")
        assert len(cipher.cache) == 1
        sc.purge_org_control_plane(cp, "org_1")
        assert ("destroy_org_encryption_keys", {"p_org_id": "org_1"}) in cp.rpc_calls
        assert ("purge_org_record", {"p_org_id": "org_1"}) in cp.rpc_calls
        assert len(cipher.cache) == 0
        assert all(r["id"] != "org_1" for r in cp.tables.get("organizations", []))


# ── control-plane key repository seam ───────────────────────────────────────


class _RepoCP:
    def __init__(self):
        self.rows: list[dict] = []

    def query(self, table, *, select=None, filters=None, method="GET",
              json_body=None, limit=None, **kwargs):
        if table != "org_encryption_keys":
            return []
        out = list(self.rows)
        for col, op, val in filters or []:
            if op == "eq":
                out = [r for r in out if r.get(col) == val]
        return out[: (limit or len(out))]

    def rpc_value(self, fn, body=None):
        if fn == "create_org_encryption_key":
            active = [r for r in self.rows
                      if r["org_id"] == body["p_org_id"] and r["status"] == "active"]
            if active:
                return active[0]
            version = max([r["key_version"] for r in self.rows
                           if r["org_id"] == body["p_org_id"]], default=0) + 1
            row = {
                "org_id": body["p_org_id"], "key_version": version,
                "status": "active", "kms_provider": body["p_kms_provider"],
                "kms_key_uri": body["p_kms_key_uri"],
                "wrapped_dek": body["p_wrapped_dek"],
                "dek_fingerprint": body["p_dek_fingerprint"],
            }
            self.rows.append(row)
            return row
        if fn == "destroy_org_encryption_keys":
            count = 0
            for r in self.rows:
                if r["org_id"] == body["p_org_id"] and r["status"] != "destroyed":
                    r["status"] = "destroyed"
                    r["wrapped_dek"] = ""
                    count += 1
            return count
        return None


def test_control_plane_repository_create_load_destroy():
    cp = _RepoCP()
    from tortoise.envelope_crypto import ControlPlaneOrgKeyRepository

    repo = ControlPlaneOrgKeyRepository(cp)
    assert repo.load_active("org1") is None
    from tortoise.envelope_crypto import dek_fingerprint

    dek = b"\x33" * 32
    created = repo.create_active(
        "org1", wrapped_dek=b"\x01\x02\x03", kms_provider="env",
        kms_key_uri="env:abcd1234", dek_fingerprint=dek_fingerprint(dek),
    )
    assert created.key_version == 1 and created.wrapped_dek == b"\x01\x02\x03"
    assert repo.load_active("org1") == created
    assert repo.load_key("org1", 1) == created
    # A repeat create returns the existing active row (no duplicate version).
    again = repo.create_active(
        "org1", wrapped_dek=b"\x09", kms_provider="env",
        kms_key_uri="env:other", dek_fingerprint=dek_fingerprint(dek),
    )
    assert again.key_version == 1 and again.wrapped_dek == b"\x01\x02\x03"
    assert repo.destroy_org("org1") == 1
    destroyed = repo.load_key("org1", 1)
    assert destroyed is not None and destroyed.status == "destroyed"
    assert destroyed.wrapped_dek == b""
    assert repo.load_active("org1") is None
