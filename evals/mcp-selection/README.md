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

`uv run pytest tests/test_mcp_selection_eval.py -q` gates the table itself (labels
name live tools, every item has ≥2 wordings, the distractor set is fixed, and the
scorer **can** report a miss), and it holds the one guard an instrument must have: a
transport that fails or misaligns its indices exits non-zero instead of printing a
table of zeros. No model call, so it is safe on every PR.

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
Only **in aggregate** does it under-report (26/62 against ~61/62). Every condition carries
`"graded": false` in the JSON and the header says so, so a cell cannot be quoted as a score.
It is here because it is the mode CI can run, and because it moves when a description moves —
which also means `evals/README.md`'s "the deterministic mode is the one that must not regress"
does **not** transfer to this eval: 34% against ~98% shows the deterministic number is not a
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

## Measured — 3 graded runs (2026-12-08, `deepseek-flash`, 62 wordings, 4 conditions)

A single model run is **not** a point estimate: two runs of the SAME condition differed
by up to 3 of 38 wordings. So the table below is three full runs of every condition
(12 calls each, ~3.5 min per run), and it is read as a range, not a score.

| condition | easy (of 24) | confusable (of 38) | args ok (of 62) | our tokens | share |
|---|---|---|---|---|---|
| long | 24, 24, 24 | 36, 38, 38 | 47, 47, 47 | 5,256 | 100% |
| long + distractors | 24, 22, 24 | 37, 38, 35 | 45, 45, 44 | 5,256 | 93% |
| short | 24, 24, 24 | 36, 38, 38 | 49, 44, 44 | 4,310 | 100% |
| short + distractors | 24, 24, 24 | 36, 34, 36 | 44, 47, 44 | 4,310 | 92% |

**The one sentence the numbers support:** the how-to text is free to remove for tool
CHOICE **in the surface-alone condition** — there `short` and `long` produce the *same*
confusable scores run for run (36, 38, 38 in both) for 946 fewer tokens (5,256 → 4,310,
−18%). It is **not** free in the aggregate condition, which is the one this eval exists to
measure: with the 30 foreign tools loaded, `long` beats `short` in 2 of 3 runs (37/38/35
against 36/34/36 — higher by 4 on one run), so a reader must not carry the equality across
to a real user's tool load. The surface's one reproducible selection defect is
`tortoise_choices` absorbing intents that belong to `write_question`.

What that sentence does **not** cover, stated because each is a limit of the reading:

- **Run-to-run variance is the size of most effects here.** The same condition moved
  36 → 38 with nothing changed, so a "gain" of 1–2 wordings is not a finding. Only a
  difference that holds across all three runs is read as one, and the only such
  difference is `write_question` → `tortoise_choices`. ⛔ The printed table dedupes
  misses across the four conditions, so it cannot attribute a miss to a particular run
  or cell; read `--json` for the per-condition misses instead of inferring one. ⛔ `create_entity` appears in
  the miss lists of some runs but does not hold across all three, so it is **not**
  called a defect — naming it in a headline would apply a weaker rule than this one.
- **The distractor tax is small and near the floor.** 36.7 with the 30 foreign tools
  against 37.3 without is one wording at n=38, and the no-distractor cell is itself
  unstable (36–38). Honest reading: no tax reproduced at this n — consistent with the
  mixed field evidence (22 → 110 *distinct* tools < 1 point; **overlap** is what hurts).
- **The distractor set is a COUNT tax, not a MASS tax.** 58 tools offered, but only
  390 tokens of foreign context; three real servers would add ~14.5K. So the 93%/92%
  "our share" is an **upper bound** on our share in a real setup, where it is nearer
  27%. This eval measures count because count is what we can change.
- **`args ok` is noisy and does not separate the variants** (long 47/47/47 vs short
  49/44/44). It is a key-presence proxy, not argument correctness. Do not read the
  short variant as licensed to delete the argument documentation, and do not read it
  as proven safe either.
- **One failure is not a selection failure at all:** a run answered
  `tortoise_approve_merge_candidate`, a name that is neither live nor retired — the
  model completed our verb-only name into a plausible noun. Recorded, not counted as
  a cluster miss.

## The short variant is a projection, not the final wording

`run.py`'s `shorten()` keeps the lead paragraph (what the tool is, its dispatch
values, its sibling pointer) and drops the `⛔` how-to block and the declared response
shape. It is deliberately blunt so that doors carrying no manual are unchanged; the
whole 946-token saving comes from a handful of doors, 832 of it from
`tortoise_search_knowledge` alone. **Lane E1 owns the authored short descriptions** —
`--short-file` takes its output as `{tool: description}` and replaces the projection,
so this experiment re-runs unchanged when E1 lands.

## Adding a case

Add an item to `EASY` or `CONFUSABLE` with **at least two wordings** — the first in
plain terms, the second in the user's vocabulary rather than the tool's. One wording
measures string matching. Where two answers are defensible, set `arguable: true` and
state both: an arguable item is excluded from the counts rather than resolved in the
eval author's favour. Every `why` names the sibling the item is designed to confuse
with, so a mislabel is visible instead of authoritative.

⛔ This eval does **not** change the surface, add a tool, or add a resource. Its
output is a defect list for descriptions — which is the AX artifact `#9675` asks for.
