#!/usr/bin/env python3
"""Idempotent online batched backfill for `public.point.search_tsv`.

Populates `search_tsv` on existing `public.point` rows where `search_tsv IS NULL`
in bounded, short-lived transactions so production reads/writes are never
blocked, and optionally runs `VACUUM ANALYZE public.point` to refresh the
visibility map for `idx_point_vector_coverage` Index-Only Scans.

Operational note: when `idx_point_embedding_vec_hnsw` is attached on a memory-
constrained Postgres instance, updating `search_tsv` on densely packed heap
pages forces non-HOT tuple updates that re-insert every updated row into the
HNSW graph (~500+ ms/row measured on a 256 MB shared_buffers host). Test with
`--batch-size 10 --max-batches 1` first, and avoid large in-place sweeps while
HNSW is attached on small instances (the bounded lexical RPCs already fall back
to the expression GIN index for NULL `search_tsv` rows).

Safe to re-run or interrupt at any time. Never prints DSNs or credentials.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard (#5128)
    raise SystemExit(
        f"tools/backfill_point_search_tsv.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/backfill_point_search_tsv.py`"
    )

import argparse
import os
import time

BACKFILL_BATCH_SQL = """
WITH batch AS (
    SELECT org_id, graph_id, node_key
    FROM public.point
    WHERE search_tsv IS NULL
    LIMIT %s
)
UPDATE public.point AS p
SET search_tsv = pg_catalog.to_tsvector(
    'simple'::pg_catalog.regconfig,
    coalesce(p.content, '') || ' ' || coalesce(p.search_keys, '')
    || ' ' || coalesce(p.quote, '')
    || ' ' || coalesce(p.props->>'_aliasText', '')
)
FROM batch AS b
WHERE p.org_id = b.org_id
  AND p.graph_id = b.graph_id
  AND p.node_key = b.node_key
"""

COUNT_NULL_SQL = "SELECT count(*) FROM public.point WHERE search_tsv IS NULL"


def _resolve_dsn(dsn_env: str | None) -> str:
    candidates = [dsn_env] if dsn_env else ["SUPABASE_DB_URL", "TORTOISE_RECORD_DSN", "DATABASE_URL"]
    for name in candidates:
        if not name:
            continue
        val = (os.environ.get(name) or "").strip()
        if val:
            return val
    raise SystemExit(
        f"No PostgreSQL DSN found in environment ({', '.join(c for c in candidates if c)})."
    )


def run_backfill(
    dsn: str,
    *,
    batch_size: int = 5000,
    max_batches: int = 0,
    sleep_ms: int = 50,
    statement_timeout_s: int = 30,
    org_id: str | None = None,
    vacuum: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
    import psycopg

    if batch_size <= 0:
        raise ValueError("batch_size must be > 0")
    total_updated = 0
    batches = 0
    t0 = time.monotonic()

    def _scope_tx(cur) -> None:
        if org_id:
            cur.execute("SELECT set_config('app.current_org_id', %s, true)", (org_id,))

    with psycopg.connect(dsn, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            _scope_tx(cur)
            cur.execute(COUNT_NULL_SQL)
            initial_nulls = int(cur.fetchone()[0])
        conn.commit()
        print(f"[backfill_point_search_tsv] initial_null_rows={initial_nulls}", flush=True)

        if dry_run:
            return {"initial_nulls": initial_nulls, "updated": 0, "batches": 0, "remaining": initial_nulls}

        while True:
            if max_batches > 0 and batches >= max_batches:
                break
            b_t0 = time.monotonic()
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL statement_timeout = '{int(statement_timeout_s)}s'")
                _scope_tx(cur)
                cur.execute(BACKFILL_BATCH_SQL, (batch_size,))
                updated = int(cur.rowcount or 0)
            conn.commit()
            if updated <= 0:
                break
            batches += 1
            total_updated += updated
            elapsed_ms = (time.monotonic() - b_t0) * 1000.0
            if batches == 1 or batches % 10 == 0 or updated < batch_size:
                print(
                    f"[backfill_point_search_tsv] batch={batches} updated={updated} "
                    f"total_updated={total_updated} batch_ms={elapsed_ms:.1f}",
                    flush=True,
                )
            if updated < batch_size:
                break
            if sleep_ms > 0:
                time.sleep(sleep_ms / 1000.0)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            _scope_tx(cur)
            cur.execute(COUNT_NULL_SQL)
            remaining = int(cur.fetchone()[0])
        conn.commit()

    if vacuum:
        v_t0 = time.monotonic()
        print("[backfill_point_search_tsv] running VACUUM ANALYZE public.point ...", flush=True)
        with psycopg.connect(dsn, autocommit=True) as vconn, vconn.cursor() as cur:
            cur.execute("SET statement_timeout = '10min'")
            cur.execute("VACUUM ANALYZE public.point")
        print(
            f"[backfill_point_search_tsv] VACUUM ANALYZE complete in {time.monotonic() - v_t0:.1f}s",
            flush=True,
        )

    print(
        f"[backfill_point_search_tsv] done batches={batches} total_updated={total_updated} "
        f"remaining={remaining} total_s={time.monotonic() - t0:.1f}",
        flush=True,
    )
    return {
        "initial_nulls": initial_nulls,
        "updated": total_updated,
        "batches": batches,
        "remaining": remaining,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Batched backfill for public.point.search_tsv")
    parser.add_argument("--batch-size", type=int, default=5000, help="Rows updated per transaction")
    parser.add_argument("--max-batches", type=int, default=0, help="Stop after N batches (0 = until done)")
    parser.add_argument("--sleep-ms", type=int, default=50, help="Pause between batches in ms")
    parser.add_argument("--statement-timeout-s", type=int, default=30, help="Per-batch statement_timeout in seconds")
    parser.add_argument("--dsn-env", default=None, help="Env var holding the Postgres DSN")
    parser.add_argument("--org-id", default=None, help="Optional org_id for RLS-scoped app-role connections")
    parser.add_argument("--vacuum", action="store_true", help="Run VACUUM ANALYZE public.point after backfill")
    parser.add_argument("--dry-run", action="store_true", help="Only count NULL search_tsv rows")
    args = parser.parse_args(argv)
    dsn = _resolve_dsn(args.dsn_env)
    run_backfill(
        dsn,
        batch_size=args.batch_size,
        max_batches=args.max_batches,
        sleep_ms=args.sleep_ms,
        statement_timeout_s=args.statement_timeout_s,
        org_id=args.org_id,
        vacuum=args.vacuum,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
