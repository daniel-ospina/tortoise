# `operating-model/` — does an agent build a connected map of a business?

**Question:** given the Tortoise tools and a realistic company narrative, does the
agent leave behind a *connected, ontology-typed* operating model — and abstain
when the input is only engineering chatter?

This is the behavioural eval for `#15521` (extending the patterns of
`evals/business-mapping/run_extractor.py` and `tools/ax_write_eval.py`). It grades
**the graph the agent left behind**, not the agent's own summary:

1. **Business Spine largest-connected-component coverage** — do the goals,
   customer segments, pains/JTBDs, product/features, journeys, marketing, and
   architecture/work entities end up in one connected map?
2. **Altitude / noise purity** — does Daily Ops chatter stay out of the Business
   Spine (no promoted `core:goal`/`dev:epic`/`product-strategy:*` nodes)?
3. **Declared pack-relation compliance across the 6 bridges** — Goals, Product,
   Marketing, Architecture, Work nesting, Governance & Strategy: every required
   edge must be a predicate declared in `packs/*/manifest.yaml`, with the
   declared endpoint kinds and edge orientation, not a prose sentence in a
   field.
4. **Query walkability** — can the graph answer *"Which goals and customer pain
   points does Epic X serve?"* by walking `epic -> goal` and
   `epic -> issue -> feature -> customerProblem`?
5. **Valid `workspace_url` deep-links** — the real MCP enrichment path
   (`tortoise_get_entity`) must emit well-formed `#/map/<route>/<id>` links.
6. **Negative-control abstention** — a pure standup/PR/CI narrative must produce
   **0** Business Spine entities.

It also checks layer/kind conformance (post-`#15643`: `component` /
`interface`, not `architecture`) and the shipped `tortoise/sense_making.py` read
projections: `goal_cascade_projection`, `list_sense_making_decisions`, and
`business_model_blueprint` (the shipped business-model read; there is no
separate `business_model_projection` symbol in the product).

## Fixtures (`fixtures/`)

| file | role |
|---|---|
| `positive_narrative.txt` | multi-session company narrative covering all six bridges plus mixed Daily Ops chatter |
| `negative_control.txt` | pure engineering standup / PR / CI chatter — must yield 0 Business Spine entities |
| `expected.json` | ground truth: 28 expected entities (27 spine + 1 decision), 27 required bridge edges, query, projections, MCP calls |
| `scripted_positive.json` | deterministic Tier-0 write script: 32 nodes (27 Business Spine + 1 decision + 4 noise) and 32 edges (31 business/context + 1 noise `fixes`) through the real SDK |
| `scripted_negative.json` | deterministic negative-control script: ops noise only, zero Business Spine nodes |

## Running

```bash
# Tier 0 — deterministic, 0 LLM calls, PR-CI safe (run via test_lane.py):
uv run python tools/test_lane.py run -- tests/test_15521_operating_model_eval.py
uv run python evals/operating-model/run_eval.py --tier 0 --json

# Tier 2 — LIVE (NEVER auto-run in PR CI); key source declared by the wrapper:
tools/run-with-eval-keys.sh uv run python evals/operating-model/run_eval.py \
    --tier 2 --mode extractor --k 3 --json
tools/run-with-eval-keys.sh uv run python evals/operating-model/run_eval.py \
    --tier 2 --mode mcp-agent --k 3 --json
```

Tier 2 requires a provider key in the environment; without one it refuses before
making any model call. It reports per-run scores plus `mean`, `variance`,
`stdev`, `pass_rate` and `pass@k` over `--k` repeats. Tier-0 baseline (recorded
on `#15521`): positive `overall=1.0` (all seven components `1.0`), negative
`abstention=1.0`; a disconnected/noisy/wrong-kind graph scores `<0.50` and fails.
