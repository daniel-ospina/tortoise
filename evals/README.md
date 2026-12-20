# `evals/` — public evaluation contracts

Tortoise evaluates every mechanism it decides with. The durable artifact is the
**labelled case**, not the script that scores it: a mechanism will be replaced,
and when it is, the labels and the contract are what survive.

## What lives here

This public repository keeps only the contract-level evaluation surface:

| eval | items | question |
|---|---|---|
| [`mcp-surface/`](mcp-surface/README.md) | one line per live tool | does every tool on the MCP surface answer what its contract states? (a pass/fail contract table, not a labelled judgement set — no bands) |

`mcp-surface/` is a PASS/FAIL CONTRACT TABLE: every line asserts the answer the
shipped tool contract states, so it carries `CASES` and none of the labelled-eval
metadata keys (`bands`, `arguable`, `failure_status` split). A live tool with no
line fails the contract test.

## Where proprietary suites live

The proprietary labelled suites, the reasoning battery, and customer/session
corpora have moved to the private repository `daniel-ospina/premise-labs`, under
`evals/` (consolidation: private PR `#656`):

- `evals/business-mapping/` — entities, declared relations, constraints, weakening
- `evals/claim-relations/` — conflict vs replacement vs nothing
- `evals/mcp-selection/` — tool-selection accuracy with foreign tools loaded
- `evals/injection-ax/` — automatic memory injection AX ladder
- `evals/operating-model/` — graph-level operating-model grading
- `eval/` — write-pipeline and confidence-comparison studies
- the reasoning battery that drove those suites

Those suites keep the full labelled-eval convention: every suite declares its
`source_of_truth` (a recorded decision, documented contract, or stated reading),
carries at least two wordings per case, splits false assertions from false
abstentions, and marks genuinely arguable cases `arguable: true` so they are
excluded from failure counts instead of being silently resolved.

## Running the public contract table

```bash
uv run python tools/test_lane.py run -- tests/test_mcp_surface_eval.py -q
```

## Adding an eval

1. Make a directory named for the question, not the mechanism.
2. For a labelled suite, state `source_of_truth` in one line, use at least two
   wordings per case, and split the failure types.
3. For a contract table, add one line per live tool and register it below.
4. Register the suite in the table above.
