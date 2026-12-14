<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16172#issuecomment-7687570257 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Recognize imported GitHub issue history in issue lookup

### Scope + Plan — #16172

Path: decided-ruling (https://github.com/daniel-ospina/tortoise/issues/16172#issuecomment-7687382960)

**Confirmed problem.** With two older imported issues, lookup advised reconnecting. After a current copy closed one it returned one prior and zero open. The surviving second issue was never counted. Confidence is high in the reproducible reader defect. Evidence is synthetic. It cannot identify what a particular customer imported. Stop if the fixed fixture already gives two prior, one open and no setup advice on the intended base.

**Alternatives.** Reading current Objects alone drops earlier imports. Adding the two row counts double-counts edits and overlap. Keep one logical issue per graph, exact repository and issue number. A verified current Object supplies the existing lifecycle answer on overlap. The last unambiguous surviving older import supplies its own imported state for an old-only issue. Preserve the stored history.

**Complexity and domains.** A bounded change to the existing reader. Code, architecture medium, ontology medium, UX and accessibility low. No new tool, parameter, field, lifecycle policy, write, model or external request. The separate storage and lifecycle work in #13989 and #16169 stays with its owners.

### Integration Surface Map

| Surface | Flow and contract | Verification |
|---|---|---|
| Graph read in the selected SDK graph | Current GitHub issue Objects plus retained GitHub observation Points. Only externally confirmed issue identities in the requested repository participate. | Real disposable graph, historical writer shape, current mock GitHub import, two graphs and similarly named repositories. |
| Lookup result and callers | Preserve counts, open state, data points, ranking, limits, usage and error behavior. Distinguish zero, no graph knowledge, and failed or incomplete reads. | Public search mode and SDK insight integration, MCP error boundary, existing truncation suite. |
| Changes during imports | Count once regardless of insertion order across formats. Avoid a query per issue or unbounded cross-repository loading. | Mixed fixtures, conflicting revisions, timed repository read under a changing fixture, and a complete population above a normal display limit. |

### Research

[Reproduction and falsifier](https://github.com/daniel-ospina/tortoise/issues/16172#issuecomment-7687570257). The earlier importer shared the GitHub issues feed with pull requests. Require consistent evidence for an old row, including GitHub source, observation kind, repository and an issue URL for the same repository and number. Exclude pull requests and retired observations. Treat an unusable identity or irreconcilable state as uncertainty where it would change the answer. Import order is not a claim about live GitHub state.

### Wiring

| Existing component | Role in this change |
|---|---|
| `tortoise/github_map.py` and `tortoise/indexer/github_indexer.py` | Current producer and lifecycle definitions, read as the reference. Leave unchanged. |
| `graph-scripts/1714_dedup_observation.py` and `tortoise/live.py` | Historical identity, supersession and terminal semantics. Reuse the relevant predicates. No migration and no shared predicate edit. |
| `tortoise/sdk.py` → `_issue_insight_repo_issues` | Replace the current-only aggregate with a repository-scoped read that counts both formats once. Preserve current state logic, including position and legacy word handling. Keep compact projections and the read budget. Validate the result before returning a count. |
| `_issue_insight` → search mode, `tortoise/mcp_server.py`, `tortoise/hosted_api.py` | Existing callers retain the same success, zero and error paths. Only a complete read can authorize missing-repository advice. Preserve caller normalization, tenant boundary, blank repository behavior and limits. No endpoint changes. |
| `tests/test_16155_issue_insight_repo_objects.py`, `tests/test_issue_insight.py`, `tests/test_8447_issue_insight_truncation.py` | Extend the first suite at the observable boundary. Reuse existing behavior coverage in the others. |

### Implementation and verification

1. Add a disposable-graph integration journey. Store two distinct old open issues with the historical writer properties. Include an edit, a retired observation and a pull request. Verify two prior and two open before adding the current closed copy. Verify two prior and one open afterwards, then reopen and add a distinct current issue. Cross-check a different repository and graph using the same number. Run the focused case first and retain the failure against the base.
2. Implement the read in the existing private helper. Keep it read-only and constant in database round trips as the population grows. Group by stable issue identity before counting. Avoid a cross-product and a page-size cutoff. Resolve old-only edits by unambiguous import time when available. A tie with conflicting states, a malformed candidate that matters, an incomplete result or a store failure must use the existing unavailable path. Never guess zero or advise setup. A current record resolves old state ambiguity for its own identity only. Preserve exact current lifecycle semantics and avoid contacting GitHub.
3. Exercise malformed and faulted reads with actual caller behavior. Prove no false setup advice or fabricated zero, including a positively identified incomplete population. Do not invent a second storage router. If complete results require a new record-store reader, stop and coordinate with #13989. Re-run the complete targeted set. Compare elapsed time and round trips with the same data and limits on the unchanged base, including a many-row repository and concurrent current import. Report any regression and do not relax the timeout.
4. Use `uv run --frozen python tools/test_lane.py run -- tests/test_16155_issue_insight_repo_objects.py tests/test_issue_insight.py tests/test_8447_issue_insight_truncation.py -q`, then `uv run --frozen ruff check tortoise/sdk.py tests/test_16155_issue_insight_repo_objects.py`, `uv run --frozen mypy tortoise/sdk.py` and `git diff --check`. Report the exact output, distinguish baseline defects, and prove the refusal branches by removing them in a disposable copy. Run independent code and test review through the normal gates. One cloud implementation and one PR, with no merge or deployment instruction.

### Review Scope Contract
**Class:** code

**Risk surface**
- R1 Lost or duplicated old imports → real mixed-format journey, revision ordering, supersession and pull-request exclusion. Removing the old arm or summing rows fails the count.
- R2 Incorrect status or changed current behavior → close and reopen the same issue in the current importer, include conflicting older history and exercise the existing lifecycle suite.
- R3 Leakage, invented zero or spurious setup → second graph, prefix collision, blank and unknown repository, incomplete and faulted reads through the SDK and MCP. An empty successful aggregate and an unread result are distinct.
- R4 Slower reads, changed ranking or truncation → integration and truncation suites, many-row and concurrent measurement with the same budget, and a comparison of returned order, count, limits and usage.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** as implementation blockers unless the change causes or exposes the defect or defeats its own purpose. Historical migration, connector behavior, general storage routing, shared lifecycle repairs, unrelated cleanup and prompt changes.

**Acceptance:** every risk has evidence, no unresolved in-scope issue, no new public surface. A timeout is an availability failure.

**Rounds:** 1 (verifiers: 1, class: code)

Independent decision verification on 3d8fd31b48 returned NO ISSUES FOUND. The reviewer checked the ruling against the historical writer, edits, pull requests, distinct graph and repository identity, and the scope boundaries for related work. Implementation and code and test review remain separate.
