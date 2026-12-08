---
title: "Postgres text search with OUR tokeniser — does dropping the graph's fulltext index cost search quality? (#13103)"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-08
updated: 2026-12-08
subjects.team: epistemic-team
issue: "#13103"
aboutSubjects: Postgres BM25, ParadeDB pg_search, RediSearch fulltext index, sparse query tokenizer, `_`-preserving composite runs
aboutObjects: "docs/research/2026-11-13-12298-m3-fts-leg (the corpus + metric reused), docs/evidence/12766-fulltext-restore (the M4 block that motivates the question), SEARCH-ARCHITECTURE.md §6.2, epic #12186 C2"
---

# Postgres text search with our tokeniser, on M3's corpus

**Issue:** [#13103](https://github.com/daniel-ospina/tortoise/issues/13103) · **Instrument:**
`probe.py` (this directory) · **Artifact:** `artifact.json` (every arm, every paired test) ·
**Corpus:** `docs/research/2026-11-13-12298-m3-fts-leg/population.json`, read and **not rebuilt** ·
**Measured:** 2026-12-08, one box, one process, all five arms over the same pinned 300 names.

---

## 0. Verdict

| arm | what it is | recall@3 | recall@5 | recall@10 | recall@15 |
|---|---|---|---|---|---|
| `falkordb/tokens_off` | the shipped leg with #12360's composite tail **disabled** — the pre-#12360 world | 0.7133 | 0.7433 | 0.7567 | 0.7600 |
| `falkordb/tokens_on` | **the shipped leg as it ships today** (tail default-ON) — the baseline | **0.9633** | 0.9967 | 1.0000 | 1.0000 |
| `pg/tokens_off` | Postgres, our term list, tail **disabled** — M3's `postgres_bm25/tokens` | 0.7267 | 0.7367 | 0.7567 | 0.7600 |
| `pg/tokens_on` | **Postgres fed the same repaired term list the graph leg emits** — the question | **0.9500** | 0.9700 | 0.9933 | 1.0000 |
| `pg/native` | Postgres' own analyser on the sanitised query — the ceiling, not a shipping candidate | 0.9633 | 0.9833 | 1.0000 | 1.0000 |

**Does dropping the graph's fulltext index cost measurable search quality? At the width the product
ships — `limit=3` — no: `0.9633 → 0.9500`, **−1.33 pts, exact two-sided McNemar p = 0.557, 11 rows
gained / 15 lost**, which is indistinguishable from coin-flipping on the pairs where the two disagree.
By `k=15` the two are **identical (1.0000 each, zero discordant pairs).**

**At `k=5` there is a small but real cost** — `0.9967 → 0.9700`, **−2.67 pts, 1 gained / 9 lost,
p = 0.021** — and this is stated rather than folded into the headline: the honest summary is *"no cost
at the shipped width, a 2.7-point cost one rank wider, nothing at all by rank 10"*, not "free".

⚠️ **And the residual is concentrated, not diffuse** (§4.3): on Postgres the `definite` and `ident`
classes are **better** than the graph (`+4` and `+2` rows at k=3) and the `path` class is **much
worse** (`0.9333 → 0.6000`). The aggregate −1.33 pts is the sum of those three, and the path class is
the thing to look at if the index is ever dropped — it is a store/scorer effect, not a tokeniser one
(`pg/native` scores the same 0.6333 on paths).

⛔ **This is a measurement. It does not drop an index, and it does not decide the trade.**
Residency is governed by `#13989`/`#13082`; the owner rules once this number is in front of them.

---

## 1. The baseline was reproduced in this run, on this box

The acceptance asks for the 0.9633 to be **reproduced, not quoted**. It was — and so were the other
three committed numbers, to four decimal places, by the same code that produced them:

| arm | committed (2026-11-13) | this run (2026-12-08) | |
|---|---|---|---|
| `falkordb/tokens_off` | 0.7133 | **0.7133** | ✅ |
| `falkordb/tokens_on` ← M3's `falkordb_tfidf__tokens_fixed` | 0.9633 | **0.9633** | ✅ |
| `pg/tokens_off` ← M3's `postgres_bm25/tokens` | 0.7267 | **0.7267** | ✅ |
| `pg/native` ← M3's `postgres_bm25/native` | 0.9633 | **0.9633** | ✅ |

The tokeniser-repair delta also reproduces exactly: **+25.00 pts, 75 gains, ZERO losses** — M3's own
figures. This is not a coincidence of arithmetic: `arm_falkordb` and `arm_postgres` are **imported
verbatim** from `tools/m3_fts_leg_recall.py` (§3), so the arms are the instrument that wrote the
committed artifact. A match means the world has not moved; a mismatch would have meant it had.

---

## 2. The mechanism: `_` is a word character in BOTH stores

M3 found that RediSearch keeps `web_search` as one token while `sparse.py` splits on `_`, so the
query addressed terms the index never holds. **M3 could not say what Postgres does, and §2 of
M3's own brief flagged it as a declared break ("a difference here may be the analyser").** It is now
measured — a five-row table, five queries:

```sql
-- pg_search 0.26.6 / PostgreSQL 16.15, USING bm25 (id, name)
SELECT array_agg(id ORDER BY id) FROM (
  SELECT id FROM tokproof WHERE name ||| 'web_search'
  ORDER BY paradedb.score(id) DESC, id DESC LIMIT 5) t;   -- -> {a}
```

| sent to `\|\|\|` | rows matched | what it shows |
|---|---|---|
| `web_search` | `{a}` — **only** the record holding that run | the index stores `web_search` **whole** |
| `web search` (`sparse.py`'s split terms) | `{b,c}` — the single-word docs, **`a` MISSED** | the split terms address terms the target does not hold |
| `web_search web search` (the repaired list) | `{a,b,c}` | the composite recovers the record, **additively** |

So pg_search's `USING bm25` default tokeniser treats `_` as a word character **exactly as RediSearch
does**. ⇒ **The `_` defect is store-independent, and #12360's composite is the repair for Postgres
too.** This is why arm `pg/tokens_on` is the measurement that matters and `pg/native` is the wrong
thing to compare against: `native` is not "Postgres with our tokeniser", it is "Postgres with
Postgres' tokeniser", and it reached 0.9633 for the same reason the graph leg does — it keeps the run
intact.

The corroboration is in the artifact: `pg/tokens_off` produces **27 empty result sets**; `pg/tokens_on`
produces **zero** (the graph leg went 21 → 0 on the same queries).

---

## 3. Method — and where it is not a controlled experiment

**Corpus, queries, relevance judgements: M3's, untouched.** The pinned `population.json` (300 names,
digest `668229a6adeb9d0a`, 180 `definite` / 90 `ident` / 30 `path`) is read from M3's directory and
**not rebuilt** — the brief says reuse the set, and a fresh harvest would have broken pairing
(`#11901` measured the same directory returning ~11 % fewer definite descriptions two hours apart).

**Metric: the same one.** `recall@k` of the FTS leg **in isolation**, primary `k=3` (the production
`limit=3`), paired by population id, tested on the **discordant pairs only** (exact two-sided McNemar).
No new metric, no new corpus, no new relevance set.

**Arms: M3's own functions, run twice.** `TORTOISE_UNDERSCORE_TERMS` is the product's own bisect switch
and `env_flag` reads it **at call time**, so flipping it between arms inside one process is the product
path, not a shortcut. `_set_switch()` refuses unless `underscore_terms_enabled()` actually moved —
otherwise every arm would silently measure one configuration and still print two different-looking rows.

**The token-set control is re-verified in this process.** With the switch OFF the run goes through
M3's `assert_terms_match` (byte-identity of the term list against `build_or_query`). ⛔ With it ON that
function **correctly refuses**: `recovery_independent == 0` — M3's recovery arm has completely collapsed
into the shipped arm, because the composites it would add are already emitted. That collapse is
**recorded as data** (`terms_census.on`), not worked around, and it is itself a finding: *the fix M3 had
to build an arm for is now the shipped path.*

**Declared residuals — stated, not hidden:**

* **Index-time tokenisation is not fully controlled.** The graph leg writes through the real projection;
  the Postgres table is flat `(id, name)`. Both are queried by name, so the compared surface is the same,
  but they are different stores.
* **`pg/native` is not deployable as-is.** It hands the store a sanitised raw string, not the term list
  the product builds. It is the ceiling.
* **The corpus is a sample of strings captures contain, not a census of `:Object` rows** — same declared
  limit as `#11901`. Pinned and reproducible, not representative.
* **One box, one run.** M3 committed a second independent run (`artifact-repeat.json`) because a
  re-index window can book a present name as a miss; this lane reproduces four independently-committed
  numbers exactly, which is the same evidence at lower cost, and says so instead of pretending to a
  repeat it did not run.
* **`pg/native` switch-independence was measured, not assumed** — its rank map is identical across both
  passes (`native_switch_independence.identical_rank_maps_across_both_passes = true`), which is the
  self-check that it never calls `production_terms`.

---

## 4. Results

### 4.1 The paired tests, every arm pair

| comparison | k | Δ pts | gained | lost | exact two-sided p |
|---|---|---|---|---|---|
| `falkordb/tokens_off` → `tokens_on` | 3 | **+25.00** | 75 | **0** | <0.001 |
| — the baseline reproduction | 5 | +25.33 | 76 | 0 | <0.001 |
| `pg/tokens_off` → `pg/tokens_on` | 3 | **+22.33** | 69 | 2 | <0.001 |
| — what the `_` repair buys **in Postgres** | 5 | +23.33 | 71 | 1 | <0.001 |
| `pg/tokens_off` → `pg/native` | 3 | +23.67 | 72 | 1 | <0.001 |
| — M3's "the 25 points is not BM25" | | | | | |
| `falkordb/tokens_off` → `pg/tokens_off` | 3 | +1.33 | 7 | 3 | 0.344 |
| — the two *broken* tokenisers, cross-store | 5 | −0.67 | 0 | 2 | 0.500 |
| **`falkordb/tokens_on` → `pg/tokens_on`** | **3** | **−1.33** | **11** | **15** | **0.557** |
| **— THE ANSWER** | 5 | **−2.67** | **1** | **9** | **0.021** |
| | 10 | −0.67 | 0 | 2 | 0.500 |
| | 15 | **0.00** | **0** | **0** | 1.000 |
| `pg/tokens_on` → `pg/native` | 3 | +1.33 | 4 | 0 | 0.125 |
| — what our tokeniser still costs vs Postgres' own | 5 | +1.33 | 4 | 0 | 0.125 |

### 4.2 Empty result sets

| arm | empty at k=3 |
|---|---|
| `falkordb/tokens_off` | 21 |
| `falkordb/tokens_on` | **0** |
| `pg/tokens_off` | 27 |
| `pg/tokens_on` | **0** |
| `pg/native` | 0 |

### 4.3 Where the residual lives (recall@3 by class)

| arm | `definite` (n=180) | `ident` (n=90) | `path` (n=30) |
|---|---|---|---|
| `falkordb/tokens_off` | 0.9778 | 0.2000 | 0.6667 |
| `falkordb/tokens_on` | 0.9778 | 0.9444 | **0.9333** |
| `pg/tokens_off` | 1.0000 | 0.2000 | 0.6667 |
| `pg/tokens_on` | **1.0000** | **0.9667** | **0.6000** |
| `pg/native` | 1.0000 | **1.0000** | 0.6333 |

The −1.33 pts decomposes as **+4 `definite`, +2 `ident`, −10 `path`**. Postgres is *better* at
exact-name and identifier lookups and *worse* at path lookups. ⚠️ `path` is 30 rows and the whole-table
p is 0.557; the per-class column is reported as **composition** (where the difference comes from), not
as a per-class verdict. That `pg/native` sits at 0.6333 on paths too says the path gap is the
**store/scorer**, not our term builder.

### 4.4 Cost

0.98–1.64 ms/query for every arm on this box. No arm is meaningfully slower than another, which is
expected: 300 documents. This measurement is about **quality**, not speed — the speed argument belongs
to M4 (`docs/evidence/12766-fulltext-restore/`) and is about the *instance block*, not query latency.

---

## 5. What this does NOT measure

* **The restore block itself.** M4 owns that: bystander worst ping **358.9 ms → 1535.2 ms**
  (20k → 90k nodes) with the index kept, **10.6 ms → 41.2 ms** dropped. Reproduced here only as
  context, from the committed logs, not re-run.
* **Whether the index should move.** Not this lane's call (§0).
* **A production graph.** Nothing here touched one: the FalkorDB target is this worktree's own private
  lane container (`tools/test_lane.py`, `fdb-lane-643b66df89`, port 16391, throwaway graphs
  `m4q_*`); Postgres is a local `paradedb/paradedb:0.26.6-pg16` on 127.0.0.1:16550.
* **`pg_search` at any other version.** 0.26.6 on PostgreSQL 16.15, the same pair M3 pinned. A
  different version could change the default tokeniser, which would change §2 — so the version is part
  of the result.
* **Any product change.** No tokeniser change, no index change, no new test, no new gate.

---

## 6. Reproducing it

```bash
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"

docker run -d --name m3-paradedb -p 127.0.0.1:16550:5432 \
    -e POSTGRES_PASSWORD=pg -e POSTGRES_DB=m3 paradedb/paradedb:0.26.6-pg16
docker exec m3-paradedb psql -U postgres -d m3 -c 'CREATE EXTENSION IF NOT EXISTS pg_search'

uv sync --all-extras          # the `postgres` extra (psycopg2) is not in the default env

uv run python docs/research/2026-12-08-13103-postgres-tokeniser/probe.py run \
    --pg-dsn 'host=127.0.0.1 port=16550 dbname=m3 user=postgres password=pg'
```

⛔ `uv sync --extra postgres` would **remove** `embeddings`/`parity` (see `AGENTS.md`); use
`--all-extras`. The run takes ~5 minutes, most of it the graph arm's index build.
