---
title: "Measurement — the four-arm index/restore block matrix (M4, #13103)"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-07
subjects.team: epistemic-team
issue: "#13103"
aboutSubjects: Tortoise memory graph
aboutObjects: SEARCH-ARCHITECTURE.md, FalkorDB, fulltext index, vector index, graph-key DUMP/RESTORE, residency window, graph eviction
---

# Measurement — the four-arm index/restore block matrix (M4, #13103)

Measured at `chore/m4-fulltext-index-restore` on 2026-12-07, on a **disposable lane-local
container** (`fdb-lane-85308889d8`, `127.0.0.1:16391`, via `tools/test_lane.py up`), persistence
off (`save ""`, `appendonly no`). ⛔ No production graph, no `live-v5`, no customer graph.

> The measured artifact is the **FalkorDB engine image**, not this repository's tree. The tree
> hosts the harness. Engine: redis **8.6.3**, graph module **42006** (the CI pin), recorded in each
> committed log's `start` line.

**Verdict — a kept fulltext index DOES block the restore, and it blocks other tenants' queries:
319.0 ms at 20 000 nodes against a 2.4–3.0 ms idle baseline, and 1 566.5 ms at 90 000.** On
one engine and one payload its **RESTORE** is **5.5×** cheaper than the vector index's
(**0.346 s** vs **1.887 s** at 20 000; **5.9×** by block), and the two costs **add** (both =
**2.308 s**, against **2.164 s** predicted from the parts — **+6.7 %**, mildly super-additive). So
the window's fault-in has a **real cross-tenant stall** — it is a tail-latency
event, not an outage, and it is the cheaper of the two index costs rather than the expensive one.

| 20 000 nodes, 10.5 MiB | RESTORE | other-tenant query blocked | vs that arm's own idle |
|---|---|---|---|
| **A** no index | 0.069 s | **62.8 ms** | 26× (idle 2.4 ms) |
| **B** vector only | 1.887 s | **1 870.3 ms** | 623× (idle 3.0 ms) |
| **C** fulltext only | 0.346 s | **319.0 ms** | 118× (idle 2.7 ms) |
| **D** both | 2.308 s | **2 300.0 ms** | 767× (idle 3.0 ms) |
| *idle baseline (nothing in flight)* | — | *2.4–3.0 ms across the four arms* | *1×* |

⚠️ **The multiplier uses each arm's OWN idle baseline**, measured in the same run before that
arm's cycle — not one baseline stretched across all four. The per-arm values are 2.4 / 3.0 / 2.7 /
3.0 ms, so a single denominator would move B between 623× and 779×; the arm's own is the honest one.

---

## 1. The leg this settles, and why it was still open

> **On section references.** A reference to another document names it in place
> (`SEARCH-ARCHITECTURE.md` §7, `STORAGE-ARCHITECTURE.md` §12.1c). A bare `§N` in this README is
> one of *this* file's own sections — ⚠️ except that both §7s are in play: this README's §7 is
> "Reproducing" (the exit codes and the refusals), while the *leg* this record answers lives in
> `SEARCH-ARCHITECTURE.md` §7 and is always named.

`docs/architecture/SEARCH-ARCHITECTURE.md` §7's window **removes** the vector index from the graph
(`docs/architecture/STORAGE-ARCHITECTURE.md` §12.1c) and **KEEPS** the fulltext index **on the
stores that still carry one**. ⚠️ **That second half is no longer "because the index stays in the
graph"** — §6.2's original decision item 2 (the text index stays in the graph) was **REVERSED by
the owner on 2026-12-07 (`#15597`)**, and the move shipped: text reads go to the record first and
the graph answers the fall-through, so the graph keeps its fulltext index **only where no record
text reader is armed** (`tortoise/graph_text_index.py` → `record_lexical.armed()`; the embedded
lane, a self-hosted graph with no Postgres, or a record whose text leg was not set — unless an
operator pins `TORTOISE_GRAPH_FULLTEXT_INDEX`). **The block this record measures is the cost of
that surviving fallback leg**, which is exactly the cost §6.2's STATUS block cites as the reason
the move was made. The §7 record says of itself that the block was *"measured for the VECTOR
index; whether a fulltext or range index blocks a restore the same way is not measured in that
record"* — and hands that leg to M4.

`docs/evidence/12766-fulltext-restore/` settled the fulltext leg: it **does** block, 0.405 s
restore / 358.9 ms bystander at 20 000 nodes. That record is the prior work and this one extends it
rather than re-deriving it. **It also states what it could not do**, and those gaps are what
this matrix exists to close — ⛔ the first two rows are #12766's own words, the third is **this
record's observation** (that record never claims to have measured a both-index arm), so the column
header says which is which rather than counting them:

| gap (quoted from #12766, or observed here) | why it matters | what this record does |
|---|---|---|
| *"the vector comparison row is itself **cross-engine and cross-payload** (42201 / 9.66 MB at 20 000; 60001 / 43.19 MB at 90 000), which is why it is used for direction only"* | the one number `SEARCH-ARCHITECTURE.md` §7's feasibility worry rests on has **never** been compared to fulltext on a common engine and payload | all four arms here run on **one engine (42006)** and **one payload**, so the ratio is a ratio |
| its bystander *"does not measure **other graphs** specifically"* (its §10) | the stake is a **cross-tenant** stall, and a `PING` measures serving-ness, not another tenant's query | the bystander issues a **real Cypher query against a different graph** |
| ⚠️ **observed here, not stated there:** no arm carrying **both** indexes | nobody has measured whether the kept fulltext cost adds to the removed vector cost or is dominated by it | arm **D** |

## 2. The payload — and why these seconds are not #12766's seconds

Every node, **in every arm including the floor**, carries prose `content` (~12 words), a
flat-string `search_keys` (4 identifier tokens), an integer `score`, and a **384-d `vecf32`
`embedding`** (`tortoise/embeddings.py::EMBEDDING_DIM`, the pinned `bge-small-en-v1.5` encoder).

That is what makes A/B/C/D like-for-like — a vector arm is impossible on #12766's text-only payload
— and it is also the realistic Point shape, since a real Point carries text fields **and** an
embedding. ⚠️ **It also means these absolute seconds are NOT comparable to #12766's**: that
payload carries no embedding, so its 20 000-node `DUMP` is 1.11 MiB and this one is 10.5 MiB. What
is comparable across the two records is the *shape* of the answer, never the number.

⛔ `vecf32` is load-bearing, not style: #7846 §1 measured that a **plain float-list** `embedding`
is **not indexed at all** — `db.idx.vector.queryNodes` returns 0 rows with the index
`OPERATIONAL`. Every index arm gates on a **live query** before any timer starts and refuses
(exit 2) otherwise, and again **after** the restore.

## 3. Results — three sizes

| | 5 000 nodes (2.65 MiB) | 20 000 nodes (10.5 MiB) | 90 000 nodes (47.58 MiB) |
|---|---|---|---|
| **A** no index — RESTORE | 0.018 s | 0.069 s | 0.286 s |
| **A** block | — | 62.8 ms | 237.4 ms |
| **B** vector — RESTORE | 0.468 s | 1.887 s | 11.946 s |
| **B** block | 502.7 ms | 1 870.3 ms | 11 897.6 ms |
| **C** fulltext — RESTORE | 0.077 s | 0.346 s | 1.616 s |
| **C** block | 32.6 ms ⚠️ | 319.0 ms | 1 566.5 ms |
| **D** both — RESTORE | 0.541 s | 2.308 s | 14.270 s |
| **D** block | 503.4 ms | 2 300.0 ms | 14 219.1 ms |
| *idle baseline (query, worst)* | *2.1–5.9 ms* | *2.4–3.0 ms* | *2.0–3.6 ms* |
| DUMP | 0.022–0.039 s | 0.115–0.163 s | 0.587–0.655 s |

"block" is the worst **other-tenant query** latency whose probe overlapped the RESTORE phase, in
milliseconds. Sizes are **MiB** (`len(payload) / (1024 * 1024)`, the same divisor and the same unit
`#12766` labels `1.11 MiB` — a multiplier mixing the two units mixes index type with unit, which is
why that record refuses one). ⚠️ **The JSON key is still `dump_mb` and the committed logs' summary
line still prints `MB`; both hold THIS MiB value** — the relabel postdates those logs, and renaming
the key would make the committed artifacts stop matching the harness that produced them.

⚠️ **That figure rests on 0–2 samples per arm, not a distribution** —
which is the design working, not a defect: the poll is 50 ms and `socket_timeout` is far above any
block, so ONE probe is in flight across the whole restore and its latency **is** the outage. The
11–14 samples per arm in the JSON are the WHOLE-CYCLE set; `during_restore.query_samples` is 0–2
(0 in the 5 000-node floor, which is why that cell is `—`) and is printed precisely so this is not
read as a distribution. A single sample cannot give a p99 — what it gives is the outage's duration,
and the consistency across three sizes and four arms is the check on it.

Four readings:

1. **The block IS the restore.** At 20 000 and 90 000 the other tenant's worst query tracks the
   restore duration (B 1 870.3 / 1 887 = **0.99**; C 319.0 / 346 = **0.92**; D 2 300.0 / 2 308 =
   **1.00**; at 90 000, C 1 566.5 / 1 616 = **0.97**, B 11 897.6 / 11 946 = **1.00**). A restore
   that were merely *slow* would leave the other tenant answering at its **2.0–3.6 ms** idle
   baseline throughout; it answers **nothing** for the duration instead. ⚠️ **The 5 000-node
   fulltext arm is the exception** — 32.6 / 77 = **0.42** — and that is the undersampling the ⚠️
   below describes, not a different shape: at 77 ms the block is barely one poll wide. Zero failed
   samples in any arm: the instance is **blocked, never dead**, and it recovers the moment the
   restore returns.
2. **Its RESTORE is 5.5–7.4× cheaper than the vector index's on the same engine and payload** —
   6.1× at 5 000, **5.5× at 20 000**, 7.4× at 90 000 (by **block** the pairs are 15.4× / 5.9× /
   7.6× ⚠️ — the 5 000 pair is inflated by the same undersampling). These are like-for-like
   **restore** ratios, which #12766 could not produce.
   ✅ **At the same node count its cross-engine figure was inflated:** that record put the
   20 000-node difference at **7.30×**, measured across two graph modules and payloads of 9.66 MB
   vs 1.11 MiB; on one engine and one payload the same comparison is **5.45×**. So part of that
   7.30× was engine and payload, not index type — the direction stood, the multiplier did not.
   ⚠️ The ratio is **not** monotonic in size (6.1× → 5.5× → 7.4×), so "5.5×" is a 20 000-node
   figure and quoting it as the general one would repeat the same over-read in the other
   direction. What holds at all three sizes is the **direction**, not a constant.
3. **The two costs ADD.** D ≈ B + C − A: predicted 0.527 / 2.164 / 13.277 s against measured
   0.541 / 2.308 / 14.270 s — **+2.5 % / +6.7 % / +7.5 %** (from the unrounded log values;
   subtracting the 3-dp rounded figures would read +2.7 % at the low end), mildly super-additive at
   the larger sizes and never multiplicative. So keeping the fulltext index costs *on top of*
   whatever the vector index costs, and removing the vector index (as `STORAGE-ARCHITECTURE.md` §12.1c does) leaves the
   fulltext cost standing rather than absorbing it.
4. **The cost is real at the top of the range.** 319 ms is a tail-latency event for every other
   tenant; **1.57 s at 90 000 nodes is not small**, and at that size the fulltext arm's own idle
   baseline is **3.6 ms**, so the pause is **435×** it (and the vector arm's is 5 949×). This is the
   same conclusion #12766 reached for fulltext alone, now with the vector arm and D measured.

⚠️ **The 5 000-node fulltext block (32.6 ms) is UNDERSAMPLED, not absent.** The bystander samples
every 50 ms, so a 77 ms block is only ~1.5 intervals wide and the probe may not be in flight across
it. The 5 000 fulltext row is reported for completeness; **the verdict rests on the 20 000 and
90 000 rows**, which are 6× and 31× clear of the resolution limit.

## 4. The bystander — a query on ANOTHER graph, which #12766 could not do

The bystander is **two independent probes on two connections in two threads**: a `PING`, and a real
Cypher query (`MATCH (n:Other) … RETURN count(n)`) against `t_13103_other_tenant`, a **different
graph in the same instance** carrying 1 000 nodes. Both are sampled every 50 ms, and
`socket_timeout` is set far above any block so **one probe spans the block and its latency IS the
outage** (#7846 §3a's trap: with a short timeout `redis-py`'s default `Retry` lists `TimeoutError`
in `supported_errors`, so a blocked probe is silently retried and returns the **retry-summed** wall
time — a true number that cannot tell one 1.5 s stall from four 0.4 s ones).

The idle baseline is taken **per arm, in the same run**, with the graph fully built and indexed but
nothing in flight — so a busy reading is always read against a same-run baseline, never a number
carried from elsewhere.

## 5. Two instrument corrections — both were false results first, and both are kept in the code

These are recorded because each produced a **plausible, wrong** answer, and either would have
changed the verdict.

1. **A single-threaded bystander that PINGed then queried reported 1.2 ms against a 192 ms block.**
   The `PING` absorbed the block, so the query always began after it ended — reporting *"the other
   tenant was never stalled"* while the instance answered nothing. **Fix:** two connections, two
   threads, independently in flight. Confirmed by the fix, not by reasoning: the query then reported
   **185.1 ms** against a 187 ms restore. ⚠️ **These four figures (1.2 / 192 / 185.1 / 187) are from
   an EARLIER, UNCOMMITTED run of this harness** — the committed logs are all from the corrected
   instrument and carry no such pair. They are cited because the defect is worth recording, not as
   evidence for any published number.
2. **The cycle contains TWO blocking operations, not one.** The whole-cycle bystander charged the
   `DUMP` to the cycle: the **20 000-node floor arm's committed log records `during_dump.ping_worst_ms`
   = 107.5 ms and `during_dump.query_worst_ms` = 104.8 ms against a `restore_s` of 0.069 s**
   (`matrix-42006-20000.log`), i.e. the floor's largest stall is the `DUMP` of a 10.5 MiB payload,
   **not the restore**. Without attribution the floor reads as a restore block it does not have, and
   every index cost is inflated by it. **Fix:** each sample is attributed to the phase its **span
   overlaps**. ⚠️ Start-time attribution would be wrong for the same reason in the other direction:
   the probe that spans a block **started before** it, so a start-time filter discards exactly the
   sample that measured the stall. (An earlier uncommitted run reported this defect as 109 ms in a
   67 ms restore; the committed figures are the 104.8 / 107.5 / 68.9 above.)

The committed runs carry `during_dump` and `during_restore` as separate JSON objects; the logs' own
`DUMP blk` column (not reproduced in §3, whose DUMP row is the dump's **duration**) shows the `DUMP`
is a real, separate contributor — up to **104.8 ms at 20 000** and **475.8 ms at 90 000** — that the
window pays on the way out as well as on the way back.

## 6. The consequence, stated plainly

**Yes — the window's fault-in has a real cross-tenant stall, and the number is 319 ms at 20 000
nodes and 1.57 s at 90 000.** A kept `db.idx.fulltext` blocks the whole instance exactly as the
vector index did; it is simply the cheaper of the two. ⚠️ **"A kept index" means a store that
still carries one** — since `#15597` that is the fallback case (no armed record text reader; §1
above), not every store.

That does **not** make "drop the fulltext index from the graph" the change this measurement argues
for, and the distinction is the point of this section:

- **Do not read this as an argument against the move to Postgres. The move already happened.**
  `SEARCH-ARCHITECTURE.md` §6.2's STATUS records the owner's 2026-12-07 ruling (`#15597`) — text
  search moves to the record, and the graph keeps the index **only where no record text reader is
  armed** — and it cites this cost as its reason. So this record does **not** recommend relocating
  text search (there would be nothing left to relocate on an armed store **by default** — ⚠️ not an
  absolute: `TORTOISE_GRAPH_FULLTEXT_INDEX=1` forces the graph index on even when a record is armed,
  and a store whose retirement the engine refused still carries one, so "armed" does not mean
  "index-free"), and it is **not** a
  reopen of a live decision: it measures what the surviving fallback leg still costs. The one
  thing this record's numbers *could* be read as supporting is **widening
  `restore_graph_key_safe`'s drop set** so that even the fallback leg's index does not rebuild
  across a `RESTORE` — and whether that is armed is not this lane's decision (next two bullets).
- **The cheap lever was measured by #12766, on THAT RECORD's payload — not on this one.** Dropping
  the fulltext index *before the `DUMP`* took the bystander to **10.6 ms / 41.2 ms** there, because
  the rebuild moves to a background build. ⚠️ **That is not a throughput-free property and this
  record does not test it on its own 10.5 / 47.58 MiB payload:** #12766's own numbers put the whole
  cycle at **0.536 s dropped vs 0.422 s kept** at 20 000 (**+27 %**, not a wash — that record's
  wording, which this one should not have repeated), its §10 states the background build is *"not
  attributed"*, and it calls the mitigation *"a proposal, not a behaviour"*. So: **the restore-step
  block is removable this way on a measured payload; whether it is removable on this one is
  unmeasured, and arming it is not this lane's.** The mechanism is a few lines, though:
  `tortoise/graph_key_restore.py::restore_graph_key_safe` already drops **VECTOR** definitions and
  deliberately tolerates `RANGE`/`FULLTEXT` (`_NON_VECTOR_TYPES = {"RANGE", "FULLTEXT"}`,
  `tortoise/graph_key_restore.py`), so the lever is **widening its drop set** — not a migration of text
  search.
- **Whether that is armed is not this lane's decision.** It is a code change with a correctness
  surface (#12768: a payload-carried range index already answers *short* after a restore), and it
  belongs to the issue.

### ⛔ Contradiction test

The recorded decision in scope is **`SEARCH-ARCHITECTURE.md` §6.2 — REVERSED on 2026-12-07 by the
owner's ruling recorded there (`#15597`): the text index has MOVED to the record, and the graph
keeps it only where no record text reader is armed.** This lane **does not reverse that decision
and does not propose to** — it produces the number the decision was made on, and the number the
surviving fallback leg still pays.

⛔ **The earlier form of this section named "§6.2 decision item 2: the fulltext index STAYS in the
graph" as the live decision and concluded that "the measurement supports keeping it". That was
false at the merge target and is corrected here** (M4 review, cycle 1) — the record it cites is
`SEARCH-ARCHITECTURE.md` **§6.2, whose heading reads "the text index has MOVED (owner ruling
2026-12-07, `#15597`)"**, and the reversal is restated in §9.1's *"This paragraph described the
pre-#15597 placement and no longer does"* paragraph. ⚠️ **Cited by section, never by line number:**
an earlier form of this sentence gave `:311` and `:962`, and the second one **pointed at a different
paragraph from the moment it was introduced** — the `#15546` residency-router paragraph, not the
reversal. So a line citation into a document a change edits cannot stay true, **and one that was
wrong to begin with does not announce itself** — it is only caught by opening the line. The statement
it was meant to cite lives in §9.1's pre-#15597 paragraph (and §6.2's heading). Item 2 is the *pre-move*
decision, it was reversed, and
`tortoise/graph_text_index.py` implements the reversal. Nothing in this record measures an **armed
store whose fulltext index has been retired** — that store rebuilds no index, so the arm would
measure the floor — and this harness never builds one there. ⚠️ **That is not the same statement as
"index absent":** arm **A** (`noindex`) is index-free for a different reason (it is built with no
index at all) and it **is** measured and published — it is the floor the other three arms are
subtracted from. ⚠️ **And "armed" still does not mean "index-free"**, for the two reasons §6's
first bullet gives: an operator pin (`TORTOISE_GRAPH_FULLTEXT_INDEX=1`) is read *before*
`record_armed()`, and a store whose retirement the engine REFUSED keeps its index
(`REFUSED_MARKER_KEY`). This record measures neither of those two shapes, and its numbers apply to
them — they are the stores where the drop-set lever of §6 and the placement §6.2 settled are the
same question.

What the numbers do **not** license is a *reversal of the reversal* — reading "fulltext is the
cheap index" as a case for putting text search back in the graph. The 5.5× is the fulltext arm
against the vector arm **on one engine and one payload**; it says the vector leg was the expensive
one, not that either belongs in the graph. If a later lane wants that argument, it is **a reopen
argued on `#13103`/`#4051` with these numbers** — not a change to be made in an evidence record.

`#13082` (the graph is a capped projection, the record is the source of truth) and `#13989`
(curate, don't refuse) govern the surrounding design; neither is touched or contradicted here.

⚠️ **One distinction worth stating so this is not over-read.** The block measured here is the
**graph-key restore** (`DUMP` → `DEL` → `RESTORE`), which is the operation that puts a demoted
subgraph **back**. It is **not** the search-path fault-in armed by PR #15448: that leg *"restores
nothing — it answers from the record and returns"*, so it rebuilds no index and this measurement
says nothing about it. The two are different operations that share the word "fault-in".

## 7. Reproducing

```bash
# ⛔ the lane's private container — never the shared localhost:6379 on a cell
uv run python tools/test_lane.py up          # prints the port; this record used 16391
docker exec fdb-lane-<id> redis-cli CONFIG SET save ""
docker exec fdb-lane-<id> redis-cli CONFIG SET appendonly no

# all four arms at one size (~30 s at 5 000, ~1.5 min at 20 000, ~6 min at 90 000)
uv run python docs/evidence/13103-m4-index-block-matrix/index_block_matrix.py 16391 20000

# one arm only
uv run python docs/evidence/13103-m4-index-block-matrix/index_block_matrix.py 16391 20000 \
    --arms fulltext-kept
```

The harness **writes nothing itself** — the committed logs were produced by teeing its stdout under
`bash -o pipefail`, so its exit status is not masked by `tee`'s.

**Exit codes: 2 = INVALID HARNESS.** Any of these suppresses the table — the list is not counted
here, because a numeral kept against a list drifts: the server reports no graph module; the index
was not populated before the restore; it did not come back populated after it; the payload did not
come back whole; either bystander probe took no successful samples at all — the QUERY probe's
columns would render `—` and so would the PING one, while the arm exited 0 with no reading (see §9;
⚠️ it is NOT that an empty set reads as `0.0`, which is `#12766`'s `Bystander.worst_ms` mechanism,
not this harness's); or — **index
arms only** — no bystander sample overlapped
the restore window, which is the cell the verdict rests on; **or the per-arm `idle_baseline()`
collected no query sample, or lost one** — the baseline is a DENOMINATOR, so with none collected the
elevation test has nothing to divide by, and with one LOST it can only be *understated*, which is the
one direction that lets a gate pass that should not (§9 records the same two baseline refusals).
⚠️ The window refusal is **fail-closed for two
different situations and the message names them**: an instrument that missed the block, and a
restore **shorter than the 50 ms poll**, which is a valid harness measuring below its own resolution.
No committed arm hits it (the smallest index-arm restore is 77 ms).

⚠️ **Its sibling closes the PARTIAL case, which every other refusal above misses because they are
all EMPTY-SET tests.** A probe that *raises* is never appended to the sample list (the `except` branch
counts it and moves on), so `_stats` only ever sees the survivors — an arm
that kept one query sample and lost one still passed all of them and printed a `RESTORE blk` built
from the survivors. The block is the **MAX** of the samples, so a lost probe can only **understate**
it — and the probe in flight across the rebuild is the one a client gives up on first, i.e. the most
likely to have been the long one. So a non-zero **QUERY** failure count refuses too: a partial
reading on the cell the verdict rests on is the same false pass as `—` over it. A partial **PING**
loss is *reported* on **stderr** instead of refusing, because the module docstring's own tiering
says no row's verdict rests on that column (empty PING already refuses, above) — and stderr keeps
the committed **stdout** artifacts byte-reproducible. No committed arm loses a sample of either
kind: `bystander_failed_samples` is `0` in all twelve JSON lines.

⚠️ **The partial-set refusal was proved to fire, not asserted.** Driven against a disposable lane
(`tools/test_lane.py`, 20 000 nodes), with the REAL harness and only the query probe's loop patched
to lose **one** sample inside the arm: it printed
`INVALID HARNESS: the other-tenant QUERY probe lost 1 sample(s) in arm 'fulltext-kept' and kept N …`
on **stderr**, printed **no table**, and exited **2**. ⚠️ `N` is that run's **survivor** count — 11
and 12 on two of this lane's runs, because the poll period decides how many fit in a cycle — so it
is quoted as a variable on purpose; only the failure half (`lost 1`) is fixed.

⚠️ **The clean arm that shows the gate is not permanently red is a SEPARATE run of the same patched
driver, and the difference is WHEN the patch armed — not where some first attempt happened to
land.** The pre-cycle `idle_baseline()` runs for every arm *before* the arm's own bystander, so it
is always the process's first query probe:

- **clean-arm run** — the patch armed at process start, so its one intended loss was consumed by that
  **pre-cycle baseline** bystander and the arm's own loop ran **unmodified**: `0.316 s` restore /
  `254.7 ms` block, exit 0.
- **refusal run** — the patch armed only *after* the baseline returned, so the loss fell **inside the
  arm's own probe set** and the refusal fired (above).

One lane, one patched driver, **two runs of that pair**, distinguished by the arming point. §9 records
the measurement spread the clean-arm run implies for the committed `319.0 ms`.

⚠️ **Both QUERY-probe refusals are evaluated BEFORE the index-arm window and elevation refusals, and
that order is nearly all of the diagnosis.** Two mechanisms force it:

- `_stats` returns `samples: 0` for an empty list, so a probe that raises on **every** attempt ALSO
  satisfies the window test — which reports *"either the block fell between polls or the restore is
  shorter than the 50 ms poll interval"*, two causes that are **both false** when the probe is
  erroring, and buries the message carrying the failure count.
- The elevation test reads `worst <= that arm's own idle` and blames *"the probe(s) that overlapped
  the window did not span the block (they finished before it began, began after it ended, or nothing
  was rebuilt —"* … —
  also **false** when the block's own sample was the one discarded. ⚠️ **The quote stops there on
  purpose**: long verbatim quotes of a message drift from the f-string that prints it, and every one
  in this § is checked against the code. ✅ The message names **all three**,
  and the third is the one this record exists to catch: an arm whose RESTORE loses the index data
  comes back with **no rebuild**. ⚠️ **What its probe then reads depends on the size, and the record's
  own floor cells say so** — at **5 000** nodes the floor's restore is `18 ms`, well under the 50 ms
  poll, so the overlapping query can sit at the arm's idle and the elevation test fires; at
  **20 000** and **90 000** the floor *itself blocks* (`62.8 ms` and `237.4 ms` against a `2.4` /
  `3.6 ms` idle), so a floor-speed restore is still **26× / 66×** idle and the elevation test does
  **not** fire — there the post-restore population check is the catcher, and it speaks twice: `await_index`
  refuses with "did not reach OPERATIONAL with N documents within …s", and
  `assert_indexes_populated(..., "after restore")` names the other shape, "present and not populated". So the third
  cause is real at every size; **which gate catches it is not**. Of the two **probe** misses, the
  likelier at these sizes is the second: at a
  50 ms poll inside a 77 ms restore, an overlapping sample that began *after* the block ended is
  counted by the overlap filter and sits at idle. The
  5 000-node fulltext arm reaches exactly that shape if its block sample is lost:
  32.6 ms block against a 5.9 ms idle, and the survivors land at ~1.2–1.4 ms.

Proved, both ways, against the disposable lane: with the query loop patched to raise on every
attempt an index arm reports `INVALID HARNESS: the other-tenant QUERY probe took no successful
samples in arm 'fulltext-kept' (20 failed) …` and exits 2; with **one** sample lost it reports the
`lost 1 sample(s) …` message and exits 2. The order is safe in the other direction because both
branches read the **whole-cycle** list, so neither can pre-empt a legitimate zero-overlap run on a
live probe; and a clean run after the reorder still emits its table and exits 0 (`5000`-node
`fulltext-kept`: `0.076 s` restore / `37.7 ms` block, against the committed `0.077 s`).

⛔ **A COUNT IS NOT ELEVATION, so an index arm refuses on a second test too.** Attribution is by
**overlap**, so a probe that finished *before* the block began still counts as an overlapping
sample; against a sub-100 ms restore, every overlapping probe can land in the calm before the block,
the count is non-zero and the worst reading is at the arm's idle — and the arm would report *no
block* for an index it never observed under load. So an index arm whose worst overlapping query is
**not above its own idle baseline** also refuses: a reading gap is never a measurement. No committed
arm hits that either (§3: every index arm's block is 5× or more above its own idle).

Exit 2 prints the refusal on stderr and never prints a table.

## 8. Committed logs

| file | what it is |
|---|---|
| `matrix-42006-5000.log` | 5 000 nodes, four arms |
| `matrix-42006-20000.log` | 20 000 nodes, four arms — the §3 headline table |
| `matrix-42006-90000.log` | 90 000 nodes, four arms |

Raw stdout: one JSON record per arm (with `during_dump` / `during_restore` / `idle_baseline`) plus
the summary table, engine header on line 1, so each log names its own provenance. ⚠️ **These logs
predate later harness changes, and the list is not counted here** — a numeral kept against a list
just drifts (the rule §7 states for the exit codes). Each change below leaves every number where it
is, and each is named so a later lane can tell what produced these logs:

- their summary line says `MB` for a **MiB** value (a label edit);
- their rendered baseline footer prints **one arm's** idle reading for all four — the JSON lines
  carry all four, only the footer is lossy, so a ratio computed from that footer can differ from
  §3's (divide by the arm's own `idle_baseline` in its JSON line);
- their table's last column is headed `samples` with nothing saying what it counts, and it is the
  WHOLE-CYCLE set — the harness now heads it `cycle samples` and prints the two footer lines that
  name what the block columns rest on, because a bare `samples 12` beside an 1870.3 ms block reads
  as twelve probes on that cell when the cell's own `query_samples` is 1;
- `build_other_tenant` was rewritten from the `falkordb` writer to a raw `execute_command` with a
  literal `UNWIND` — measurement-neutral: it builds the bystander's scenery, and nothing in it is
  timed;
- `build()` in `fulltext_restore_cost.py` — the function that shapes every arm's MEASURED payload —
  collapsed its two `writer.query` branches into one call with a concatenated `embedding_clause`,
  in the same commit as the rewrite above. ⚠️ Measurement-neutral, and worth naming precisely
  because this one is NOT bystander scenery: the cypher **each** branch builds is unchanged by the
  collapse (the `with_embeddings` arm still carries `SET p.embedding = vecf32(r.emb)`, the other does
  not), and every committed arm reaches it through the same `prepare(..., with_embeddings=True)`;
- the exit-2 refusals **added below** were not in the harness that produced these logs; the rest of
  §7's list was. ⚠️ **The added set is named, not counted** — §7's reason applies here too, a numeral
  kept against a list drifts. What was added: the index-arm zero-overlap refusal, the elevation
  refusal, the missing-baseline refusal, the idle-baseline partial-loss refusal (a lost baseline
  sample is the DENOMINATOR of every elevation test, so a partial loss there can only understate it)
  and the lost-QUERY-sample refusal. A reader who needs the
  current set should read §7/§9, not this bullet.

⚠️ The JSON key `dump_mb` is **retained, not a leftover**: it is a MiB figure under a MiB-ish name,
kept because renaming a key in a record another lane may already cite costs more than the name does.
It is a decision, not an un-finished edit.

Their measurements are unaffected; a fresh run prints MiB, names each arm's own baseline, and
refuses rather than printing `—` or a non-elevated block.

## 9. What is NOT measured (residuals, stated rather than assumed)

- ⛔ **The vector arm's HNSW parameters are NOT production's, and that direction UNDERSTATES the
  vector cost — so it does not weaken the verdict.** `VECTOR_DDL` pins `M: 4,
  efConstruction: 200`, which is `#7846`'s own measured harness form, not the production index.
  The projection resolves its API through `_ensure_vector_index_api` — which **creates
  nothing** (on a store whose replacement is armed it *drops* a `VECTOR` index it finds, via
  `vector_index_drop_statements`); creation is delegated to `_create_vector_index_api`, which
  tries the PROCEDURE form
  (`CALL db.idx.vector.createNodeIndex('Point','embedding',384,'HNSW')`) first and the cypher
  `OPTIONS {dimension: 384, similarityFunction: 'cosine'}` form only as a fallback — and **neither
  pins `M` or `efConstruction`**, so production runs the engine defaults (16/200/10; see
  `tests/test_7846_index_safe_restore_guard.py`).

  ⛔ **Do NOT cite a restore time from this.** `M` is load-bearing for HNSW **BUILD** cost:
  `tortoise/graph_storage.py`'s 2026-10-08 table — a **standalone build**, graph module **60001**,
  20 000 x 384-d, `used_memory` delta with persistence off — puts **191.8 s at M=4 against 436.5 s
  at M=16/efC=200**, about 2.3x. Those absolute seconds are **another engine's BUILD**, and they are
  **~65–230x** off the operation this record measures: arm B's 20 000-node M=4 **restore** is
  **1.887 s** here and `#7846`'s own 20 000-node vector restore is **2.955 s**, so 191.8 s is
  65x/102x and 436.5 s is 148x/231x those two. So the carried fact
  is the **M-effect** (cheaper at M=4), not the seconds — which is why arm B/D here are if anything
  *faster* than production would be, making "fulltext is the cheaper index" hold **a fortiori** and
  the 5.5x a harness-M figure rather than an inflated one. A later lane that needs the production
  number must re-measure against the projection's DDL.
- **There is no `RANGE` arm, so the range half of the `SEARCH-ARCHITECTURE.md` §7 leg is NOT settled here.** The leg this
  record answers is stated in `SEARCH-ARCHITECTURE.md` §7 as *"if a kept `db.idx.fulltext` — **or a
  range** — index blocks a restore the way the vector index did"*, and `ARMS` carries four arms over
  **VECTOR** and **FULLTEXT** only (`index_block_matrix.py`, `ARMS`). The ✅ in `SEARCH-ARCHITECTURE.md` §7 was narrowed to
  the fulltext half for this reason. What the range index actually costs is where it was measured, and
  it is **partial**: #12766 §10 measures the range block at **90 000 nodes** (329 ms window, 217.6 ms
  caught) and only calls 20 000 *consistent* with a block (80 ms window, 15.3 ms caught), and #12768
  records that a payload-carried range index **answers short** after a restore — a correctness
  surface that outranks the scheduling one this record is about. A later lane that needs the range
  number should read those two, not this table.
- **The 5 000-node fulltext block is undersampled** — see the ⚠️ in §3. The 50 ms poll bounds
  resolution, so blocks under ~100 ms are caught only by luck.
- **The during-restore block is 0–2 samples, deliberately.** See the ⚠️ in §3: one probe spans the
  block by construction, so the figure is the outage's **duration**, not a latency distribution, and
  it cannot yield a p99. Zero samples failed in any arm (checked in every JSON line). The harness
  now **refuses (exit 2)** on an INDEX arm that records zero overlapping restore samples, on an arm
  whose worst overlapping query is not above that arm's own idle baseline, on a run whose **idle
  baseline collected no query sample** at all (no denominator is not a disabled gate) or **lost one to
  an exception** — ⚠️ the baseline is the **denominator** of every elevation test, so
  a partial loss there can only *understate* it, which is the one direction that makes a gate pass
  that should not — **or** on
  an arm that **lost** a QUERY sample to an exception (a partial set is not a reading either — §7:
  the block is a MAX, so a lost probe can only understate it) — the first is exactly the cell
  the verdict rests on and would otherwise print `—` and exit 0; the second catches the overlap
  filter counting a probe that finished before the block began (or one that began after it ended),
  which would print a *calm* number and exit 0. None of them fires on any committed arm: not one of
  the twelve JSON records has a non-zero failure count, in the arm or in `idle_baseline`.
- **The two phase columns are not a partition of the cycle, and must not be added.** The overlap test
  charges a probe in flight across the boundary to **both** windows, and the `DEL` between them is
  sub-millisecond (0.4–0.8 ms across the committed logs), so the boundary is effectively a point:
  any probe in flight across it is charged to both. ⚠️ **What the 90 000 floor arm's aggregates do
  and do not pin:** `during_restore` is `{query_samples: 1, query_worst_ms: 237.4}`, and `worst` is a
  max, so the **475.8 ms probe cannot have been in the restore column** — that much IS established.
  The **237.4 ms probe's start is not** pinned: because the filter is *overlap*, a probe starting up
  to 237.4 ms before the window opened (≈0.414–0.652 s, inside the dump) also qualifies and leaves
  the worst unchanged, so whether it additionally spanned the dump **is not established** — an
  earlier revision of this bullet asserted that it was restore-only, which the aggregates cannot
  support. The non-partition property follows from the windows and the overlap rule themselves, not
  from this pair, and it moves no published verdict: the index arms' restores outrun their dumps by
  **2.5–24×** (vector 12.2–19.3×, fulltext 2.5–3.4×, both 15.3–24.3×).
- **In the `both-kept` arm the two kinds share one catalogue row** (both are declared on `:Doc`), so
  `numDocuments` is not independent per kind and the VECTOR entry carries the FULLTEXT term count
  (`terms` 25 035 / 450 035 in the logs). Population independence comes from the **live probe**, not
  the document count — `hits` is 3 for VECTOR and 1 250 / 5 000 / 22 500 for FULLTEXT.
- **The reported payload size is the FIRST arm's, not a per-arm constant.** It varies by 0.01 MiB
  from arm to arm (5 000: 2.64 for `both-kept` vs 2.65 for the rest) because `DUMP` output varies
  slightly; the header shows the first arm's value.
- **One bystander query shape.** `MATCH … RETURN count(n)` over 1 000 nodes measures *serving-ness
  of the instance*, not a realistic mixed workload. A query that is itself expensive would respond
  differently; what is measured is that the instance serves **nothing** while it rebuilds.
- **No CPU, thread or utilisation datum.** `thread_count` is `null` in every log (the module's args
  are recorded, the field is not exposed). That the extra time sits **inside** the `RESTORE` call is
  measured; "CPU-bound" is **not**.
- **One engine.** Graph module **42006** (`falkordb-server:v4.20.6`, the CI pin). #7846 swept three
  engines for the vector block; this record does not repeat that sweep for fulltext or for D, so
  **no cross-engine claim is made**.
- **The payload shape is realistic but modest.** ~12 words of prose plus four tokens per node. Much
  longer prose, or many more `search_keys`, builds a larger inverted index and a longer rebuild —
  the **ratio** should hold, the **absolute seconds** will move.
- **Run-to-run variation is not characterised at the small sizes.** An **UNCOMMITTED re-run** at
  5 000 nodes (no log file holds it — §8's three logs are the committed set) with the *final* harness
  gave **0.494 s / 0.089 s** for vector / fulltext against the committed **0.468 s / 0.077 s** — a
  **5.6×** ratio against 6.1×, so the shape and direction reproduce while the absolute seconds move
  **+5 % / +16 %**. Do not cite 0.494 / 0.089 as a measurement. ⚠️ **The 20 000 fulltext arm was also
  measured twice by this lane, and that pair moves more:** §7's clean-arm run gave
  **0.316 s / 254.7 ms** against the committed **0.346 s / 319.0 ms** — **−9 % / −20 %**. ⚠️ **Its
  provenance, stated once:** real harness, same build and same server, driven from a process that
  patched the query probe's loop to lose **one** sample — armed at process start, so in THAT run the
  loss was consumed by the arm's **pre-cycle idle baseline** and the arm's own loop ran
  **unmodified**. Nothing about the arm's numbers came from patched code. ⚠️ **That baseline loss is
  exactly the shape the harness now REFUSES** — the baseline is the denominator of every elevation
  test, so a partial loss there can only understate it (the refusal was added after this run, and
  §7 states the rule). The reading stands because the test it feeds was never marginal: the arm's
  block was **254.7 ms** against a baseline `worst` of **3.6 ms**, **~70x** clear of
  the `_blocked <= _idle_worst` threshold, so no plausible baseline reading changes the verdict. So **319.0 ms
  carries at least that spread**, and a reader comparing it with
  another day's figure should not read a sub-20 % difference as a signal. ⛔ **The DIRECTION survives
  that move; the multiplier does NOT** — with the vector side held at its committed `1.887 s` /
  `1 870.3 ms` (only the fulltext arm was repeated at 20 000, so no second vector reading exists),
  the clean-arm figures give **5.97× by restore** and **7.34× by block**, not 5.5×/5.9×. Quoting the
  5.9× after a −20 % move would be a 24 % over-read, which is the same class §3 refuses for the
  cross-engine 7.30×. The 90 000 arms were run once each; repeat-run spread there is
  **not** known.
- **No production path was exercised.** This measures the *engine operation* the graph-key restore
  performs. `restore_graph_key_safe` is *read*, not edited, and **no production call site drives it
  today** (#12766 §10 records the same; `cache_eviction.py` decides eviction, it does not restore).
  The drop-first lever in §6 is therefore a **proposal**, not a behaviour.
- **The D arm's super-additivity (+2.5 %…+7.5 %) is not explained.** The costs are close enough to
  additive to say "the two add"; they are not close enough to say "the engine does exactly B + C".
  No mechanism was determined.
