---
title: "The text index moves to Postgres — per-label parity, and the restore block it removes (#15597)"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-09
updated: 2026-12-09
subjects.team: epistemic-team
issue: "#15597"
aboutSubjects: Postgres text search, ts_rank_cd, FalkorDB fulltext index, sparse query tokenizer, graph-key restore block
aboutObjects: "docs/research/2026-12-08-13103-postgres-tokeniser (the gating measurement), docs/evidence/12766-fulltext-restore (the block matrix), SEARCH-ARCHITECTURE.md §6.2, #12360 (the tokeniser), #13099 (the text gate)"
---

# The text index moves to Postgres — what it costs on every label

**Issue:** [#15597](https://github.com/daniel-ospina/tortoise/issues/15597) · **Instrument:**
`tools/pg_text_parity_15597.py` · **Artifact:** `artifact.json` (every arm, every paired test) +
`population-point.json` (the pinned Point corpus) · **Measured:** 2026-12-09, one box, one private
FalkorDB lane and one local Postgres 16.16, `n = 300` per label.

---

## 0. Verdict

**Moving the text index to Postgres costs nothing on any of the five labels — on four of them it
scores HIGHER than the graph leg, and on no label does it lose a single row at any width.**

| label | indexed fields | graph @3 | **record @3** | Δ pts @3 | lost / gained | p | Δ @10 | Δ @15 |
|---|---|---|---|---|---|---|---|---|
| `:Object` | `name` | 0.9633 | **0.9933** | **+3.00** | 0 / 9 | 0.0039 | 0.00 | 0.00 |
| `:Subject` | `name` | 0.9633 | **0.9933** | **+3.00** | 0 / 9 | 0.0039 | 0.00 | 0.00 |
| `:Event` | `subject` ∪ `name` | 0.9533 | **1.0000** | **+4.67** | 0 / 14 | 0.0001 | 0.00 | 0.00 |
| `:Point` | `content` ∪ `search_keys` | 0.0200 | **0.9300** | **+91.00** | 0 / 273 | <0.001 | +85.67 | +78.00 |
| `:Source` | `_searchText` | 0.4100 | **0.9967** | **+58.67** | 0 / 176 | <0.001 | +26.00 | +16.33 |

Recall@k of the text leg **in isolation**, paired by row id, exact two-sided McNemar on the
discordant pairs. `n = 300` for every label. **Every Δ at every k is ≥ 0, and the lost column is 0
in all twenty cells** (`artifact.json` → `comparisons`).

⚠️ **Read the `:Point`/`:Source` rows as "the graph's OR-union ranks long prose badly", not as "the
graph is broken".** Both arms run their own shipped query construction. On a name-shaped query the
graph leg scores 0.95–0.96; on a 12-word prose query its OR-union over common terms buries the exact
row — the no-IDF ranking defect `#8488`/`#13099` already own. The rows that are like-for-like with
the gating measurement are `:Object`/`:Subject`/`:Event` (all name-shaped), and the record is ahead
there too.

---

## 1. What was asked, and what this record answers

The gating measurement (`docs/research/2026-12-08-13103-postgres-tokeniser/`) cleared **one**
surface: width-3 `:Object`, with **−1.33 pts (p = 0.557)** — and it said so itself:

> "for each of the four unmodelled labels (`:Point`, `:Event`, `:Subject`, `:Source`), every width
> any of its call sites passes, narrow and wide … every width above must be measured, not inferred."

This record measures them. It also answers the one thing the gating measurement could not: that run's
deployable arm was **ParadeDB `pg_search` BM25**, and `pg_search` is not this product's posture
(`#13099` §6: built-in `ts_rank`, *no extension, no preload, no worker, no AGPL*). **So the arm that
ships is `ts_rank_cd` + our tokeniser, and it had never been measured at all.** It is measured here,
and the numbers above are that arm.

---

## 2. The mechanism that had to be found, and it is not the tokeniser

A naive port — hand Postgres the term list `build_or_query` emits, OR-rank it — **loses**:

| arm | @3 | @5 | @10 | @15 |
|---|---|---|---|---|
| `pg_naive` (our term list alone, OR-ranked) | 0.9000 | 0.9000 | 0.9000 | 0.9000 |

`−6.33 pts @3 (p = 0.0026)` and **`−10.00 pts at every width ≥ 10`**, on the same population the
gating measurement used. Two independent causes, both measured:

### 2.1 Postgres' own tokenisation is RIGHT about a shape ours splits

Postgres classifies `tools/test_lane.py` as **one** `file` lexeme. Our term list
(`tools|test|lane|py|test_lane`) addresses terms the index never holds — the `#8933` defect exactly
one store over. **All 30 `path` rows are lost at every width**, which is the whole −10 pts at k ≥ 10:

```text
$ SELECT * FROM ts_debug('simple','tools/test_lane.py');
  file | File or path name | tools/test_lane.py | {simple} | simple | {tools/test_lane.py}
```

⇒ the read asks for **`plainto_tsquery(query) || OUR terms`** — the union. Neither half alone.

### 2.2 `ts_rank_cd` has no IDF, so an OR-only ranking rewards matching MORE terms

The split halves of a `_` run are common terms, so they outrank the exact record. Measured on the
same population, `graph->pg_naive` at k=3 on `:Object`: OR-only ranks
**−6.33 pts (p = 0.0026, 28 lost / 9 gained)** — the arm `artifact.json` records, one PR review
earlier mis-quoted as "−7.00 pts (p = 0.0005, 28 lost / 7 gained)". An additive sum (`s_exact +
s_union/2`) is not lexicographic and lets a document matching MANY common terms (`s0 = 0`, `s1` high)
outrank the one holding ALL of them.

⇒ the page is ranked **exact tier first**, with the union tier packed below it
(`score = s_exact + s_union × 0.001`; `s_union ≤ 1`, so `0.001` is below any meaningful
`ts_rank_cd` separation and the total still fits a `0..1` caller threshold — max ≈ 1.001). **The
score IS the order key**, so a caller that re-sorts by score gets the page it was handed.

⚠️ **The two fixes are additive to the point of being free:** the union recovers the `path` rows, and
the tier order restores the head. Both are in `record_lexical.text_statement`.

---

## 3. The restore block this removes — re-measured, not assumed

`docs/evidence/12766-fulltext-restore/` measured a graph-key restore with the fulltext index **kept**
against one **dropped before the dump**. Re-run here on this worktree's lane, same harness, same
shapes (20 000 and 90 000 nodes):

| | 20 000 nodes | 90 000 nodes |
|---|---|---|
| **fulltext kept** | RESTORE **0.290 s**, bystander **244.5 ms** | RESTORE **1.412 s**, bystander **1388.3 ms** |
| **no index (the state this change ships)** | RESTORE **0.018 s**, bystander **15.3 ms** | RESTORE **0.034 s**, bystander **43.2 ms** |

⇒ at 90 000 nodes the restore goes **1.412 s → 0.034 s** (**41×**) and the worst bystander `PING`
**1388 ms → 43 ms** (**32×**). The block is instance-wide — FalkorDB runs one command at a time — so
this is the cross-tenant stall `#15597` puts "speed first" for.

The committed `#12766` figures are the same direction and a little slower on this box
(0.405 s / 358.9 ms at 20 k; 1.585 s / 1535.2 ms at 90 k kept, against 0.011 s / 10.6 ms and
0.032 s / 41.2 ms dropped). ⛔ The absolute numbers are box-load dependent; **what is load-bearing is
that the kept arm pays the restore duration as its bystander stall and the index-free arm does not**,
which both runs show.

**And the index-free state IS what a store reaches once its text reader is armed — with ONE
predicate for placement and read.** ⛔ It is not the default yet, and that is a ROLLOUT step rather
than a property of the code: `TORTOISE_RECORD_TEXT_LEG` defaults OFF and nothing in `fly.toml`,
`Procfile` or `Dockerfile.hosted` sets it, so a hosted deployment on today's defaults keeps all five
graph indexes (rows 1–2 below) until an operator arms the leg after the record's three text migrations
are applied. Placement deliberately follows the READER rather than the DSN — a record whose text leg is
unarmed answers nothing, so retiring the graph index on the DSN alone was a silent, one-shot capability
loss on all five labels (this PR's review P0).
Driven live on this worktree's lane (`CALL db.indexes()`, five FULLTEXT indexes created first):

```text
no record                                  → ENABLED  5 FULLTEXT rows kept
TORTOISE_RECORD_DSN set, text leg unset    → ENABLED  5 FULLTEXT rows kept
TORTOISE_RECORD_DSN set + TEXT_LEG=1       → DISABLED 0 FULLTEXT rows (all five dropped)
… + TORTOISE_GRAPH_FULLTEXT_INDEX=1         → ENABLED  5 FULLTEXT rows kept
reopen without the override                → 0 FULLTEXT rows + Meta{graph_fts_retired_15597}, schema still current
```

⇒ an existing graph is **retired and marked** (`Meta{graph_fts_retired_15597}`), and a store whose
text reader is not armed keeps its index. ⚠️ **"Marked" is two states, not one**: a pass the engine
REFUSED (no accepted drop form) mints `Meta{graph_fts_retire_refused_15597}` instead, is logged once at
WARNING, and is not retried — an operator clears it after an engine upgrade. And the retired mark is
RE-VALIDATED against `CALL db.indexes()` on each setup, so a store whose indexes came back (an unarmed
boot re-creates them) is retired again rather than trusted forever. ⛔ **Placement asks the READ's question, not "is a DSN configured"**: an
unarmed text leg answers nothing, so a graph that retired its index on the strength of the DSN alone
would answer `no such index` to every text search on all five labels — silently, and one-shot. That
was this PR's review P0; `graph_text_index.record_armed` now delegates to
`record_lexical.armed()`, and `tests/test_15597_index_placement.py` pins
*"a store whose graph index is retired must have a reader that will answer"*.

---

## 4. Method — and where it is not a controlled experiment

**Metric: the same one.** `recall@k` of the text leg in isolation, paired by row id, exact two-sided
McNemar over the discordant pairs — `#12298`'s metric, unchanged.

**The graph arm is the production function.** `search_engine.run_fts_query` against a real fulltext
index built by the projection's own DDL, with `leg_trace` checked on every query: a degraded leg
`SystemExit`s rather than booking a miss (a breaker left open would otherwise publish recall ≈ 0 and
flip the verdict).

**The record arm is the production SQL.** `record_lexical.text_statement` — the statement the
product runs — executed against a table built from `LABEL_SERVED`'s own declaration, with the GIN
index created on the module's own text expression (`tests/test_13103_fault_in.py` asserts that
expression equals the deployed migration's). `pg_naive` and `pg_native` are controls.

**Populations — each declared, all `n = 300`:**

| label | population | declared limit |
|---|---|---|
| `:Object`, `:Subject`, `:Event` | `#12298`'s **pinned 300 names**, verbatim | a sample of names captures contain, not a census of any label's rows |
| `:Point` | this box's capture prose, **pinned to `population-point.json`** (deterministic harvest: sorted file order, first 300 user turns of 40–400 words; query = first 12 words) | a sample of this box's sessions |
| `:Source` | this repo's documents (title + first paragraph; query = the title) | repository documents, not captured ones |

The name population is reused across the three name-shaped labels on purpose: `:Object`/`:Subject`
are both indexed on `name` and `:Event` on `subject` ∪ `name`, so holding the corpus constant
isolates the index and scorer.

**Residuals, stated rather than hidden:**

- **`pg_search` is NOT measured here** and was not available (no image; the posture is built-in
  `ts_rank`). The committed `0.9500` is the `pg_search` + tokens arm; this record is the **shipped**
  `ts_rank_cd` arm. They are not the same claim and are not compared as if they were.
- **One box, one run.** No cross-box result is asserted.
- **The graph arm's prose scores are a property of the LEG, not of the store.** `#13099` owns the
  ranking-distance question and measured the in-graph leg trailing at depth on our committed corpus;
  this record's `:Point`/`:Source` rows are the same defect at a longer query.
- **`to_tsvector` cannot reproduce `ERR-4032 → err4032` plus the adjacency phrase** (`#8933`). The
  union keeps our alias/phrase terms as additive alternatives, which is what addresses it — the
  union's tail is the `#12360`/`#8933` repair, not decoration.
- **The record's score scale changed.** The leg returns `ts_rank_cd` (0..~1.001) where the graph
  returned RediSearch TF-IDF (0..~20). `rrf_fusion` discards leg scores so a fused read is
  unaffected; the single-leg arm compares a caller `threshold` (documented 0..1) against it, and a
  floor above 0 was already inert against the graph's scale.
- **The `:Point` arm does NOT exercise `quote`.** The graph's `:Point` index is
  `POINT_INDEX_TEXT_FIELDS` = (`content`, `search_keys`, `quote`); this harness's point population
  is capture prose, so every measured row has an EMPTY `quote` and the `:Point` row above is a lower
  bound on the shipped field set. The field itself is pinned where it can be seen without a corpus:
  `record_lexical.LABEL_SERVED["point"]` names `quote`, and
  `tests/test_13103_fault_in.py` asserts the deployed GIN expression equals it. A PARITY measurement
  of `quote` retrieval needs a population whose quotes are non-empty — not claimed here.

---

## 5. What this does NOT license

- It does not re-open `SEARCH-ARCHITECTURE.md` §6.2's *"the text index does NOT move yet"* on its own
  authority — the owner ruled the move on `#15597` (2026-12-07), and this record is the measurement
  that follows it.
- It moves no other index. The vector index's placement is `#4051`/`#11642` and is untouched.
- It changes no response shape and no MCP/SDK surface. `:Source`'s D10 split, the `#689` terminal
  cage and the residency fault-in label all still apply — the first two now in SQL, the third
  unchanged.

---

## 6. Reproducing it

```bash
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"

docker start pg-15546 2>/dev/null || docker run -d --name pg-15546 \
    -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=pg postgres:16-alpine
docker exec pg-15546 psql -U postgres -c 'CREATE DATABASE pgtext_15597' 2>/dev/null

uv sync --all-extras          # the `postgres` extra (psycopg2) is NOT in the default env
uv run python tools/pg_text_parity_15597.py run \
    --dsn 'host=127.0.0.1 port=55432 dbname=pgtext_15597 user=postgres password=pg'
```

⛔ `uv sync --extra postgres` would **remove** `embeddings`/`parity` (see `AGENTS.md`); use
`--all-extras`.

The restore legs are the `#12766` harness, unchanged:

```bash
uv run python docs/evidence/12766-fulltext-restore/fulltext_restore_cost.py <port> 20000 --arms noindex,fulltext-kept
uv run python docs/evidence/12766-fulltext-restore/fulltext_restore_cost.py <port> 90000 --arms noindex,fulltext-kept
```
