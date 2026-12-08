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

⛔ **The suppression applies to the TEXT table only.** `--json > r.json` still carries the
scored numbers, so on that path the `"complete": false` flag and its `"gaps"` are the guard:
a consumer that reads `conditions` without checking `complete` is quoting a non-measurement.
The gate asserts the flag on the misaligned transport.

## The four comparisons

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
   band **per cluster** for the same reason — one cluster collapsing is a −5 move at
   n=38, inside the run-to-run spread, and was invisible until that row existed.
3. **Description variant** — the same wordings against the shipped description and
   against a projection that keeps only selection material. If accuracy holds, the
   tokens were free to go; if it drops, they were load-bearing.
4. **Transport** — `scripted` and `pi`, described below.

## What each transport can and cannot conclude

**`--transport scripted`** is a BM25 ranker over the descriptions. It answers *"does
the description's own vocabulary reach its tool, more than a sibling's or a foreign
tool's"* — reproducibly, with no model and no cost. It is a **deterministic proxy that
under-reports in aggregate, not a selection accuracy**: it cannot follow a synonym
(`save that` is not `create`), so it under-reports a surface that a model navigates
easily. Measured on this table it is 54% easy / 34% confusable, which is a fact about
the ranker, not about our tools. **Never quote it as our selection accuracy.**

⛔ It is **not a lower bound per case**, and the recorded runs falsify that reading: BM25
answers `tortoise_approve_merge` correctly on both wordings in all four conditions while a
graded run answered `tortoise_approve_merge_candidate`; it answers one `write_question`
wording correctly in all four while a graded run routed that wording to `tortoise_choices`.
Only **in aggregate** does it under-report, and only against the SAME condition: scripted
`long` is 26/62 (13 easy + 13 confusable) where graded `long` is 57–58/62 across the three
runs below. ⛔ Do not pair the scripted long row with the best cell of another condition —
that comparison is the one this paragraph forbids. Every condition carries
`"graded": false` in the JSON and the header says so, so a cell cannot be quoted as a score.
It is here because it is the mode CI can run, and because it moves when a description moves —
which also means `evals/README.md`'s "the deterministic mode is the one that must not regress"
does **not** transfer to this eval: 34% against 92–98% shows the deterministic number is not a
proxy for the graded one here.

**`--transport pi`** is the graded number: a real model, our **descriptions** pasted into
the prompt as `name :: description` lines, tool names out. ⛔ That is not quite the
condition an agent is in: the model receives **no parameter schemas**, and `-nt` loads no
tools at all, so this measures selection from prose rather than selection among
structured tool definitions — which is also why `args ok` is name recall from prose, not
argument correctness. Every call runs with no builtin tools, no `AGENTS.md`, no skills and
no extensions (`-nt -nc -ns -ne`) in a scratch cwd, so the model sees **only** that text.
Queries go in batches (`--batch`, default 24) so one long list cannot degrade the tail by
attention alone, and the two bands are interleaved before batching — the easy band is
exactly 24 wordings, so concatenating them would make batch 1 all-easy and every later
batch all-confusable, and any per-call effect would land 1:1 on the band comparison. ⛔ The
last batch is still confusable-only (14 of 38): round-robin exhausts the 24 easy wordings
first, so a call that fails there costs that band alone. That is reported as
`answered`/`expected` and never scored, and it does not touch the long↔short comparison,
whose two arms are batched identically.

## Measured — 3 graded runs, re-measured on the interleaved batching

A single model run is **not** a point estimate: the same condition moved by up to 3 of 38
wordings across the three runs in this table (4 across the four runs recorded here). So:
three full runs of every condition (12 calls each, ~3.5 min per run), read as a range.

| condition | easy (of 24) | confusable (of 38) | args ok (of 62) | our tokens | share |
|---|---|---|---|---|---|
| long | 24, 24, 23 | 34, 33, 34 | 43, 45, 45 | 5,256 | 100% |
| long + distractors | 24, 24, 24 | 34, 33, 36 | 42, 47, 48 | 5,256 | 93% |
| short | 24, 24, 24 | 35, 37, 34 | 41, 43, 46 | 4,310 | 100% |
| short + distractors | 24, 24, 24 | 37, 34, 35 | 50, 44, 46 | 4,310 | 92% |

**The sentence these numbers support is a NEGATIVE result, and it is the useful one:** at
n=38 with a 33–37 run-to-run spread, this eval **cannot resolve the description variant**.
The confusable means are 33.7 (`long`) against 35.3 (`short`); both sit inside the spread of
their own cells, and `long` is not ahead in the aggregate condition either. So neither "the
tokens were free to go" nor "the tokens were load-bearing" is supported here — the honest
reading is **not measurable at this n**, and the **946-token** trim (5,256 → 4,310) is a
decision to make on grounds this eval does not test.

⛔ **A stronger claim was recorded here first and is now FALSIFIED — kept as the record.**
An earlier cut ran this table with the two bands CONCATENATED before batching. Because the
easy band is exactly `--batch` (24) wordings, batch 1 was all-easy and every later batch
all-confusable, and it scored `long` and `short` identically run for run (36, 38, 38 both).
That reading did not survive interleaving: the same `long` condition now scores 34, 33, 34.
**The batch order moved the number by ~3 wordings, which is larger than the effect it was
being used to measure** — the bands are interleaved now (bar the confusable-only tail batch,
whose residual the batching section above states and which is identical for both variants),
and nothing in this table may be quoted from the concatenated cut.

What the table does **not** cover, stated because each is a limit of the reading:

- **The distractor tax did not reproduce**: 33.7 (`long`) against 34.3 (`long+distractors`)
  is well inside the spread. Consistent with the mixed field evidence (22 → 110 *distinct*
  tools < 1 point; overlap is what hurts).
- **`args ok` does not separate the variants** (41–50 across all sixteen cells) and it is
  **not argument correctness**: `--transport pi` pastes `name :: description` into the
  prompt and passes `-nt`, so the model gets **no parameter schemas** and this column is
  name recall from prose. Neither necessary nor safe is proven for the argument
  documentation.
- **The distractor set is a COUNT tax, not a MASS tax.** 58 tools offered, but only 390
  tokens of foreign context; three real servers add ~14.5K, so the 93%/92% "our share" is
  an **upper bound** (nearer 27% in a real setup). This eval measures count because count
  is what we can change.
- **One failure is not a selection failure at all:** a run answered
  `tortoise_approve_merge_candidate`, a name that is neither live nor retired — the model
  completed our verb-only name into a plausible noun. Recorded, not counted as a cluster miss.

### The one finding that survived every cut — and the per-cluster row sharpens it

*A fourth graded run at the head these numbers ship from: easy 24/24 in all four
conditions, confusable 35 / 36 / 33 / 36 (long, long+dist, short, short+dist). The
aggregate reading is unchanged — not resolvable.*

The **per-cluster** row is where the signal is, and it is not an aggregate effect:

| condition | write | find | relate | source |
|---|---|---|---|---|
| long | 9/12 | 10/10 | 10/10 | 6/6 |
| long + distractors | 11/12 | 9/10 | 10/10 | 6/6 |
| short | 8/12 | 9/10 | 10/10 | 6/6 |
| short + distractors | 11/12 | 9/10 | 10/10 | 6/6 |

**Six of the seven distinct misses are in the WRITE cluster, and `relate` and `source`
never lose a wording.** `relate` is 10/10 and `source` is 6/6 in every condition; `find`
drops the same single wording in three of four conditions (`what sources are in the graph`
→ `graph_overview` — the three-doors-for-one-question case this table predicts); `write`
loses 1–4 of 12 every time. Within `write`, **`tortoise_choices` takes 5 of the 7 distinct
misses** — `write_question` on three wordings and `create_entity` on two — and the sixth is
`write_question` → `graph_overview`. So the defect this eval found is not "the surface"
and not even "counting": it is **one door, in one cluster, absorbing two neighbours.**

`tortoise_choices` is the 28th tool (#15540). Read the cluster row, not the deduped miss
list — the list cannot attribute a miss to a run.
