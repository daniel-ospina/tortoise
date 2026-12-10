# `mcp-selection/` — given a real query and a realistic tool load, which tool?

`evals/mcp-surface/` proves each tool **answers** what its contract states. It drives
one tool at a time and never makes a choice, so it cannot answer the question a
user's agent actually faces: **with our tools and other servers' tools already
loaded, which door does it reach for?** This is that instrument.

The world it measures is the aggregate one on purpose. Our surface graded **alone**
overstates us: a user running three or four MCP servers is already at ~30–50 tools,
and adding ours takes them over the measured degradation onset (~40–50). So every
variant runs in two conditions — our surface alone, and our surface plus a **fixed**
set of 30 tools from unrelated servers — and the difference between them is the
tool-load tax, stated as a number rather than argued from thresholds.

## Running

```bash
python3 evals/mcp-selection/run.py                  # deterministic ranker, no model, no cost
python3 evals/mcp-selection/run.py --transport pi   # the graded run (real model)
python3 evals/mcp-selection/run.py --json > r.json
```

```bash
# the gate — runs in the `core` fast pool; this is the invocation that works on a cell:
uv run python tools/test_lane.py run -- tests/test_mcp_selection_eval.py -q
# (embedded carve-out, if you have no lane container: TORTOISE_TEST_CARVE_OUT=1 uv run pytest …)
```

It gates the table itself (labels name live tools, every item has ≥2 wordings, the
distractor set is fixed, and the scorer **can** report a miss), and it holds the one guard
an instrument must have: a transport that fails, misaligns its indices, or drifts its reply
schema exits non-zero, and its text mode prints **no scored table** — only the `⛔ INCOMPLETE`
line and its `answered`/`expected` counts, because a table of near-zeros is indistinguishable
from a surface that missed. ⛔ `--json` still emits the report (that dump is the debugging
artifact), so the file must say for itself that it is not a measurement: it carries
`"complete": false` and the per-condition `gaps`, and the exit is non-zero. No model call —
the `pi` transport is faked on `PATH` — so it is safe on every PR.

⛔ **The suppression applies to the TEXT table only, and only to a PARTIAL run.** `--json >
r.json` still carries the scored numbers for a partial / misaligned / drifted reply, so on that
path the `"complete": false` flag and its `"gaps"` are the guard: a consumer that reads
`conditions` without checking `complete` is quoting a non-measurement. A **hard transport
failure** is a different shape — it exits 1 with `⛔ TRANSPORT FAILED` on stderr and writes
**nothing** to stdout, so `r.json` is an EMPTY file there, not a `complete: false` report. The
gate asserts both shapes.

## The comparisons

1. **Distractor condition** — accuracy with and without the fixed 30-tool set. The
   gap is our tool-load tax.
2. **Confusable pairs, reported apart from easy** — the four clusters whose members
   compete for one wording (`create_entity`/`update_knowledge`/`write_question`/
   `record_decision`; `search_knowledge`/`list_knowledge`/`graph_overview`/
   `get_historical_knowledge`; `link_entities`/`check_connection`/
   `explore_connections`/`review_link_candidates`/`adjust_relationship`;
   `manage_sources`/`register_source`/`manage_source_trust`). A single accuracy
   number hides exactly the failure the evidence predicts, so the bands are never
   averaged: an easy miss means a door is invisible, a confusable miss means a
   cluster is undifferentiated, and the fixes differ. The table renders the confusable
   band **per cluster** for the same reason — one cluster collapsing is a 6-wording (`source`)
   to 12-wording (`write`) move at n=38, LARGER than the up-to-4-wording run-to-run spread,
   which is why the band alone could not attribute it to a cluster.
3. **Description variant** — the same wordings against the shipped description and
   against a projection that keeps only selection material. If accuracy holds, the
   tokens were free to go; if it drops, they were load-bearing.
4. **Transport** — `scripted` and `pi`, described below.
5. **Cluster projection** (`--variants clusters`) — the four confusable clusters merged into
   four doors, scored at three separate levels; its own section below.

## The merge experiment (#15521) — does collapsing four clusters into four doors buy accuracy?

`--variants clusters` adds a second PROJECTION: the 19 doors of the four confusable clusters
collapse to one door each — `tortoise_write` / `tortoise_find` / `tortoise_relate` /
`tortoise_source`, each taking an `op` discriminator — and the other 9 are untouched, so the
merged surface is **13 doors**. ⛔ Nothing here changes the product: like `shorten()`, it is a
projection this eval feeds the model, and `tool_registry.py` is untouched (#4282).

```bash
python3 evals/mcp-selection/run.py --variants clusters                 # scripted, free
python3 evals/mcp-selection/run.py --variants clusters --transport pi  # graded, 6 conditions
```

The same 64 wordings and the same fixed distractor set, against three surfaces:

| row | surface | description text |
|---|---|---|
| `shipped` | 28 doors as shipped | the shipped descriptions |
| `clusters` | 13 doors | what a MECHANICAL merge yields: a lead plus the op list |
| `clusters-authored` | 13 doors | the text a real merge would NEED: one line per op, naming its sibling |

### Three levels, never averaged

Merging changes what a correct answer IS, so scoring a merged surface with the shipped
expectation would be unfair by construction — every clustered item would be a miss for a door
that surface never offered. The catalogue AND the case expectations go through the same map,
and the result is reported at three separate levels:

- **cluster** — did the answer reach the right cluster (`tortoise_write` for any write intent)?
  On `shipped` the level credits any sibling member, so the arms are comparable rather than
  merely adjacent.
- **op** — within a right cluster, did it name the right `op`? Its denominator is the cluster
  hits, stated so the rate is not flattered by dropping the misses. **This is the cost of
  merging, made visible.**
- **exact** — the 9 unclustered doors, where the surface did not change at all. A merged
  surface that loses accuracy HERE has no cluster explanation.

A name the surface does not offer (`tortoise_create_entity` on the merged surface, or
`tortoise_write` on `shipped`) is counted **off-catalogue**: the call would be refused, so it is
neither a cluster hit nor an op hit. ⛔ Two different events land there and they are counted
SEPARATELY, because lumping them made `off-catalogue N` unreadable: **`foreign`** is a reach for
one of the 30 advertised distractors — the model was handed that name in the `+distractors` arm,
so it is the tax that arm exists to measure — while **`off-catalogue`** is a door in no catalogue
shown at all, i.e. an invented one. ⛔ The CONDITION decides which, never the name: the same
`github_list_issues` reply is `foreign` in the `+distractors` arm and `off-catalogue` in its
paired arm, where that name was never shown (keying the split on the distractor LIST booked a
hallucination as a reach and reported `off-catalogue 0` for a run that named doors it had not
seen). The cluster/op miss list carries the chosen NAME, not only `off-catalogue/None`, so the
two are distinguishable there as well. And because a merged door
carries `op` in its SCHEMA in
any real merge, the prompt says `op` exists AND where it goes (`args`) — this transport passes
prose with no parameter schemas, and without that the op level would measure a prompt omission,
or a placement convention, rather than the cost of merging.

### Measured — 3 complete graded runs (`deepseek-flash`, batch 24, 62 wordings)

One run is not a point estimate, so: **3 complete runs of all six conditions**, reported as
ranges. A run that came back `INCOMPLETE` was discarded rather than quoted — and the reason it
did is its own finding (below).

| condition | cluster (of 44) | op (of the cluster hits) | exact (of 18) | our tokens | our share | confusable (of 38) |
|---|---|---|---|---|---|---|
| `shipped` (28) | 41, 40, 41 | 40/41, 39/40, 41/41 | 18, 18, 18 | 4,486 | 100% | 34, 33, 35 |
| `shipped` + distractors | 42, 41, 38 | 38/42, 39/41, 36/38 | 18, 18, 18 | 4,486 | 92% | 32, 33, 30 |
| `clusters` (13, mechanical) | 37, 37, 34 | 34/37, 32/37, 30/34 | 18, 18, 18 | 1,800 | 100% | 29, 26, 25 |
| `clusters` + distractors | 36, 36, 36 | 32/36, 33/36, 30/36 | 18, 18, 18 | 1,800 | 82% | 27, 27, 24 |
| `clusters-authored` (13) | 40, 38, 40 | 40/40, 36/38, 39/40 | 18, 18, 18 | 2,329 | 100% | 34, 30, 33 |
| `clusters-authored` + distractors | 41, 39, 39 | 40/41, **22/39**, 38/39 | 18, 18, 18 | 2,329 | 86% | 34, **20**, 32 |

Every cell above is a complete run (`complete: true`, zero malformed replies), and the token
columns are the committed text's: `--check` prints `7202/17946 chars projected (40%)` and
`round(7202/4) = 1,800`, so the two figures are one measurement rather than a pasted pair. An
earlier sweep of these conditions was taken when `CLUSTER_DESC["projected"]` was 26 characters
longer; its scores are **not pooled here** and are quoted only where the two sweeps disagree,
because that disagreement is the result (below).

**The sentence these support:** merging the four clusters into four doors cuts our context by
half to three-fifths — 4,486 → 1,800 tokens mechanical, 2,329 with a written manual — and
**buys no demonstrable accuracy gain.** With the text a mechanical merge yields, the merged
arm reaches fewer clusters in **all six** paired runs (+4, +6 / +3, +5 / +7, +2 of 44 in the
shipped arm's favour), and its op rate is 83–92% against 90–100% shipped (95.9% pooled over
the six shipped cells). With the AUTHORED text it is behind in five of the six paired runs
(+1, +1 / +2, +2 / +1, −1) and ahead in one, so the `+distractors` pair — this README's
"aggregate condition" — is a wash at best: mean 39.7 cluster hits against 40.3, and 83.8% op
against 93.4% (that mean dragged by one run at 22/39). ⛔ Those four figures are the three
`+distractors` runs ONLY, averaged per run; over all SIX cells of each surface the same table
gives 39.5 vs 40.5 cluster and 90.7% vs the 95.9% pooled four lines above — so a reader
recomputing "the aggregate" across six cells will not get these and both are correct. The
`confusable (of 38)` column of the table is the STRICT band: on a merged row it needs the right
`op` too, which is why it can sit below the `cluster` cell (25 against 34).
**No gain is demonstrated and none is excluded**
at n=44 with one model; what the data does show is that the accuracy cost depends on the text
(real under a mechanical merge, not resolvable once the merged door has a manual), while the
nine doors the merge never touches stay perfect — 18/18 in all eighteen cells, with
**off-catalogue calls 0 in all eighteen**.

⛔ **The authored arm's sign moves between sweeps, and that is the honest reading.** The
earlier sweep (26 chars more projected text) had it ahead in two of six; this one has it behind
in five of six. The mechanical penalty reproduced in both (all six pairs each). A 44-wording
band with one model cannot separate a wash from a small loss, so the defensible claim is the
one above — no demonstrated gain — and not "merging costs accuracy when authored".

What that does and does not say:

- **It does not reproduce the premise that overlap is costing us here.** The four clusters were
  merged because four overlapping tools were measured elsewhere to cost up to 27 accuracy
  points while 22→110 *distinct* tools cost <1. On this case set, when the model reaches the
  right cluster on the SHIPPED surface it names the right member 90–100% of the time (95.9%
  pooled over its six cells), and the merged arms sit **below** the shipped one in 11 of the 12
  paired cells (the exception: authored + distractors, run 3). The overlap tax the
  research predicts is not visible at this n with this model — a statement about this
  instrument, not about the 27-point study.
- **It does not show the manual is worthless.** The authored text is the better merged arm on
  the cluster level (39.7 aggregate against 36.0 mechanical) — merging is only defensible with
  text written for the merged door, which gives back about a fifth of the token saving
  (1,800 → 2,329: 529 of the 2,686 tokens the mechanical merge saves). It does not, on this
  evidence, beat the shipped surface.
- **It does not measure argument correctness or calls-to-complete.** This is a single-choice
  eval: every item is one call by construction, and `--transport pi` passes prose with no
  parameter schemas (see the limits below). "Calls to complete" is a different instrument.

### The abstentions — a finding the instrument had to be fixed to see

The merged surface, with distractors, produced `{"tool": null}` twice: **both `manage_sources`
wordings** ("turn off the GitHub issues sync for this team" / "stop pulling in GitHub issues").
The model was shown `tortoise_source` with four ops and declined to choose one — which is the
cost of merging, in its purest form.

⛔ Before this was fixed the eval **could not report it**: an abstention was counted
`malformed`, so it left the denominator, and every merged run with distractors came back
`60/62 INCOMPLETE` — three attempts running, with the abstention invisible. `tool` present-and-null
is now an answer (a null door, scored a miss, counted in `abstained`); `tool` ABSENT is still
`malformed`, because that is schema drift. The two are different events and only the second is
a broken transport. A PRESENT-but-BLANK `tool` (`""`) is the third case: it named no door, so it
joins `abstained` and stays in the denominator rather than dropping the run to `INCOMPLETE` over
a garbled reply — the report labels both shapes, so a blank is never described as a deliberate
decline.

⛔ **But a run in which EVERY trial abstained is refused, and that arm is the other half of the
same rule.** Keeping the bucket in the denominator fixed the `60/62` trap; it also made a
transport that names nothing *look complete* — measured at #15631's review head, a reply of
`"   "` for every item produced `abstentions: {'long': 62, …}` and `exit 0`, i.e. an all-zero
table a reader could quote. Abstentions equal to `expected` now count as a gap: no scored table,
`complete: false` in the JSON, non-zero exit. A partial abstention is still an answer and still
scored a miss — the two halves are one predicate (`_all_abstained()`), shared by the renderer
and by `main()` so the printed refusal and the exit code cannot disagree.

## What each transport can and cannot conclude

**`--transport scripted`** is a BM25 ranker over the descriptions. It answers *"does
the description's own vocabulary reach its tool, more than a sibling's or a foreign
tool's"* — reproducibly, with no model and no cost. It is a **deterministic proxy that
under-reports in aggregate, not a selection accuracy**: it cannot follow a synonym
(`save that` is not `create`), so it under-reports a surface that a model navigates
easily. Measured on this table (scripted, the CURRENT corpus of 64 wordings) it is
**54–65% easy** (14–17 of 26) and **24–34% confusable** (9–13 of 38) across the four
conditions — a fact about the ranker, not about our tools. ⛔ Those are re-measured figures:
this line said "62.5% easy / 34% confusable" at the old 62-wording corpus, and neither number
reproduced once the corpus moved (the confusable 34% matched no row of its own corpus either
— see the note under `long` below). **Never quote it as our selection accuracy.**

⛔ It is **not a lower bound per case**, and the recorded runs falsify that reading: BM25
answers `tortoise_approve_merge` correctly on both wordings in all four conditions while a
graded run answered `tortoise_approve_merge_candidate`; it answers one `write_question`
wording correctly in all four while a graded run routed that wording to `tortoise_choices`.
Only **in aggregate** does it under-report, and only against the SAME condition: scripted
`long` is 26/64 (16 easy + 10 confusable) where graded `long` is 55–56/62 in the HISTORICAL
baseline runs below (pre-#15563 trim — the scripted figure here is measured on the current,
64-wording corpus, so read the gap as transport, not as corpus). ⛔ The scripted `long` figure
was "28/62 (15 easy + 13 confusable)": the 15-easy half was the old 24-wording easy band, and
the 13-confusable half matched no scripted row at all — it is `short`'s 13/38 — so the
sentence had been quoting a sum of two different conditions. Both halves are now measured on
ONE row. ⛔ Do not pair the scripted long row
with the best cell of another condition — that comparison is the one this paragraph forbids.
Every condition carries
`"graded": false` in the JSON and the header says so, so a cell cannot be quoted as a score.
⛔ `graded: false` alone does NOT cover the merged rows: the shipped scripted rows carry it too
and ARE ranker readings (54–65% / 24–34% above), while a merged row's bands are STRUCTURAL zeros —
the ranker emits no `op`, so every clustered trial misses. Those cells are therefore `null` in
the JSON, with `"bands_measured": false` and a `bands_why`, so the shape that was fixed in the
text table cannot come back through a consumer reading the JSON.
⛔ The `op` LEVEL is that same shape and carries its own flag, because it is unmeasurable for a
different reason on each surface: on a merged row it comes from `args`, which the ranker never
emits, so it is `{"hits": null, "n": <int>, "measured": false}`; on a SHIPPED row it comes
from the member NAME (`C.OPS[tool]`), so it IS a reading and stays an integer (`"measured"`
absent). The text table prints the number on shipped and `—` on merged, from the same rule —
the JSON miss lists for an unmeasured row are empty too, so a defect-list consumer cannot
reproduce the list the text deliberately drops.
It is here because it is the mode CI can run, and because it moves when a description moves —
which also means `evals/README.md`'s "the deterministic mode is the one that must not regress"
does **not** transfer to this eval: 38–47% (scripted, across conditions: 24–30 of 64) against
89–97% (graded, the same historical baseline) shows the deterministic number is not a proxy for
the graded one here.

**`--transport pi`** is the graded number: a real model, our **descriptions** pasted into
the prompt as `name :: description` lines, tool names out. ⛔ That is not quite the
condition an agent is in: the model receives **no parameter schemas**, and `-nt` loads no
tools at all, so this measures selection from prose rather than selection among
structured tool definitions — which is also why `args ok` is name recall from prose, not
argument correctness. Every call runs with no builtin tools, no `AGENTS.md`, no skills and
no extensions (`-nt -nc -ns -ne`) in a scratch cwd, so the model sees **only** that text.
Queries go in batches (`--batch`, default 24) so one long list cannot degrade the tail by
attention alone, and the two bands are interleaved before batching — the easy band is
26 wordings, so concatenating them would make batch 1 all-easy and every later
batch all-confusable, and any per-call effect would land 1:1 on the band comparison. ⛔ The
last batch is mostly confusable but NOT confusable-only (14 of 38 confusable, plus 2 of
the 26 easy): round-robin exhausts the easy band first and leaves those two in the last
call, so a call that fails there costs the confusable band AND two easy wordings. It is
also not cluster-even (`write
6 / find 4 / relate 4 / source 0` in that last call), so the same call is reported per
cluster beside the table rather than read as a per-cluster verdict on its own. That is reported as
`answered`/`expected` and never scored, and it does not touch the long↔short comparison,
whose two arms are batched identically.

## Measured — 3 graded runs, on the CLUSTER-ROUND-ROBINED plan

⛔ **Historical baseline.** These runs predate the #15563 description trim, so their token
columns are the OLD corpus (`long` 5,256 = 21,025 chars; the shipped surface is now 4,486 =
17,946 chars, the `shipped` row of the merge table above). Their selection numbers were also
measured on the pre-trim text. Kept because they are the record of the long↔short comparison;
do not pool them with the merge table's `shipped` row.

A single model run is **not** a point estimate: the same condition still moves by up to 4 of
38 wordings between runs. So: three full runs of every condition (12 calls each, ~3.5 min per
run), read as a range.

| condition | easy (of 24) | confusable (of 38) | args ok (of 62) | our tokens | share |
|---|---|---|---|---|---|
| long | 24, 24, 24 | 31, 31, 32 | 36, 40, 40 | 5,256 | 100% |
| long + distractors | 24, 24, 24 | 35, 35, 31 | 45, 43, 43 | 5,256 | 93% |
| short | 24, 24, 24 | 36, 34, 35 | 52, 47, 49 | 4,310 | 100% |
| short + distractors | 24, 23, 24 | 34, 35, 34 | 45, 42, 48 | 4,310 | 92% |

**What these support, as two separate readings, because they differ:**

- **Surface alone:** `short` is ahead of `long` on every paired run — 36/34/35 against
  31/31/32, ranges that do not overlap (+2 to +5 wordings). So the 946-token trim **did not
  cost selection accuracy in this condition**; the measured effect is slightly positive.
- **Aggregate (the world this eval exists to measure):** 33.7 (`long + distractors`) against
  34.3 (`short + distractors`), inside a 31–35 spread. **Not resolvable at this n.** The trim
  is neither licensed nor refused by the aggregate condition — the one it was built to test.

⛔ **Both readings are about SELECTION only.** `args ok` is 36–40 (`long`) against 47–52
(`short`), and that column is name recall from prose, not argument correctness (see the limits
below) — it is not a reason to delete argument documentation.

### Two earlier readings are FALSIFIED, and kept as the record

1. **"`short` and `long` score identically run for run (36, 38, 38)"** — a concatenated-batch
   artifact. The easy band is exactly `--batch` (24), so `easy + confusable` made batch 1
   all-easy and every later batch all-confusable. Interleaved, `long` scored 34, 33, 34. The
   batch order moved the number by 2–5 wordings (2, 5, 4; mean 3.7) — **as large as** the
   effect it was used to measure (mean 3.67, `+5, +3, +3`), and larger in two of the three
   runs (`5 > 3`, `4 > 3`), which is why the confound had to be removed rather than argued
   about.
2. **"the write cluster is where the misses are" was, until this cut, inseparable from a
   CALL-ORDER effect** — the confusable band concatenated its clusters too, putting the whole
   write cluster in call 1 and the whole source cluster in the last call. The plan now
   round-robins ACROSS clusters and `check()` refuses a plan in which any cluster sits wholly
   inside one call. ⛔ It is not an even deal, and the residual is measured rather than
   described as balanced: at the default batch the three calls are `write 3/find 3/relate
   3/source 3`, `3/3/3/3` and **`write 6/find 4/relate 4/source 0`** — the last call carries
   half of `write`'s confusable trials and none of `source`'s, so a single bad call lands on
   `write` at 6/12 weight and on `source` at 0/6. **The three runs above are the first
   measured under that plan, and the finding survives it**; the concentration means the
   call-order effect is spread across clusters, not eliminated.

What the table does **not** cover, stated because each is a limit of the reading:

- **The distractor tax did not reproduce**: 31.3 (`long`) against 33.7 (`long + distractors`)
  — and the 2.3 difference neither reproduces sign-consistently (`35, 35, 31` against
  `31, 31, 32` is `+4, +4, −1`) nor sits inside the 1–2 wording threshold this eval uses (it
  is inside the up-to-4-wording run-to-run movement), so no cost is claimed from it either
  way. Consistent with
  the mixed field evidence (22 → 110 *distinct* tools < 1 point; overlap is what hurts).
- **`args ok` does not separate the variants and is NOT argument correctness**: `--transport pi`
  pastes `name :: description` into the prompt and passes `-nt`, so the model gets **no
  parameter schemas** and this column is name recall from prose. Neither necessary nor safe is
  proven for the argument documentation.
- **The distractor set is a COUNT tax, not a MASS tax.** 58 tools offered, but only 390 tokens
  of foreign context; three real servers add ~14.5K, so the 93%/92% "our share" is an **upper
  bound** (nearer 27% in a real setup). This eval measures count because count is what we can
  change.
- **One failure is not a selection failure at all:** a run (in the earlier, pre-plan-change
  cut — it is NOT one of the three recorded above) answered `tortoise_approve_merge_candidate`,
  a name that is neither live nor retired — the model completed our verb-only name into a
  plausible noun. Kept as an observation, not counted as a cluster miss.
- **n=38, three runs, one model.** A 1–2 wording difference is noise; only a difference that
  holds across all three runs is read as one.

### The finding that survived every cut — one door, in one cluster

| condition | write (of 12) | find (of 10) | relate (of 10) | source (of 6) |
|---|---|---|---|---|
| long | 7, 7, 8 | 8, 8, 8 | 10, 10, 10 | 6, 6, 6 |
| long + distractors | 11, 11, 9 | 8, 8, 6 | 10, 10, 10 | 6, 6, 6 |
| short | 10, 10, 10 | 10, 8, 9 | 10, 10, 10 | 6, 6, 6 |
| short + distractors | 9, 11, 10 | 9, 8, 8 | 10, 10, 10 | 6, 6, 6 |

**`relate` is 120/120 and `source` is 72/72 across the twelve cells — 40/40 and 24/24 in
every run of every condition, so neither loses a wording anywhere.** `write` loses 1–5 of 12
every time; `find` loses 0–4 of 10. Within the write
cluster, **`tortoise_choices` takes 26 of the 31 misses** across the twelve cells —
`write_question` → `choices` 16 times, `create_entity` → `choices` 10 — and the remaining 5
are `write_question` → `graph_overview`.

So the defect is not "the surface" and not even "counting": it is **one door, in one cluster,
absorbing two neighbours.** `tortoise_choices` is the 28th tool (#15540). Read the cluster row,
not the deduped miss list — the list cannot attribute a miss to a run.

## The short variant is a projection, not the final wording

`run.py`'s `shorten()` keeps the **identity sentence** (what the tool is) plus any sentence
that carries a **dispatch value**, and drops the rest — including the `⛔` how-to block and the
declared response shape. ⛔ **A dispatch value is one of the three spellings the surface actually
uses**, all probed by `--check`: a `name=value` pair (`operation=a|b`), a `|` alternative list
(`section: taxonomy|structure|…`, `auto | agent_session | meeting | doc`), or a `name = what it
does` enumeration of two or more values (`hybrid (default) = meaning-ranked …; full_text = exact
…`). Recognising only the first spelling was a measured ruin (#15563 review, P2): it cut
`tortoise_search_knowledge` to its identity sentence and dropped the whole `mode` enumeration,
i.e. the one dispatch axis that decides whether to call that door at all. It is deliberately
blunt elsewhere: a door already reduced to one such sentence is unchanged. The self-check
measures non-vacuity on the doors the projection **treats**, not on the whole corpus (#15595): it
REFUSES to produce the table if the projection moves nothing, if a door still carrying a `⛔`
manual is left in place, or if the doors it moves barely shrink — the corpus share is reported,
never gated, because it falls as the surface gets leaner. **Lane E1 owns the authored short
descriptions** — `--short-file` takes its `{tool: description}` output and REPLACES the
projection **for the doors it names** (the rest keep the projection's cut, and `--check` prints
how many that is), refused with exit 2 if the file is unreadable or names a tool that is not live,
so this experiment re-runs unchanged when E1 lands.

⛔ The projection moved with the product (#15563). It used to be "keep the lead paragraph,
drop the `⛔` block", which worked only while the shipped surface **carried** manuals: after the
trim 26 of 28 doors have none, so that split removed 4.7% of the corpus and the self-check
stopped the table. The contrast is now everything after the identity sentence — the prose the
trimmed surface still spends — so a `long`↔`short` delta below answers the question the trim
actually left open. The numbers in this README were measured under the OLD projection; treat
them as the record of that run, not as a baseline for a re-run. ⛔ The OLD projection also
recognised only `name=value` as a dispatch value, so its `short` arm was missing the `mode`,
`kind` and `section` enumerations of the three doors they belong to — the recorded `short`
numbers are therefore a projection that cut selection material, which is a further reason not
to reuse them as a baseline.

⛔ This eval does **not** change the surface, add a tool, or add a resource. Its output is a
defect list for descriptions — the AX artifact `#9675` asks for.
