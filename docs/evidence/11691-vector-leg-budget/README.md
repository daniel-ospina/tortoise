---
title: "The record's write-side vector maintenance, priced (#11691)"
type: evidence
domain: platform
doc_status: live
created: 2026-11-17
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: search
aboutObjects: "#11691, #11642, #4051, pgvector, public.point, product/pricing.json"
---

# #11691 — what the generated column and the HNSW indexes cost on EVERY record write

`supabase/migrations/20261109000001_record_embedding_vector.sql` (`#11642`,
`#4051` V1) added a `GENERATED ALWAYS … STORED` `embedding_vec vector(384)` column
to `public.point` / `public.source` / `public.event` and three HNSW indexes.
**That cost is paid on every record write from the day the migration is applied —
armed or not.** It is not gated on `TORTOISE_RECORD_VECTOR_LEG`, on the cutover,
or on anything an operator can switch off, and until `#11691` it had never been
priced: `docs/evidence/11642-vector-move/README.md` prices the BUILD (4.0–4.2 s
for the index at 20k rows, 6.9 s for the generated-column rewrite) and nothing
about the ongoing line.

This file is that line. Every dollar, byte and millisecond below is arithmetic on
[`measurement.json`](./measurement.json), produced by
[`tools/record_vector_write_cost_11691.py`](../../../tools/record_vector_write_cost_11691.py);
re-derive rather than trust — the run command is at the bottom.

⚠️ **Provenance, stated precisely (second review, finding 2).** *Most* figures below are
**fields** of the artifact. Three are not, and each is named where it appears rather than
implied to be a field:

- **27,813** (`public.point` rows carrying `embedding_vec`) is a **QUOTED INPUT** — the live
  record's own count from the issue, in no artifact field, and nothing here depends on it.
- **69.0 MB / 1.9 MB**, the two "of which" rows of the volume table, are a **DERIVED SPLIT**
  of the one field that does exist (`production_index_bytes`), apportioned by the measured
  shape's own index sizes:

  ```text
  production_index_bytes × scale.indexes[<index>] / scale.index_bytes
  70,833,683 × 40,968,192 / 42,074,112 = 68,971,816.33 B → 68,971,816 B = 69.0 MB   (HNSW)
  70,833,683 ×  1,105,920 / 42,074,112 =  1,861,866.67 B →  1,861,867 B =  1.9 MB   (point_pkey)
  ```

  (rounded to the nearest byte; a floor division gives 1,861,866 for the second, and either
  rounds to the same 1.9 MB)

  They are arithmetic on committed fields, not fields of their own — and the shape they
  split is the MEASURED one (an `id`-only primary key), so both halves are a **FLOOR**.

```text
date       2026-11-17T03:19:15Z
server     PostgreSQL 16.16 (Debian 16.16-1.pgdg12+1), pgvector 0.8.7
image      pgvector/pgvector:pg16 (throwaway container, one run)
corpus     50 centroids + gaussian noise, 384-d, STORED AS THE RECORD STORES IT
           (`jsonb` — 3,608 B of text/row on average, `corpus.text_bytes_per_row_mean`
           = 3,607.3 over the 1,200 rows the write phase consumes, not pgvector's 1,536 B)
shapes     point_plain      the record's columns, no generated column, no index
           point_gen_only   + `embedding_vec` GENERATED … STORED   (no index)
           point            + `embedding_vec` and the HNSW index   (= production)
           ⚠️ `… INCLUDING GENERATED` copies the GENERATED expression but NOT the
           primary key, so `point` carries `point_pkey` and the two controls carry
           no index at all — every index figure below is net of that split (§1.5)
host       macOS-27.0 arm64, loadavg 45.7 / 45.3 / 50.4 at the start
```

⛔ **TWO METHOD CHOICES THAT DECIDE WHETHER THE NUMBERS MEAN ANYTHING**, both
because this box runs a fleet:

1. **Every timing is the statement's OWN execution time**, read from
   `EXPLAIN (ANALYZE, FORMAT JSON)` → `Execution Time`. Not client wall clock: a
   measured `SELECT 1` round trip on this box is ~6 ms of pure scheduling, and the
   `COMMIT` fsync is the storage layer's cost, not the index's.
2. **The three shapes are INTERLEAVED and the deltas are PAIRED per round**: each
   round writes a small batch into all three, the round's median per shape is
   taken, and the reported delta is a percentile of *(shape − next-cheaper shape)*
   over those rounds. A sequential run would attribute a load spike to whichever
   table was being measured when it landed. The unpaired percentile differences are
   in the artifact too, next to the plain shape's own p95 — the honest reading of
   the unpaired p95 is "≈68 ms of which ≈3 ms is this box's noise floor".

## 1. ms added per record write

| shape | p50 at 1,200 rows | p50 at 20,220 rows (production-sized) |
|---|---|---|
| `point_plain` — no vector column, no index | 0.293 ms | 0.272 ms |
| `point_gen_only` — generated column, no index | 0.667 ms | 0.611 ms |
| `point` — generated column **+ HNSW** (production) | 3.006 ms | 6.090 ms |

**Paired attribution** (median over interleaved rounds; the load-robust figure):

| added cost | at 1,200 rows | at 20,220 rows |
|---|---|---|
| the generated column (`record_embedding_vector` + the stored vector) | **+0.375 ms** | **+0.303 ms** |
| the HNSW maintenance | **+2.367 ms** | **+3.721 ms** |
| **both** (p50) | **+2.758 ms** | **+3.987 ms** |
| both (p95) | +6.168 ms | +23.483 ms |

⚠️ **Read the p50 as the cost and the p95 as an upper bound, not as a latency.**
The plain insert's own p95 on this host is 3.0–3.2 ms against a 0.27 ms p50 — the
tail is scheduler preemption on a box at load ~48, not insert work. The paired p95
is reported because the column belongs in the record; it is not evidence of a
6–23 ms insert.

**HNSW's insert cost grows with the graph it inserts into**, which is why both
populations are shown: +2.37 ms into a 1,200-row graph, +3.72 ms into a 20,220-row
one. Production is the second column.

## 2. Bytes per 1,000 writes

Measured as size deltas over exactly the writes the timings above describe:

| component | bytes per 1,000 writes | per write |
|---|---|---|
| the HNSW index (`idx_point_embedding_vec_hnsw`) | **2,054,827** | 2,055 B |
| the primary key's own index (`point_pkey`) | **75,093** | 75 B |

⛔ **`point_pkey` HERE IS THE STAND-IN'S KEY, ONE COLUMN WIDE** (#11691 review,
findings 1–2). The harness builds its own `point` (`tools/record_vector_write_cost_11691.py`,
`build_schema`): `id text PRIMARY KEY`, no `idx_point_scope`, no
`idx_point_graph_tier`. Production's `public.point` has a THREE-column key
(`PRIMARY KEY (org_id, graph_id, node_key)`,
`supabase/migrations/20261012000003_record_epistemic.sql:118`) plus those two
btrees (`:148`, `supabase/migrations/20261029000001_record_point_cache_tier.sql:103`).
So **75 B/write is a FLOOR on a composite key's growth, not production's
per-write key cost**, and "the indexes, all" below means all of the *measured
shape's* two indexes, not of `public.point`.
| the generated column's payload (vector + heap tuple) | **1,945,600** | 1,946 B |
| **total** | **4,075,520** | 4,076 B |

⛔ **THE THREE ROWS ARE SPLIT BECAUSE THE CONTROLS DO NOT CARRY A PRIMARY KEY**
(#11691 review F2). `point_gen_only` / `point_plain` are derived with `LIKE …`,
which copies no primary key, so `point` holds `point_pkey` (90,112 B at 1,200
writes) and the controls hold no index at all: a single "all index bytes of
`point` minus the controls' zero" figure is **2,129,920 B/1,000** and charges the
pkey's growth to the HNSW index. The HNSW row above is therefore read from that
index's OWN byte count in `measurement.json`'s `indexes` map, and
`primary_key_bytes_per_1000_writes` reports the remainder — the total is
unchanged, only its attribution is now auditable
(`2,054,826.7 + 75,093.3 = 2,129,920.0`).

The index figure reproduces as a STOCK too, which is the cross-check that matters:
built to **20,000 rows** the index is **40,968,192 B = 39.07 MiB**, and `#11642`
independently measured **39 MB** for the same index at the same base — two
measurements, one number.

## 3. At current production volume, in `product/pricing.json`'s units

Production, 2026-11-16 (`#11691`): **33,671** `public.point` rows, 27,813 carrying
`embedding_vec`. Sizes below are the measured bytes/row × that row count (an HNSW
graph's size is linear in rows at fixed `M`; the derivation is a field in the
artifact, with its inputs). ⚠️ **27,813 is a QUOTED INPUT, not a figure this
measurement derived** — it is the live record's own count from the issue and
appears in no artifact field, because nothing here depends on it (the
extrapolation uses the total row count). The derived figures are 33,671 and the
bytes below.

| quantity at 33,671 rows | value |
|---|---|
| the vector payload + index (total relation) | **233.4 MB** |
| the indexes, all — of the MEASURED SHAPE (`idx_point_embedding_vec_hnsw` + its `id`-only `point_pkey`) | **70.8 MB** |
| of which the HNSW index's own bytes (derived split, see above) | **69.0 MB** |
| of which `point_pkey` (derived split, see above) | **1.9 MB** |
| monthly, at the customer-facing `overage_price_usd_per_gb_month` (**$0.30/GB-month**) | **$0.070/month** |

> ⛔ **The COST-BASIS half of this pricing is not shown here** (`#15536`). What the storage costs
> US per GB-month is internal business material: it moved out of `product/pricing.json` and into
> the private company repo (`finance-accounting/model/pricing-cost-basis.md`), and restating it in
> a public evidence bundle is the same disclosure with an extra step. This bundle prices the
> measurement at the **published** rate; `measurement.json` still records the basis the run was
> taken with (`pricing.cost_basis_usd_per_gb_month`, a snapshot of a real run, which is what the
> pin re-derives against and what makes `--recompute` possible without re-measuring).
>
> ⚠️ **That recorded value is the Postgres vendor's PUBLISHED LIST RATE, not a derived basis, and
> it is deliberately public** (`#15605`): the vendor prints `$0.125 / GB / month` on its rate card,
> so publishing it discloses nothing of ours. What is withheld is the figure *we* derive — the
> provisioned-RAM rate carried through pack density, the margins, the comparables anchor. **Do not
> "fix" `cost_basis_usd_per_gb_month` away:** deleting it reddens
> `tests/test_11691_vector_leg_budget.py`, which re-derives this artifact's money half from the
> recorded rate, and removes the frozen snapshot `--recompute` is defined against.

**The FLOW**, at the write volumes `pricing.json` itself publishes per tier
(`included_write_ops_per_month`), priced at the **published** overage rate:

| tier | writes/month | $/month (overage, $0.30/GB-mo) |
|---|---|---|
| anon | 1,000 | $0.0012 |
| free / solo | 10,000 | $0.0122 |
| pro | 50,000 | $0.0611 |
| team | 200,000 | $0.2445 |

> The per-tier **cost-basis** column that used to sit beside that one is gone with `#15536`: it is
> per-tier COGS, which `CONTRIBUTING.md` classifies as private. ⚠️ **It is not gone from this
> DIRECTORY** — `measurement.json` records it, and the per-tier cost-basis figures it was computed
> from, because that artifact is the run's own input and the pin re-derives its money from them.
> The cost basis itself is `pricing-cost-basis.md` in the private company repo; the recorded values
> here are a frozen snapshot of one run, not a live figure to quote.

**The TIME**, in the unit `pricing.json` bills on — `overage_unit: write_ops`,
$5.00 per 10,000 operations. The index does **not** change the number of write ops
billed (the price is per operation, not per millisecond); what it consumes is
capacity. At the measured **+3.987 ms p50 per write**:

| tier | writes/month | extra DB time per month |
|---|---|---|
| free / solo | 10,000 | **39.9 s** |
| pro | 50,000 | **199 s (3.3 min)** |
| team | 200,000 | **797 s (13.3 min)** |

## 4. What this does NOT measure — named, not implied

- **`source` and `event` writes.** The migration gives all three tables the column
  and an index; only `point` is priced here, because `point` is the population the
  issue measured (33,671 rows). `source` is ~512 rows on the live record and
  `event` is not the per-capture hot path; a lane that needs those deltas re-runs
  this harness against `public.source`/`public.event` (the DDL is applied to all
  three stand-ins already).
- **The full record schema.** The stand-ins carry the columns a write touches, not
  the RLS policies, triggers and foreign keys around them. Every absolute figure is
  therefore a LOWER bound on the real write, identically for all three shapes — so
  the DELTAS are the features' own cost, and the absolute p50s are not a
  production-latency claim.
- **The read side.** `#11642` prices the ANN read; this file prices the write.
- **The backfill.** A generated column needs no backfill statement (`#11642` §2:
  6.9 s for the rewrite itself at 20k rows), so there is nothing separate to price.

## 5. Re-run it

⛔ **A fresh measurement now NEEDS the cost basis supplied, and refuses without it** (`#15536`).
The basis is internal business material and no longer lives in `product/pricing.json`, so the
harness will not read a default: pass `--cost-basis-usd-per-gb-month <rate>` or export
`TORTOISE_COST_BASIS_USD_PER_GB_MONTH`. Without one it exits with `SystemExit` **before** it
starts the container, naming where the figure lives — that refusal is deliberate, not a bug: a
default here is how the number gets re-typed into the repo it was removed from.

```bash
# a fresh measurement (~35 min) — the basis must be supplied. `${VAR:?}` so an
# UNSET variable fails here with a sentence instead of reaching argparse as an
# empty string (which would read as a usage bug rather than the refusal):
uv run --with psycopg2-binary python tools/record_vector_write_cost_11691.py \
    --cost-basis-usd-per-gb-month "${TORTOISE_COST_BASIS_USD_PER_GB_MONTH:?export the storage cost basis first}" \
    --json-out docs/evidence/11691-vector-leg-budget/measurement.json

# a RATE in product/pricing.json moved and the measurement did not? The derived
# half (deltas, production scale, dollars) re-derives from the committed artifact
# WITHOUT re-taking the 35-minute measurement. --recompute sources the SALE rate
# live from product/pricing.json and the COST BASIS from the rate that artifact
# recorded (a snapshot of the run that used it), so it needs no flag:
uv run --with psycopg2-binary python tools/record_vector_write_cost_11691.py \
    --recompute docs/evidence/11691-vector-leg-budget/measurement.json
```

It starts its own throwaway `pgvector/pgvector:pg16`, applies the migration's own
`ALTER TABLE … ADD COLUMN` and `CREATE INDEX` statements **verbatim** (extracted
from the file, never retyped), derives its two controls from the real shape with
`CREATE TABLE … (LIKE point INCLUDING GENERATED)`, and removes the container. On a
loaded box it takes ~35 minutes; `--scale-rows` lowers the scale phase,
`--dsn` points it at a Postgres you already have instead. The per-round samples are
NOT kept in the artifact (they are bulk), so `--recompute` carries the paired
deltas through unchanged and re-derives everything downstream of them — which is
exactly the half a rate change moves.

⛔ **`--dsn` is for an EMPTY database, and the harness enforces it.** The stand-in
tables are `DROP`ped and recreated, so a non-empty target is **refused before any
DDL** (`_refuse_destructive_target`) — pointing this at the record's own database
would delete `public.point`/`source`/`event` and leave stand-ins of the same name
carrying only the columns a write touches — 11 columns in `public.point`, 7 in each
of the other two (`STAND_IN_COLUMNS`, pinned against the DDL by
`tests/test_11691_vector_leg_budget.py`) — and none of the record's rows, policies,
triggers or foreign keys. That is unrecoverable. "Current production volume" is reproduced by
`--scale-rows`, never by aiming the harness at production. `--allow-non-empty-dsn`
is the deliberate override for a target you know is disposable, and it still
prints every table it is about to empty.

⚠️ One trap found the hard way and now pinned in the harness's comment: a **bare
`LIKE` copies neither default nor generation expressions**, so the first version's
"generated column" control was a plain always-NULL `vector(384)` column — and it
reported the generated column as costing **0 ms and 0 bytes**. `INCLUDING
GENERATED` is what makes the control a control.
