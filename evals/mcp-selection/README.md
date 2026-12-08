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
scorer **can** report a miss) — no model call, so it is safe on every PR.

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
   cluster is undifferentiated, and the fixes differ.
3. **Description variant** — the same wordings against the shipped description and
   against a projection that keeps only selection material. If accuracy holds, the
   tokens were free to go; if it drops, they were load-bearing.
4. **Transport** — `scripted` and `pi`, described below.

## What each transport can and cannot conclude

**`--transport scripted`** is a BM25 ranker over the descriptions. It answers *"does
the description's own vocabulary reach its tool, more than a sibling's or a foreign
tool's"* — reproducibly, with no model and no cost. It is a **lower bound and not a
selection accuracy**: it cannot follow a synonym (`save that` is not `create`), so it
under-reports a surface that a model navigates easily. Measured on this table it is
54% easy / 34% confusable, which is a fact about the ranker, not about our tools.
**Never quote it as our selection accuracy.** It is here because it is the mode CI
can run, and because it moves when a description moves.

**`--transport pi`** is the graded number: a real model, tool definitions in, tool
names out. Every call runs with no builtin tools, no `AGENTS.md`, no skills and no
extensions (`-nt -nc -ns -ne`) in a scratch cwd, so the model sees **only** the
catalogue — the same condition an agent is in when the tool list is loaded and
nothing else. Queries go in batches (`--batch`, default 24) so one long list cannot
degrade the tail by attention alone.

## Measured (2026-12-08, `deepseek-flash`, 62 wordings, 4 conditions, 12 calls, 3m14s)

| condition | easy | confusable | args ok | our tokens | our share |
|---|---|---|---|---|---|
| long | 24/24 | 36/38 | 44/62 | 5,256 | 100% |
| long + distractors | 24/24 | 37/38 | 47/62 | 5,256 | 93% |
| short | 24/24 | 36/38 | 42/62 | 4,310 | 100% |
| short + distractors | 24/24 | 36/38 | 44/62 | 4,310 | 92% |

**The one sentence the numbers support:** trimming the how-to text costs nothing on
tool choice — 36/38 both ways for 945 fewer tokens (5,256 → 4,310, −18%) — and the
only tool-choice failures on the whole surface are one pair, `write_question` losing
to `tortoise_choices`, the 28th tool that landed the day before this ran.

Three things worth stating plainly, because each one is a limit of the reading:

- **The distractor tax did not reproduce.** 37/38 with the 30 foreign tools against
  36/38 without is **one wording** at n=38 — noise. This is an honest counter-result,
  and it is consistent with the mixed evidence in the field (22 → 110 *distinct*
  tools < 1 point). What the evidence says hurts is **overlap**, and the measured
  failures are exactly that.
- **The distractor set is a COUNT tax, not a MASS tax.** 58 tools offered, but only
  390 tokens of foreign context; three real servers would add ~14.5K. So the 93%/92%
  "our share" here is an **upper bound** on our share in a real setup, where it would
  be nearer 27%. The accuracy gap measures count, which is the axis the code changes.
- **`args ok` moves 44 → 42 under the short variant** — two wordings. The argument
  documentation *may* still be earning its place, and this n cannot say. Do not read
  the short variant as licensed to delete it.

## The short variant is a projection, not the final wording

`run.py`'s `shorten()` keeps the lead paragraph (what the tool is, its dispatch
values, its sibling pointer) and drops the `⛔` how-to block and the declared response
shape. It is deliberately blunt so that doors carrying no manual are unchanged; the
whole 945-token saving comes from a handful of doors, 832 of it from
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
