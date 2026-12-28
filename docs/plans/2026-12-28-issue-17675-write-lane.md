<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17675#issuecomment-8165385863 -->

# Report write outcomes at the interactive MCP deadline

<!-- issue-scoping: merged scope+plan -->
### Scope + Plan — #17675

1. **Confirmed problem** — At 47da8b70a3d5, both timeout handlers in `tortoise/mcp_server.py:16942-16999` return a bare tool error. All five writes reported in #17675 were found on read-back. Their exact commit times are unknown. Confidence is high. If a refused submission could run, a safe resend would be wrong. The delivery check in `tortoise/monitoring.py:6334-6347` rules that out.
2. **Alternatives considered** — Share the write outcome calculation and keep each envelope. Returning the entire transport result would change the tool error identity. Copying its rules risks drift.
3. **Complexity + domains** — Standard, MCP dispatch and monitoring. Keep existing messages, deadlines and schemas. A key for create_entity requires separate approval under #13173.
4. **Integration Surface Map** — Exercise registered tools with controlled worker futures. Check serialized results and per-tool counters. Run transport, idempotency and outcome regression tests.
5. **Research** — [Evidence, prior art and decisions](https://github.com/daniel-ospina/tortoise/issues/17675#issuecomment-8165385863).

### Wiring

| Caller at 47da8b70a3d5 | Consumer | Behavior |
| --- | --- | --- |
| MCP transport at 2092, 2291 and 4091 | `_wait_bound_refusal_result` | Keep the code, message, stages and retry delay. Share the write fields at 1897–1926. |
| Write lane at 16949 and 16980 | `_salvage_or_track_write_timeout` | Return completed work. Attach one callback to an abandoned future even if it completes during breach accounting (16839–16866). |
| Write lane at 16959 and 16990 | Shared lane error builder | Keep graph_unavailable and retryable. Add write fields and the advertised delay for write-set tools. Use refused for delivery and bound_expired for counting. |

### Implementation steps

1. Reproduce both errors and the callback race before editing the server.
2. Share the existing preview, no-dispatch and per-call retry rules. Cover both timeout exits.
3. Remove the second completion check and verify counters through the registered tool.

### Review Scope Contract

**Class:** code

- R1 — Wrong retry advice or changed error identity. Check unkeyed creation, keyed and unkeyed links, preview and refusal against the transport contract and run the verdict tests.
- R2 — Missing or duplicate late outcomes. Complete futures after timeout and during breach accounting. Check landed and failed deltas, plus zero breaches on backlog refusal and one on queued cancellation. Both refusals must report none/safe. A non-refused timeout without a future stays unknown.
- R3 — Cold setup loses the outcome. Force a second timeout on the same future and check its response and completion.

**Out of scope** — REST #10862, #17677 kind validation, new public parameters, and latency tuning.

**Acceptance** — Each risk has passing evidence with no unresolved finding on this change.

**Rounds:** 2 (verifiers: 1 per round, class: code). Round 1 added queued cancellation and the missing-future case. Round 2 returned NO ISSUES FOUND.
