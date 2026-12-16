---
title: "Return an already selected decision during issue lookup (#16155)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-14
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, issue lookup, search
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7717370857 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Return the decision that issue lookup already selected

## Scope + Plan — #16155

### Confirmed problem

[Four controlled reads](https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7716696316) ranked a matching decision from the record and returned no result. Issue lookup checked two empty local counts after selecting the decision. It told the caller to run setup. The [repeat](https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7717356155) on main and the storage draft reproduced all four failures per revision with a repository specified or omitted and record text search enabled or disabled. Confidence is high about that response defect. Neither run estimates its frequency on the service.

**FALSIFIER:** Reject this correction if the existing filtered selection is out of scope, if reusing it changes order, count, repository evidence or delivery credit, if a hidden candidate escapes, or if a genuine empty complete lookup changes behavior.

### Alternatives considered

- Rebuild the graph or issue a second search. Both consume resources and the second result can disagree with the first. The first result already carries the selected rows for this Organization.
- Change the local count to include the returned matches or simply bypass the whole empty branch on a hit. A hit proves neither the number of local Points nor the absence of an imported repository. With a named repository the latter would newly set `repo_not_indexed` and recommend connecting all repositories on a cache miss.
- **Use the existing positive reply.** Keep the counts, repository query, failures, limits and ranking. Where the old empty reply would have fired despite a selected hit, pass that selection to the ordinary delivery and positive summary, leaving the repository status neutral. Do not infer a repository state from a claim.

### Complexity and domains

Standard. One private SDK response path plus behavior coverage. Architecture, ontology, UX, access control and operational impact are low. No new surface, copy, storage query, routing policy, dependency, settings, deadlines or deployment. This narrow correction precedes the [separate optimization](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7716452823).

### Integration Surface Map

| Surface | Failure to prevent | Test layer | Observable result |
| --- | --- | --- | --- |
| SDK and MCP issue mode | A ranked match disappears after the graph copy leaves memory | Disposable record with a real graph, plus a deterministic regression test | Same capped decision content and order in both states. No empty reply or setup instruction on the record-only hit. |
| Repository evidence | A general hit causes a false statement about import status | Existing imported, missing and fault controls plus named cold lookup | No invented totals, no new assertion of missing import, genuine local missing-repository behavior and errors preserved. |
| Visibility, limits, usage | A candidate, different tenant or additional hit gets served or credited | Two independent Organizations, visible and rejected candidates and read ledger | Only returned Points in order and under the caller. The completeness marker still describes the selection. |

### Research

[Research and contradiction test](https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7717370857). The [approved reader](https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7676397775) should avoid incorrect setup advice. The [ranking correction](https://github.com/daniel-ospina/tortoise/issues/3277) requires keeping an eligible decision within the shipped limit. [The bounded-read contract](https://github.com/daniel-ospina/tortoise/issues/8447) and [storage work](https://github.com/daniel-ospina/tortoise/issues/15546#issuecomment-7717366390) remain in force. Earlier work on #16172 and #16178 fixed issue identity. It did not change this positive result branch. The [unavailable read](https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7717356155) produces no selected result and needs a different test and remedy. Leave #16155 open.

### Wiring

Checked at `41c485d32c54`. The [research revision](https://github.com/daniel-ospina/tortoise/blob/9d29471f70a55158e773ba55b401d4dad0f2940e/tortoise/sdk.py#L51444-L51538) precedes #16286. Its cited SDK statements moved down one line with no behavior change to this method.

| Producer | Consumer and evidence |
| --- | --- |
| `tortoise/sdk.py:35139–35141`, `tortoise/mcp_server.py:9322–9329`, `tortoise/hosted_api.py:46661` | The search mode, live `tortoise_search_knowledge` MCP call and REST issue read share the private SDK method. Keep their forwarding, timing and error contracts. |
| `tortoise/sdk.py:51448–51463` | Relevance, rank, limit and truncation supply the final selection. Require actual selected rows. No decisions based on raw candidates. |
| `tortoise/sdk.py:51474–51503` | Resolve the repository and Object count under the existing conditions. Neither zero count may erase a selected row. Keep faults observable. |
| `tortoise/sdk.py:51507–51539` and `51585–51607` | Use the ordinary ledger and data construction once. For only the newly rescued case carry forward the old `repo_not_indexed=false` and `repo_stats=None` and use the existing positive hit summary. Avoid the independent unindexed-repository branch in this case. Do not change it for any other input. |

### Implementation steps

1. Start from current main in one checked cloud worktree. Before editing compare the [case](https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7716696316) and consumers again. Check for overlapping edits and stop on any ownership conflict. Use a fresh disposable home with no real configuration and isolated test data.
2. Demonstrate the caller-visible failure on the parent. Prefer one broad regression using the existing reader suite. Keep tests about the reply and the ledger. A deterministic source at the candidate boundary may model a record-only hit for ordinary CI if the end-to-end check below also passes. Avoid test counts, source checks, call-count assertions or new fixtures duplicating the ranking code.
3. Change only the response decision in `_issue_insight`. Preserve all established branches outside this case. Do not manufacture a second payload, count, usage event or new sentence. Test the parent and deliberately broken alternatives from disposable copies.
4. Run the repository test lane on `tests/test_16155_issue_insight_repo_objects.py`, `tests/test_issue_insight.py`, `tests/test_8447_issue_insight_truncation.py` and the existing usage controls. Verify the real record case at the proposed head with an isolated PostgreSQL 16 and pgvector test service, the normal application role, tenant scope and a deterministic encoder. The controller can independently repeat this in its disposable setup. No customer or hosted access. Record the exact head and output, including skips.
5. Fresh code and test review, then a normal reviewed PR referencing #16155. Leave unresolved verification and negative-read work visible. No manual merge or rollout.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. A valid result disappears or loses its ranking, limit or truncation. Verify a selected decision with and without a repository before and after removing only the graph copy. Check two relevant rows over a limit of one, a rejected candidate and an incomplete positive. Require the same selected rows and truncation as in the equivalent visible case. The parent must drop the cold hit. Bypassing filtering, emitting an extra row or clearing the marker must fail.
- R2. A positive result triggers a false setup instruction or incorrect import count. Include named cold hits with no local Objects and with the graph copies of imported Objects absent. Neither grants proof of a missing or present repository. Preserve neutral fields and emit the positive advice. Verify existing indexed current and retained imports, a populated local graph with an unindexed repository, genuinely empty complete reads and a failed repository read. A fix that only bypasses the first branch must fail the cold named check. In the same cold named lookup with no local Points, add one unrelated local Object. Preserve both the hit and the existing `repo_not_indexed=true` reply. Separately fail the Object count after selection. The fault must propagate with no delivery credit. A fix skipping the count whenever a hit exists must fail. Keep the existing repository prefix read fault control.
- R3. A stale, hidden or unrelated candidate leaks to another Organization or receives credit. Check the ledger recorded only the returned Point IDs under the correct scope, without candidate or duplicate credit. Under explicit `scope="current"` put a matching retracted Point alongside the visible record-only Point in the same Organization. Require its absence from the payload, preview and delivery credit even though it would meet the relevance test. Check the same query against another isolated Organization and a complete no-match control. Exercise the SDK and a real public `tortoise_search_knowledge` call in `issue_insight` mode with explicit current scope. Returning an unfiltered candidate or losing the ledger update must fail.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless introduced by this change, newly reachable or defeating its objective.

- Negative retrieval when no result has been selected, upstream visibility of record failures, reconstructing cold repository history, extracting claims from imports, queue scheduling, cost, releases, new copy and unrelated tests.

**Acceptance:** Each risk has falsifiable evidence at the reviewed head and both independent code and test reviews are clean. Repeat the caller-level record-only and isolation cases after merge. Do not claim the separate negative path or hosted outcome is resolved.

## Independent plan review

**Rounds:** 2 (verifiers: 1 per round, class: code)

- Round 1 identified two missing distinctions. Added a failed Object count and an unrelated local Object to R2. Added same-Organization retraction under explicit current scope and the live MCP call to R3. The independent review confirmed the evidence on main and the storage draft.
- Round 2 checked all three risks and the citations against `41c485d32c54`. NO ISSUES FOUND.

The earlier [approved reader scope](https://github.com/daniel-ospina/tortoise/issues/16155#issuecomment-7676397775) covers avoiding incorrect setup advice in this reply. Keeping a decision that passed selection follows [#3277](https://github.com/daniel-ospina/tortoise/issues/3277). This plan implements those decisions at the existing response boundary. It grants no new authority over storage or unavailable reads.
