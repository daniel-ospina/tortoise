"""#15103 — `update_knowledge(content=…)` must land in the record too.

The defect: `tortoise_update_knowledge(id, props={content: …})` writes through
`_update_entity`, whose `:Point` branch wrote `content` with a raw map-merge and
journalled no `PointRevised`. Two reads after one write therefore disagreed:

* the update reply echoed the new content beside the CREATION `content_hash` and
  `updatedAt` (the derived fields were never recomputed on this door);
* `get_entity(…, type="point")` answered `servedFrom: "record"` with the
  PREVIOUS content and PREVIOUS `updatedAt`, because the record (the system of
  record, STORAGE-ARCHITECTURE §2.0) never received the revision.

This is one coarse behavioural test against real Postgres + FalkorDB: two
content revisions, each checked for the pure content hash (#2795 D2), the
record-served `get_entity` answer, and an advanced `updatedAt`.
"""
from __future__ import annotations

import hashlib
import os
from contextlib import closing
from unittest import mock

import pytest

from tests.test_9078_record_written_by_production_path import (
    RECORD_DB_ENV,
    _app_role_dsn,
    _ensure_record_schema,
    _new_tenant,
    _seed_tenant,
)
from tortoise import record_writer
from tortoise.embeddings import EMBEDDING_DIM
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384


def _embed(text: str, max_tokens: int = 512):
    """Deterministic content-dependent vector; keeps the test off the network."""
    return [float(len(text))] + [0.25] * (_DIM - 1)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_update_knowledge_content_is_readable_from_the_record_and_rehashed(
        tmp_path, monkeypatch):
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip("psycopg2",
                                   reason="psycopg2-binary is the record's driver")

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    text_a = "alpha content after the first revision"
    text_b = "beta content after the second revision"
    with mock.patch("tortoise.embeddings.compute_embedding", _embed):
        sdk = TortoiseSDK(
            graph_name="test_15103_" + tenant[1].replace("-", "_"),
            event_log_path=str(tmp_path / "journal.jsonl"),
        )
        try:
            with use_record_tenant(*tenant):
                created = sdk._create_point(
                    "statement", "original content", dedup=False)
                pid = created["id"]
                created_at = created["updatedAt"]

                out_a = sdk.update_knowledge(pid, content=text_a)
                assert out_a["content"] == text_a
                assert out_a["content_hash"] == _sha(text_a)
                assert out_a["updatedAt"] > created_at

                cache_a = sdk._get_point(pid)
                assert cache_a["content"] == text_a
                assert cache_a["content_hash"] == _sha(text_a)

                served_a: dict = {}
                rec_a = sdk._get_point(pid, served_out=served_a)
                assert served_a.get("servedFrom") == "record"
                assert rec_a["content"] == text_a, rec_a
                assert rec_a["content_hash"] == _sha(text_a)
                assert rec_a["updatedAt"] == out_a["updatedAt"]

                entity_a = sdk.get_entity(pid)
                assert entity_a.get("servedFrom") == "record"
                assert entity_a["content"] == text_a
                assert entity_a["content_hash"] == _sha(text_a)
                assert entity_a["updatedAt"] == out_a["updatedAt"]

                out_b = sdk.update_knowledge(pid, content=text_b)
                assert out_b["content_hash"] == _sha(text_b)
                assert out_b["content_hash"] != out_a["content_hash"]
                assert out_b["updatedAt"] > out_a["updatedAt"]

                served_b: dict = {}
                rec_b = sdk._get_point(pid, served_out=served_b)
                assert served_b.get("servedFrom") == "record"
                assert rec_b["content"] == text_b, rec_b
                assert rec_b["content_hash"] == _sha(text_b)
                assert rec_b["updatedAt"] == out_b["updatedAt"]

                with closing(psycopg2.connect(dsn)) as check, check.cursor() as cur:
                    cur.execute(
                        "SELECT content, updated_at FROM public.point "
                        "WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                        (*tenant, pid),
                    )
                    row = cur.fetchone()
                assert row == (text_b, out_b["updatedAt"]), row
        finally:
            sdk.close()
