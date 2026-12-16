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

**Issue:** [#13103](https://github.com/daniel-ospina/tortoise/issues/13103) · **PR:** #15577 (the original run) + #15598 (the §1.1 repeat, `artifact-repeat.json`, `verify_repeat.py`) ·
**Instrument:** `probe.py` (this directory) · **Artifact:** `artifact.json` (every arm, every paired
test, both switch states) · **Corpus:** `docs/research/2026-11-13-12298-m3-fts-leg/population.json`,
read and **not rebuilt** · **Measured:** 2026-12-08, one box, all five arms over the same
pinned 300 names.

---

## 0. Verdict

| arm | what it is | recall@3 | recall@5 | recall@10 | recall@15 |
|---|---|---|---|---|---|
| `falkordb/tokens_off` | the shipped leg with #12360's composite tail **disabled** — the pre-#12360 world | 0.7133 | 0.7433 | 0.7567 | 0.7600 |
| `falkordb/tokens_on` | **the shipped leg as it ships today** (tail default-ON) — the baseline | **0.9633** | 0.9967 | 1.0000 | 1.0000 |
| `pg/tokens_off` | Postgres, our term list, tail **disabled** — M3's `postgres_bm25/tokens` | 0.7267 | 0.7367 | 0.7567 | 0.7600 |
| `pg/tokens_on` | **Postgres fed the same repaired term list the graph leg emits** — the question | **0.9500** | 0.9700 | 0.9933 | 1.0000 |
| `pg/native` | Postgres' own analyser on the sanitised query — the ceiling, not a shipping candidate | 0.9633 | 0.9833 | 1.0000 | 1.0000 |

**Does dropping the graph's fulltext index cost measurable search quality? On the one live product path
this corpus actually models — the capture-time noun-matching prior, which reads `:Object` by `name` at
width 3 — no: −3.43 pts, p = 0.307, not distinguishable from zero. The index being dropped is not one
index but FIVE fulltext labels, and the other four (`:Point`, `:Event`, `:Subject`, `:Source`) are
unmodelled here; the same pair is significantly worse at pages **4–6** on the surface this run measures
(−2.67 / −2.67 / −2.00 pts full population; −4.57 / −4.57 / −3.43 tokens-controlled; p = 0.039 / 0.021 /
0.031) — the band the subgraph seed resolver reads at 5 — and that band stays an open residual.**

**The one surface this run measures, and the one path it is a statement about:**

| width | leg / product path | surface | full pop. (n=300) | tokens-controlled | verdict |
|---|---|---|---|---|---|
| **3** | the derived-entity fold's **`object` leg** — `search_graph(limit=3)` → `_fts_rows`, the capture-time noun prior | **`:Object` by `name` — exactly this corpus** | −1.33 pts, p = 0.557 | **−3.43 pts, 9 gained / 15 lost, p = 0.307** | **no detectable cost, on the right surface** |

⛔ **Everything else the index drop touches is UNMEASURED, and it is not covered by this row.** The index
being dropped is not one index — `_FULLTEXT_INDEX_LABEL_FIELDS` (`tortoise/projection/__init__.py`)
declares **FIVE** fulltext labels, and this run models **one**:

| label | what it holds | modelled? | widths its call sites read (formula, not a closed list) |
|---|---|---|---|
| **`Object`** | `name` | ✅ **yes — this corpus** | the derived-entity `object` leg (3); `assembly.fts_objects` (**8** — its own window); `tortoise_search(entity_type='object')` (10); the anti-alias anchor pass, `_ENTITY_ANCHOR_CANDIDATES` (20); **plus whatever `limit` a caller passes** — `tortoise_search` forwards it verbatim. **Every page width is in the derived table above** |
| `Point` | content ∪ search_keys ∪ quote | ❌ **no** | `_resolve_subgraph_seed` (5); the default `entity_type` (10); `_issue_insight`'s `max(limit*5, 20)`; `_recall_state`'s `max(limit*3, 30)`; the point prior leg `_POINT_PRIOR_WINDOW` (40); `_recall_gaps`' `min(max(limit*3, 50), 10000)` (60 at the default 20); the review pool (200); `subgraph.py`'s longmem seed fallback, `SEED_LIMIT` (**64**, a direct `run_fts_query`); **plus whatever `limit` a caller passes** |
| `Event` | `subject` + `name` | ❌ **no** | the derived-entity `event` leg (3); `tortoise_search(entity_type='event')` (10); `_search_sessions` / `tortoise_search_sessions` — `max(limit*5, 50) + offset`, so **≥50** |
| `Subject` | `name` | ❌ **no** | `tortoise_search(entity_type='subject')` (10) |
| `Source` / `Document` | **`_searchText` — prose** | ❌ **no** | `tortoise_search(entity_type='source'\|'document')` (10) |

⚠️ **"Width" is the page the caller consumes — and under it the index window is much wider, which is why
ONE derived table answers most of the question.** `recall@k` measures the top `k` of a returned order, and
that is exactly what a caller at `limit=k` sees, so the k in this document always means the caller's page.
⚠️ **But the FTS leg does not rank `limit` rows — it ranks a pool:** `_tortoise_fts_query` computes
`str_limit = max(2*limit, DEFAULT_POOL_SIZE)` (`tortoise/sdk.py:49072`, `DEFAULT_POOL_SIZE = 120`,
`tortoise/retrieval.py:128`, floor overridable by `TORTOISE_POOL_FLOOR`) and only then truncates to
`limit`. So the object leg (3), the seed resolver (5), the default search surface (10) and the point prior
(40) all rank **the same 120-row window** and differ only in how many of those rows they keep — and the
review pool (200) ranks 400. **That is why the per-width table below is the complete answer for every
shared-window path up to page 120, not a sample of it**: same window, same order, different truncation.
Paths that dial `run_fts_query` directly with their own limit have their own window and are named as such
(`assembly.fts_objects` at 8; `subgraph.py`'s `SEED_LIMIT = 64`).

**The Object pair, every page width, derived from `artifact.json`'s `ranks`** (the artifact holds all 300
per-query ranks, so this is measured, not inferred — `_binom_two_sided`, the same function the run uses;
the tokens-controlled column restricts to the 175 non-degenerate rows and reproduces the committed
`tokens_controlled_subset` at k=5 exactly):

| page k | graph | Postgres | Δ pts (full, n=300) | lost / gained | p | Δ pts (tokens-ctrl, n=175) | p |
|---|---|---|---|---|---|---|---|
| 1 | 248/300 | 275/300 | **+9.00** | 17 / 44 | 0.0007 **sig** | +5.14 | 0.222 |
| 2 | 283/300 | 280/300 | −1.00 | 19 / 16 | 0.736 | −4.57 | 0.200 |
| 3 | 289/300 | 285/300 | −1.33 | 15 / 11 | 0.557 | **−3.43** | 0.307 |
| 4 | 298/300 | 290/300 | **−2.67** | 10 / 2 | 0.039 **sig** | **−4.57** | 0.039 **sig** |
| 5 | 299/300 | 291/300 | **−2.67** | 9 / 1 | 0.021 **sig** | **−4.57** | 0.021 **sig** |
| 6 | 300/300 | 294/300 | **−2.00** | 6 / 0 | 0.031 **sig** | **−3.43** | 0.031 **sig** |
| 7 | 300/300 | 296/300 | −1.33 | 4 / 0 | 0.125 | −2.29 | 0.125 |
| 8 · 9 · 10 | 300/300 | 298/300 | −0.67 | 2 / 0 | 0.500 | −1.14 | 0.500 |
| 11 · 12 | 300/300 | 299/300 | −0.33 | 1 / 0 | 1.000 | −0.57 | 1.000 |
| **13 and wider** | 300/300 | 300/300 | **0** | 0 / 0 | 1.000 | **0** | 1.000 |

⛔ **Two earlier cuts of this paragraph asserted the shape and were wrong twice — the table replaces the
assertion.** They said the arms are identical "only from k=15 up", which is false: Postgres' worst rank is
13 and the graph's is 6, so the two orders **converge at k=13** and are identical from there. And they said
the residual was concentrated at width 5 ("the significant one", "the WORST width"), which understates it:
**widths 4, 5 and 6 are each significant**, and 4 ties 5 on delta (−2.67 each) while losing one more row.
The honest reading is the table's, and it is not monotone in either direction:

- **At page 1 Postgres is significantly BETTER** (+9.00 pts, p = 0.0007) — its ranking simply puts the right
  row first more often. (Why is not measured here; the observation is the fact, not a mechanism.)
- **4–6 are the loss, in both populations** — full population −2.67 / −2.67 / −2.00 (p = 0.039, 0.021,
  0.031), tokens-controlled −4.57 / −4.57 / −3.43 (same p's). Width 6 is the cleanest signal of the three:
  **6 lost, 0 gained.**
- **7–10 decay, and by 13 the two orders are identical.**
- **The width-3 leg this corpus models is one of the non-significant widths** (−1.33, p = 0.557) — which is
  what "no detectable cost" means here, and it is not the same claim as "Postgres is as good as the graph
  at every width".

⛔ **A caller-supplied `limit` is a width too, and `tortoise_search` forwards it verbatim**
(`tortoise/mcp_server.py:5495`), so `entity_type='object', limit=4|5|6` reaches exactly the three
significant widths above. They are measured, and they are the ones to weigh.

⛔ **How this list was built, so its boundary is inspectable:** `_FULLTEXT_INDEX_LABEL_FIELDS` for the
labels, then the call sites of `_tortoise_fts_query` / `run_fts_query` / `_fts_rows` / `_search_sessions` /
`fts_objects` for the widths — written as **formulas**, because the set is open-ended (a caller-supplied
`limit` exists) and a bare list of numbers has already been wrong twice. **It is not a proof of
exhaustiveness:** a new FTS read path added later, or one this pass missed, is not covered by it.

⛔ **`:Source` is prose**, the distribution most likely to move under a scorer change, and it is the
leg #125/#3518 exists to keep findable.

### 0.1 What this run clears, and what it does not

**It clears the width-3 `object` leg — and that is the path that matters most.** `search_graph` derives
`{"object","event","point"}` queries and calls `_fts_rows` per leg at the caller's `limit` (3) for the
**object** and **event** legs, and at `_POINT_PRIOR_WINDOW` (40) for the point leg; the **`object` leg**
queries the Object FTS index, which is declared over **`name`** alone —
`tortoise/projection/__init__.py`'s `("Object", ["name"])`, whose own comment says *"the extractor's
entity search (existing items by name) needs the Object FTS leg"*. `tortoise/sdk.py` names the same call
site: *"the capture-time noun-matching prior — `extractor_v2._fts_rows` calls THIS function at `limit=3`
for every derived entity query"*. So the k=3 arm is **not** a proxy for that path; it **is** that path's
surface, and it shows no detectable cost.

**It does not clear the other four labels.** The widths the point legs read are Point-only:

- `_resolve_subgraph_seed` passes `entity_type="point"` explicitly at `limit=5` (reached from the
  registered MCP tool `tortoise_recall(mode="subgraph")`);
- `_tortoise_fts_query`'s `entity_type` **default is `"point"`**, and so is `tortoise_search`'s — so the
  width-10 "search surface" is a **Point** surface *unless the caller passes another `entity_type`*, which
  is exactly how `subject` / `source` / `document` are reached;
- the point prior leg asks for `_POINT_PRIOR_WINDOW` = **40** whatever the caller passes — which is why
  the point leg is listed at 40, not 3 — and the review pool reads at `limit=200`.

⇒ **What must still be measured before an index is dropped — as a RULE, because the width set is
open-ended:** for each of the four unmodelled labels (`:Point`, `:Event`, `:Subject`, `:Source`), every
width any of its call sites passes, **narrow and wide** — read from §0's per-label table. `:Point`
alone is 5 · 10 · `max(limit*5,20)` · `max(limit*3,30)` · 40 · `min(max(limit*3,50),10000)` · 200 ·
64 (`SEED_LIMIT`) · any caller-supplied `limit`; `:Event` is 3 · 10 · `max(limit*5,50)+offset`. ⛔ **Nothing
on those labels is covered by the Object result** — not page 3, not the ≥13 convergence, not the
120-row shared window (which is a window both arms get; it does not say what either returns on a label
this run never queried) — so every width above must be measured, not inferred. **The 4–6 band is the one
sign the answer on Point may not be free**: those are the pages the seed resolver consumes, and on the
surface this run does measure, they are where the loss concentrates.

⛔ Three earlier cuts of this section were each wrong, and all three are recorded rather than quietly
reworded: the first called k=5 *"not a width the product reads"* (false — it is the seed resolver); the
second overcorrected to *"every product path that reads these widths queries Points"* (false — the
width-3 `object` leg reads Objects, by name, which is this corpus); the third listed the remaining work as
Point + Event only (incomplete — `:Subject` and `:Source` are two more fulltext labels the same drop
removes).

⚠️ **Within its own surface the residual is concentrated, not diffuse** (§4.4): on Postgres the `definite`
and `ident` classes are **better** than the graph (`+4` and `+2` rows at k=3) and the `path` class is
**much worse** (`0.9333 → 0.6000`) — a store/scorer effect, not a tokeniser one (`pg/native` scores the
same 0.6333 on paths).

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

The reproduction is stronger than the four decimals: this run's k=3 comparison object for the
tokeniser repair is `both=214 / discordant=75 / only_a=0 / only_b=75` — **identical to M3's committed
figure**, including the zero-loss column. `arm_falkordb` and `arm_postgres` are **imported verbatim**
from `tools/m3_fts_leg_recall.py`, so a match means the world has not moved; a mismatch would have
meant it had.

### 1.1 A second run, 7 h later — `artifact-repeat.json`

This record originally carried a declared gap: *one box, one run* (§3's declared residuals). A repeat now exists here too —
`artifact-repeat.json`, produced by re-running `probe.py` **7 h after** the primary (19:15Z vs 12:06Z,
same box), from a **different private lane container** (`fdb-lane-6bcdbd19fb`, port 16390, worktree
`fts-q2`, against the primary's `fdb-lane-643b66df89`, port 16391, worktree `fts-q`) and a
**re-created** `paradedb/paradedb:0.26.6-pg16` on the same local endpoint
(`--name m3-paradedb-2`, 127.0.0.1:16550; `arm_postgres` drops and rebuilds its table and `bm25` index
per run, so the table state is not carried over) and the identical DSN.

**Every measured *data* value — `ranks`, `comparisons`, `verdict` — is identical, not merely every
score.** All five arms' `ranks` maps are equal (300 per-query ranks × 5 arms = **1,500 rank values, zero
differences**):

| arm | committed 12:06Z | repeat 19:15Z | ranks identical |
|---|---|---|---|
| `falkordb/tokens_off` | 0.7133 | **0.7133** | ✅ |
| `falkordb/tokens_on` | 0.9633 | **0.9633** | ✅ |
| `pg/tokens_off` | 0.7267 | **0.7267** | ✅ |
| `pg/tokens_on` | 0.9500 | **0.9500** | ✅ |
| `pg/native` | 0.9633 | **0.9633** | ✅ |

⛔ **The one measured field that changed is the timing block** — `elapsed_s` on all five arms (2.3→1.9,
2.3→2.1, 1.3→1.2, 1.4→1.3, 1.4→1.3), `ms_per_query` on all five, and `index_wait_s` on
`falkordb/tokens_on` (0.0→0.01). That is the box-load figure §4.5 already says must not be quoted as a
result (repeat 1.59 / 1.75 / 1.04 / 1.09 / 1.09 ms/q against 1.90 / 1.89 / 1.12 / 1.13 / 1.19). Neither
artifact records a graph name, host or port — the `m4q_191540_{on,off}` stamp is *recomputable* from
`measured_at` via `probe.py`'s `strftime("%H%M%S")`, not a recorded field.

⇒ **The rank order is reproducible across two runs and two independent lane containers**, so the k=3
non-significance, the k=4–6 band and the k ≥ 13 identity are properties of the two retrievers on this
corpus, not of one run's index build.

⚠️ **Provenance is not provable from the artifact alone, and this record does not claim it is.** Nothing
in either file names its container, host or port. What the pair *does* show is that the run-specific
fields diverge while every measured **data** value agrees — and that each run's `ms_per_query` is coherent
with its own `elapsed_s`. ⚠️ **Do not recompute one from the other directly:** the code rounds them
separately and from different precisions — `elapsed_s = round(elapsed, 1)` but
`ms_per_query = round(1000·elapsed/1200, 2)` from the **un**rounded duration
(`tools/m3_fts_leg_recall.py`), so the identity agrees only to about ±0.05 ms/q (e.g. 1000·1.3/1200 =
1.0833 against a committed 1.12). What is measured is that the timings are internally consistent and
coherent, not that one field is a function of the other. The container/worktree attribution above comes from
`tools/test_lane.py`'s naming (`fdb-lane-<sha1(worktree)[:10]>`) and the lane's own chronology, i.e. from
the environment, not from the artifact.

`verify_repeat.py` (this directory) is the standing check for the pair — it reports
`rank values compared: 1500`, `checks: 26, failed: 0`. ⛔ **It is an instrument, not a gate** (nothing in
CI runs it), and it is deliberately built to refuse the obvious cheat: in addition to the identity checks
it requires `measured_at`, `elapsed_s` and `ms_per_query` to **differ**, so a bare copy of `artifact.json`
fails it. It still cannot *prove* independent execution — see its docstring, which says so rather than
letting a green run imply more than it measures.

---

## 2. The mechanism: `_` is a word character in BOTH stores

M3 found that RediSearch keeps `web_search` as one token while `sparse.py` splits on `_`, so the
query addressed terms the index never holds. **M3 could not say what Postgres does — its own §2
flagged that as a declared break ("a difference here may be the analyser").** It is now measured, on a
five-row table (provenance: the SQL is inline below; there is no committed instrument for it, and
pg_search 0.26.6 / PostgreSQL 16.15 is part of the claim):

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
too.** This is why arm `pg/tokens_on` is the measurement that matters: `pg/native` is not "Postgres
with our tokeniser", it is "Postgres with Postgres' tokeniser", and it reached 0.9633 for the same
reason the graph leg does — it keeps the run intact.

The corroboration is in the artifact: `pg/tokens_off` produces **27 empty result sets**; `pg/tokens_on`
produces **zero** (the graph leg went 21 → 0 on the same queries).

---

## 3. Method — and where it is not a controlled experiment

**Corpus, queries, relevance judgements: M3's, untouched.** The pinned `population.json` (300 names,
digest `668229a6adeb9d0a`, 180 `definite` / 90 `ident` / 30 `path`) is read from M3's directory and
**not rebuilt** — a fresh harvest would have broken pairing (`#11901` measured the same directory
returning ~11 % fewer definite descriptions two hours apart).

**Metric: the same one.** `recall@k` of the FTS leg **in isolation**, paired by population id, tested
on the **discordant pairs only** (exact two-sided McNemar). No new metric, no new corpus, no new
relevance set. All `k ∈ {3,5,10,15}` are reported because no single width is "the" width (§0).

**Arms: M3's own functions, run twice.** `TORTOISE_UNDERSCORE_TERMS` is the product's own bisect switch
and `env_flag` reads it **at call time**, so flipping it between arms inside one process is the product
path, not a shortcut. `_set_switch()` refuses unless `underscore_terms_enabled()` actually moved —
otherwise every arm would silently measure one configuration and still print two different-looking rows.

### ⛔ THE DECLARED BREAK IN THE CONTROL — 125 of 300 rows are NOT this arm

`arm_terms` has a **degenerate branch**: when ≤1 token survives tokenisation there is no term list of
ours to hand over, so it sends the **raw sanitised query** — *verbatim what the `native` arm sends*.
On those rows `pg/tokens_on` **is** `pg/native`.

This is measured, not assumed: **125 of `pg/tokens_on`'s 300 rows are degenerate and their rank maps
are IDENTICAL to `pg/native`'s on all 125** (`artifact.json` → `degenerate_control_break`, `verified:
true`; the run **refuses** if any degenerate row's rank ever differs, because then those rows would not
be one arm and restricting them out would discard real signal).

⇒ **The full-population delta is diluted by 125 rows on which the two arms are one arm.** The number
that answers the question is the one restricted to the **175 rows where our term builder actually
ran**, and this brief reports it **beside** the full-population figure rather than instead of it
(`comparisons["TOKENS-CONTROLLED__…"]`). M3 declared this same break and published its own restricted
figure for the same reason; skipping it here would have understated the gap by 2.1 points at k=3 and
reported the −2.67-point k=5 cost as if it arose where the tokeniser ran.

**The token-set control is re-verified in this process.** With the switch OFF the run goes through
M3's `assert_terms_match` (byte-identity of the term list against `build_or_query`). ⛔ With it ON that
function **correctly refuses**: `recovery_independent == 0` — M3's recovery arm has completely collapsed
into the shipped arm, because the composites it would add are already emitted. That collapse is
**recorded as data** (`terms_census.on`), not worked around, and it is itself a finding: *the fix M3 had
to build an arm for is now the shipped path.*

**Other declared residuals — stated, not hidden:**

- **Index-time tokenisation is not fully controlled.** The graph leg writes through the real projection;
  the Postgres table is flat `(id, name)`. Both are queried by name, so the compared surface is the same,
  but they are different stores.
- **`pg/native` is not deployable as-is.** It hands the store a sanitised raw string, not the term list
  the product builds. It is the ceiling.
- **The corpus is a sample of strings captures contain, not a census of `:Object` rows** — same declared
  limit as `#11901`. Pinned and reproducible, not representative.
- **One box** — now **two runs on it** (§1.1). M3 also committed a repeat (`artifact-repeat.json`); the
two there are 29 s apart (`05:43:29Z` → `05:43:58Z`), so M3's pair does *not* cover a re-index window
drifting over hours. This record's pair is the stronger one on that axis: **7 h apart, on two different
lane containers**, and **rank-identical on all 1,500 rank values**. The residual that remains is
*one box* — nothing here asserts a cross-box result, and none is measured.
- **The whole corpus is 300 documents, and both scorers' IDF is N-dependent.** RediSearch TF-IDF and
  pg_search BM25 both weight a term by its inverse document frequency, which is a function of the document
  count — so the **k ≥ 13 identity** (and the k=3 non-significance) and the k=4–6 gaps are figures **at N = 300**, while M4's motivating graph is
  **20k → 90k nodes**. Low materiality for a name-identity lookup (the target is usually the only document
  holding every term), which is why it is declared here rather than treated as a blocker.
- **Four of the five fulltext labels are not modelled at all, at ANY width** — §0/§0.1. The width-3
  `object` leg is this corpus's surface and is cleared; the same index drop also removes FTS over
  `_FULLTEXT_INDEX_LABEL_FIELDS` = `Point`, `Event`, `Subject`, `Object`, `Source`. §0's per-label table gives
  each one's widths **as formulas**, because the set is open-ended (a caller-supplied `limit` exists) and a
  bare list of numbers was wrong twice. ⛔ **For those labels NOTHING is covered — not even widths ≥15:**
  the k ≥ 13 convergence that bounds wider Object widths is an `:Object` fact and does not transfer across
  labels. **This list is not claimed exhaustive** either — a new FTS read path added later is not covered.
- **The 4–6 band is significant on this surface** (full population −2.67 / −2.67 / −2.00, p = 0.039 /
  0.021 / 0.031; tokens-controlled −4.57 / −4.57 / −3.43, same p's) — and those are the pages the seed
  resolver consumes, even though no arm here models the `:Point` label it reads. Carried as an **open
  residual**, not dismissed. ⛔ **Not "the width-5 gap":** pages 4 and 6 are significant too, and an earlier
  cut that singled out 5 understated the residual it exists to flag.
- **`pg/native` switch-independence was measured, not assumed** — its rank map is identical across both
  passes (`native_switch_independence.identical_rank_maps_across_both_passes = true`), which is the
  self-check that it never calls `production_terms`.

---

## 4. Results

### 4.1 The paired tests, full population (n=300)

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
| `falkordb/tokens_on` → `pg/tokens_on` | **3** | **−1.33** | 11 | 15 | **0.557** |
| | 5 | **−2.67** | 1 | 9 | **0.021** |
| | 10 | −0.67 | 0 | 2 | 0.500 |
| | 15 | **0.00** | **0** | **0** | 1.000 |
| `pg/tokens_on` → `pg/native` | 3 | +1.33 | 4 | 0 | 0.125 |
| — what our tokeniser still costs vs Postgres' own | 5 | +1.33 | 4 | 0 | 0.125 |

### 4.2 The same, restricted to the tokens-controlled rows (175; 174 for the `tokens_off` pair)

| comparison | k | Δ pts | gained | lost | exact two-sided p |
|---|---|---|---|---|---|
| **`falkordb/tokens_on` → `pg/tokens_on`** | **3** | **−3.43** | **9** | **15** | **0.307** |
| — the honest headline (dilution removed) | 5 | **−4.57** | 1 | 9 | **0.021** |
| | 10 | −1.14 | 0 | 2 | 0.500 |
| | 15 | **0.00** | **0** | **0** | 1.000 |
| `falkordb/tokens_on` → `pg/native` | 3 | −1.14 | 9 | 11 | 0.824 |
| — the ceiling on the same rows | 5 | −2.29 | 1 | 5 | 0.219 |
| | 10 | 0.00 | 0 | 0 | 1.000 |
| `falkordb/tokens_off` → `pg/tokens_off` | 3 | +1.15 | 5 | 3 | 0.727 |
| — both *broken* tokenisers, **n=174** (this pair's OWN controlled population — the OFF state has 126 degenerate rows, not 125) | 5 | −1.15 | 0 | 2 | 0.500 |

⇒ On the rows where our tokeniser actually runs, Postgres is **3.43 pts behind at k=3 (p = 0.31, not
significant)** and **1.14 pts behind the ceiling at k=3 (p = 0.82)**. At the search surface's width
(k=10) the gap is **−1.14 pts, 0 gained / 2 lost, p = 0.50**. ⚠️ The `tokens_off` pair uses **n=174**:
the OFF state has its own degenerate set (126 rows), and the single row whose flag flips with the switch
is `in_progress` (`m3-000131`) — restricting it with the ON set measured **+1.14** where M3's committed
subset says **+1.15**, which is why the probe now derives the set **per switch state** and refuses if it
disagrees with the arm's own recorded `degenerate_n`.

### 4.3 Empty result sets

| arm | empty at k=3 |
|---|---|
| `falkordb/tokens_off` | 21 |
| `falkordb/tokens_on` | **0** |
| `pg/tokens_off` | 27 |
| `pg/tokens_on` | **0** |
| `pg/native` | 0 |

### 4.4 Where the residual lives (recall@3 by class, full population)

| arm | `definite` (n=180) | `ident` (n=90) | `path` (n=30) |
|---|---|---|---|
| `falkordb/tokens_off` | 0.9778 | 0.2000 | 0.6667 |
| `falkordb/tokens_on` | 0.9778 | 0.9444 | **0.9333** |
| `pg/tokens_off` | 1.0000 | 0.2000 | 0.6667 |
| `pg/tokens_on` | **1.0000** | **0.9667** | **0.6000** |
| `pg/native` | 1.0000 | **1.0000** | 0.6333 |

The full-population −1.33 pts decomposes as **+4 `definite`, +2 `ident`, −10 `path`**. Postgres is
*better* at exact-name and identifier lookups and *worse* at path lookups. ⚠️ `path` is 30 rows and the
whole-population p is 0.557; the per-class column is reported as **composition** (where the difference
comes from), not as a per-class verdict. That `pg/native` sits at 0.6333 on paths too says the path gap
is the **store/scorer**, not our term builder.

### 4.5 Cost

Both stores land within about **1 ms/query of each other at 300 documents**, and in **both** committed
runs Postgres was the faster of the two on every arm (primary 1.12–1.19 vs 1.89–1.90 ms/q; the §1.1
repeat 1.04–1.09 vs 1.59–1.75).

⛔ **That ordering is the only durable statement, and ms/query is NOT a result of this PR.** The envelope
tracks **box load**, not the stores: the primary run's is **1.12–1.90** and the §1.1 repeat's
**1.04–1.75**, both derivable from the two committed artifacts. Earlier cuts of this section cited a
single run's exact range, then a list of five envelopes, then seven — every one went stale as soon as
another run landed, and the last list carried figures from runs whose artifacts are not committed. **So
no run-count and no envelope but those two is quoted here**: the rest live in run logs that are not part
of the record, and quoting them would repeat the mistake this paragraph exists to correct.

The speed argument that actually matters belongs to M4 (`docs/evidence/12766-fulltext-restore/`) and is
about the **instance block** on restore, not query latency.

---

## 5. What this does NOT measure

- **The restore block itself.** M4 owns that: bystander worst ping **358.9 ms → 1535.2 ms**
  (20k → 90k nodes) with the index kept, **10.6 ms → 41.2 ms** dropped. Quoted here as context from the
  committed logs, not re-run.
- **Whether the index should move.** Not this lane's call (§0). What this run does settle is that the
  **one live path whose surface it models — the width-3 `object` leg, the capture-time noun prior — shows
  no detectable cost**; the four other fulltext labels that same drop removes do not.
- **A production graph.** Nothing here touched one: the FalkorDB target is this worktree's own private
  lane container (`tools/test_lane.py`; the primary run on `fdb-lane-643b66df89`, port 16391, the §1.1
  repeat on `fdb-lane-6bcdbd19fb`, port 16390 — each run gets its own `fdb-lane-<slug>`; throwaway `m4q_*`
  graphs);
  Postgres is a local `paradedb/paradedb:0.26.6-pg16` on 127.0.0.1:16550. ⛔ The `arm_falkordb` count
  assertion is **stale/contaminated-graph detection that runs AFTER the population write** — all 300
  `_upsert_object` rows land first, then the names are read back and `count(:Object)` is compared — so it
  refuses before the **query sweep**, never before the writes. What actually keeps this off a production
  target is the freshly minted throwaway graph name (`m4q_{stamp}_{on|off}`) on this worktree's own private
  lane container, not the guard.
- **`pg_search` at any other version.** 0.26.6 on PostgreSQL 16.15, the same pair M3 pinned. A
  different version could change the default tokeniser, which would change §2 — so the version is part
  of the result.
- **Any product change.** No tokeniser change, no index change, no new test, no new gate.

---

## 6. Reproducing it

```bash
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"

docker run -d --name m3-paradedb -p 127.0.0.1:16550:5432 \
    -e POSTGRES_PASSWORD=pg -e POSTGRES_DB=m3 paradedb/paradedb:0.26.6-pg16
docker exec m3-paradedb psql -U postgres -d m3 -c 'CREATE EXTENSION IF NOT EXISTS pg_search'

uv sync --all-extras          # the `postgres` extra (psycopg2) is NOT in the default env

uv run python docs/research/2026-12-08-13103-postgres-tokeniser/probe.py run \
    --pg-dsn 'host=127.0.0.1 port=16550 dbname=m3 user=postgres password=pg'
```

⛔ `uv sync --extra postgres` would **remove** `embeddings`/`parity` (see `AGENTS.md`); use
`--all-extras`. Without it `arm_postgres`'s bare `import psycopg2` raises `ModuleNotFoundError`. The
run takes ~5 minutes, most of it the graph arm's index build.
