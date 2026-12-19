"""#16917 item 3 — no user query/answer/prose in INFO logs.

A caught exception can quote the value it rejected. These tests drive the
search-leg fallback and the ranking identity-fold fallback with an exception
message that quotes a sentinel query, and assert the emitted log records never
carry the sentinel (the class name is still logged for diagnosis).
"""
from __future__ import annotations

import logging

from tortoise import ranking, search_engine
from tortoise.security import scrub_error_for_log, scrub_log_text

SENTINEL = "SENTINEL-USER-QUERY-PROSE"


class _RaisingGraph:
    def query(self, *args, **kwargs):
        raise RuntimeError(f"statement failed for value {SENTINEL!r}")


def test_scrub_helpers_remove_named_secrets_and_keep_class():
    exc = RuntimeError(f"bad value {SENTINEL} on column q")
    scrubbed = scrub_error_for_log(exc, SENTINEL)
    assert SENTINEL not in scrubbed
    assert scrubbed.startswith("RuntimeError:")
    assert scrub_log_text(f"echo {SENTINEL}", SENTINEL) == "echo [redacted]"


def test_fts_leg_fallback_logs_no_query_prose(caplog):
    def pg_text(*args, **kwargs):
        raise RuntimeError(f"row rejected for query {SENTINEL}")

    with caplog.at_level(logging.INFO):
        rows = search_engine.run_fts_query(
            _RaisingGraph(), SENTINEL, pg_text=pg_text)
    assert rows == []
    records = [r for r in caplog.records
               if r.name == "tortoise.search_engine"]
    assert any("RuntimeError:" in (r.getMessage() or "") for r in records)
    assert SENTINEL not in "\n".join(r.getMessage() for r in caplog.records)


def test_ranking_identity_fold_fallback_logs_no_query(monkeypatch, caplog):
    def boom(_name):
        raise RuntimeError(f"fold rejected {SENTINEL}")

    monkeypatch.setattr(
        "tortoise.entity_resolver.normalize_entity_name", boom)
    with caplog.at_level(logging.INFO):
        matched = ranking._identity_match({"name": "Researcher"}, SENTINEL)
    assert matched is False
    assert SENTINEL not in "\n".join(r.getMessage() for r in caplog.records)
    assert any("identity fold failed" in r.getMessage() for r in caplog.records)
