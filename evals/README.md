# `evals/` — the evaluation repository

Every mechanism this repo decides with has an eval, and the eval lives here, is
labelled by hand, and states where each label comes from. The rule is simple:

> **A mechanism without an eval is a guess with a docstring.**

## Why this directory exists (and why the labels are the artifact)

The unit of record is **the labelled case**, not the script that scores it. A
mechanism will be replaced — that is the point of measuring it — and when it is,
the labels are what survive. So each LABELLED eval file is self-describing and
carries, at the top level:

⛔ `mcp-surface/` is the exception, and it is stated here rather than left to its
own README: it is a PASS/FAIL CONTRACT TABLE (one line per live tool, asserting the
answer the tool's contract states), not a labelled judgement set, so it carries
`CASES` and none of the keys below. It has no bands, no `arguable` cases and no
failure-type split, because nothing in it is a judgement a careful reader could
defend two ways — it either matches the tool's shipped answer or it does not.

| key | what it must say |
|---|---|
| `eval` | the machine name, matching the directory |
| `title` | one line, human, what this measures |
| `description` | what the cases are and what world they come from |
| `question` | the single question a mechanism answers here |
| `failure_means` | what going wrong costs — because two failure types usually cost different things and must never be averaged |
| `label_schema` | every label the cases may use, with its meaning |
| `source_of_truth` | **where each label comes from**: a recorded decision, a documented contract, or a stated reading. "I thought so" is not a source |
| `bands` | the difficulty classes, when the suite separates them |
| `items` | the cases, each with a one-sentence `why` |

Two conventions are not optional:

- **`arguable: true`** on any case where a careful reader could defend two answers,
  with both stated. An arguable case is excluded from the failure counts rather
  than silently resolved in the eval author's favour.
- **The two failure types are counted apart.** A *false assertion* (deciding
  something where the safe answer is to abstain) and a *false abstention* (staying
  silent where the answer is clear) cost different things — the first moves belief
  on something nobody contested, the second makes the system useless. A single
  accuracy number hides which one a mechanism is buying.

## What is here

| eval | items | question |
|---|---|---|
| [`business-mapping/`](business-mapping/README.md) | 98 | turning statements about a business into entities, declared relations, and incompatible statements under a declared rule |
| [`claim-relations/`](claim-relations/README.md) | 83 | given two statements, is it a conflict, a replacement, or nothing? |
| [`mcp-surface/`](mcp-surface/README.md) | 29 | does every tool on the MCP surface answer what its contract states? (a contract table, not a labelled judgement set — no bands) |
| [`mcp-selection/`](mcp-selection/README.md) | 32 items × ≥2 wordings | given a real query and ~30 foreign tools loaded, does an agent pick the right door — and does trimming the description cost accuracy? |
| [`injection-ax/`](injection-ax/README.md) | 7 E0 + 11 L2 + 60 L3 + 9 E1 items | does automatic memory injection surface epistemic signal cleanly on clean & CURATION-11469 noisy graphs, beat Arm 1 on coding/planning/coordination, and route accurately? |
| [`operating-model/`](operating-model/README.md) | 1 positive + 1 negative-control corpus (19 bridge edges) | does an agent build a connected, ontology-typed operating model of a business, keep Daily Ops chatter out of the Business Spine, and abstain on pure engineering chatter? |

`business-mapping/` is the wider instrument (entities, declared relations with
direction and cardinality, business-logic constraints, and argument weakening).
`claim-relations/` is the narrow one: given two statements, is it a conflict, a replacement, or nothing?
`operating-model/` is the behavioural graph-level eval: it grades a populated
Tortoise graph plus the shipped `sense_making.py` read projections and MCP
`workspace_url` enrichment, with deterministic Tier 0 (0 LLM calls) and live
Tier 2 (`run-with-eval-keys.sh`) modes. `claim-relations/` is no longer the only
one whose runner exercises the **shipped** legs rather than a prototype —
`mcp-surface/`'s runner drives the real `TOOL_REGISTRY` through the authenticated
tenant transport, over the same seed the capstone suite uses, and
`mcp-selection/` reads the same `TOOL_REGISTRY` descriptions but asks a different
question: not "does each door answer" but "does an agent CHOOSE it" — with ~30
foreign tools loaded, since that is the condition a real user's agent is in.
`business-mapping/` now exercises the shipped document extractor alongside its standalone
prototype runners (`evals/business-mapping/run_extractor.py` runs
`extract_session_v2(..., extract_mode="document")` against the 98-item suite;
`run_entities.py`, `run_relations.py`, `run_constraints.py`, and `run_weaken.py` remain
standalone prototype legs).

## Running

```bash
python3 evals/claim-relations/run.py                 # --mechanism none: no model, no credentials
python3 evals/claim-relations/run.py --mechanism jev # Jev as the closed-choice rung
python3 evals/claim-relations/run.py --mechanism llm # the chat model, decider slot (3 rounds)
python3 evals/claim-relations/run.py --mechanism llm-escalate  # …escalate slot (1 call)
python3 evals/claim-relations/run.py --all           # the five-mechanism table (#15629)
python3 evals/business-mapping/run_constraints.py    # needs ~/.pi/agent/jev-config.json
PYTHONPATH=. python3 evals/business-mapping/run_extractor.py --out <dir>  # shipped document extractor
python3 evals/mcp-selection/run.py                   # deterministic ranker, no model, no cost
python3 evals/mcp-selection/run.py --transport pi     # the graded selection number
python3 evals/injection-ax/l2_routing.py --check --transport scripted  # deterministic L2 routing proxy, no cost
python3 evals/injection-ax/l2_routing.py --transport pi --json         # graded L2 live routing
uv run python evals/operating-model/run_eval.py --tier 0 --json        # deterministic operating-model Tier 0 (no LLM)
tools/run-with-eval-keys.sh uv run python evals/operating-model/run_eval.py --tier 2 --mode extractor --k 3 --json  # live Tier 2
```

`claim-relations` runs the PRODUCTION decision path (`triage_pairs`) with the mechanism
as a parameter (#15629) — the no-model run is the one CI can execute: no network, no
key, and it is the mode that must not regress.

## Adding an eval

1. Make a directory named for the question, not the mechanism.
2. Write the file with every key in the table above. If you cannot state
   `source_of_truth` in one line, the labels are not ready.
3. Write each case in **at least two wordings**. One wording measures string
   matching; several measure the mechanism.
4. Add the failure-count split to the runner, not just accuracy.
5. Register it in the table above.

⛔ Steps 2–4 are the LABELLED-eval rules and do not apply to `mcp-surface/`
(see the exception above): a contract table has one wording per tool, no failure
types to split, and no `source_of_truth` beyond the shipped answer it asserts.
Steps 1 and 5 do apply to it.
