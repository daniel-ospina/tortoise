<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17544#issuecomment-8199973068 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->

# Refresh confidence after writes and commit a decision graph in one call

## Scope + Plan — #17544

1. **Confirmed problem** — Callers can see stale confidence after writes. In-memory queues lose notifications on restart, and filing a decision across separate calls leaves callers responsible for wiring and retries. Confidence is high. Reject the approach if a dirty root is lost on restart, a read-only scenario writes, or a keyed replay duplicates an occurrence.
2. **Alternatives considered** — Synchronous propagation adds latency to each hosted write. A second queue and a separate batch writer would duplicate tenant coordination and validation. Reuse persisted dirty flags, the graph queue and the existing batch writer.
3. **Complexity and domains** — Standard. Scheduling and tenant routing carry high risk, batch validation and read contracts carry medium risk.
4. **Integration surface** — Exercise SDK graph persistence, the hosted worker, read-only HTTP MCP requests, tool discovery, and decision rendering in a disposable dashboard.
5. **Research** — [Queue recovery, retries and live evidence](https://github.com/daniel-ospina/tortoise/issues/17544#issuecomment-8199973068) support the refresh and batch decisions in #17544. The approved deferred author operation supersedes the former SDK-only restriction.

### Wiring

| Caller | Consumer | Behavior and check |
| --- | --- | --- |
| REST and HTTP MCP writes | SDK dirty marking and hosted dream queue | Persist epistemic roots and enqueue on the owning loop. Exercise a burst and custom graphs. |
| Local stdio | SDK refresh callback | Bound the local pass and prevent recursive refresh. |
| Hosted lifespan | Recovery sweep and graph lock | Hydrate dirty roots after restart and run stale-first. Check disappearance of persisted flags. |
| Get and search | Scenario and confidence fields | Distinguish pending confidence from measured results. Count graph mutations with a read-only key. |
| Deferred author tool | Quota gate and SDK batch writer | Validate limits and the complete bundle. Return references and counts. Check denied writes and retries. |
| Batch writer | Choice, derivation, provenance and modifier writers | Preserve membership grammar, edge direction, source version and ratings. Exercise each writer on a graph. |
| Ranking and dashboard | Committed decision and live operators | Rank immediately and inspect the evidence and modifier with explicit auto promotion. |

### Implementation steps

1. Coalesce persisted dirty roots per tenant graph and exercise restart recovery in `tests/test_17544_refresh.py`.
2. Extend validation and canonical batch identity. Check malformed bundles and replay in `tests/test_17544_batch.py`.
3. Expose the deferred call and read-only scenario. Verify permissions, quota, ranking and freshness through `tests/test_17544_mcp.py` and the existing agent permissions suite.
4. Check the surface manifest, documentation links and decision dashboard. Preserve the gated draft default.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1 — Delayed, duplicate or misrouted propagation. Check burst coalescing, overflow and tenant selection. Hold a recovery pass inside the shared graph lock and require a concurrent sweep to skip it. Observe a recovery tick during hosted startup and cancellation on shutdown. Trigger a nested refresh during a local pass and require one pass total.
- R2 — Unintended writes during a read or an inaccurate freshness claim. Check the HTTP query spy and pending search result.
- R3 — Partial writes on invalid input, duplicated graph elements or corrupt evidence. Check validation, keyed retries, choice membership and direction in the batch suite.
- R4 — Permission or discovery drift. Check the quota refusal, agent permissions, deferred catalog and surface manifest.

**Threat classes** — (not adversarial)

**Out of scope** — A new transaction manager, a manual hosted dream tool, UI redesign and unrelated existing defects.

**Acceptance** — Require evidence for R1 through R4 and no unresolved findings on this surface.
