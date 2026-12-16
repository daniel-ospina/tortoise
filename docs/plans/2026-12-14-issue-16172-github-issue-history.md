<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16172#issuecomment-7687570257 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Recognize imported GitHub issue history in issue lookup

## Scope + Plan — #16172

Path: decided-ruling (<https://github.com/daniel-ospina/tortoise/issues/16172#issuecomment-7687382960>)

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

### Current GitHub identity amendment · Refs #16178

[Daniel's import-ID ruling](https://github.com/daniel-ospina/tortoise/issues/16178#issuecomment-7700882078) revises the name-based check. [One extra code and test round](https://github.com/daniel-ospina/tortoise/issues/16172#issuecomment-7701007625) is authorized after the corrections below. Keep the original review history. The draft remains #16206.

**Falsifier.** In [the reproduction](https://github.com/daniel-ospina/tortoise/issues/16178#issuecomment-7691846938) a manual Object named like issue 7 changed a real imported count or overrode older evidence. If the exact head already excludes these manual rows in both paths, stop to reconcile. Changing the name pattern still accepts the exact copy. Modifying stored objects or the writer would change a separate contract. [GitHub](https://docs.github.com/en/rest/issues/issues#get-an-issue) identifies an issue within a repository by its number.

**Wiring at `50b3daea2b3d`.** In `tortoise/github_map.py:259-275`, `issue_to_object` sets `"id": f"github-issue-{repo}-{n['number']}"`. The connector at `tortoise/connectors/github.py:241` and the indexer at `tortoise/indexer/github_indexer.py:1277` use this producer. The query in `tortoise/sdk.py:51789-51899` currently uses `o.name STARTS WITH $prefix` in the shared reader and returns names for the mixed case. Leave the two producers untouched. In this reader require the issue Object kind and the entire import ID for the selected graph and exact caller-normalized repository. Use the canonical positive ASCII decimal issue number, no padding, signs or trailing text. Bind the repository as data. Never infer from a display name, substring or the last dash alone. Do not treat a prefixed sibling repository as an issue. Avoid a conversion that can throw or alias on malformed or overflowing suffixes. Preserve the public error on incomplete reads, the one current snapshot for prior and open, a compact aggregate without retained history, the existing lifecycle logic and the constant number of round trips. Do not read an unbounded list of current rows into Python for the current-only path.

**Proof.** Exercise the real importer and manually created issue lookalikes on the draft and amended reader, using `tests/test_16155_issue_insight_repo_objects.py` and the existing SDK and MCP routes. Verify a manual-only repository supplies no imported count. With a genuine closed current or older issue 7, adding a manual twin or invalid suffix changes neither count nor status. With both imports present the actual current record wins once. Check the reverse insertion order against the actual persisted status, including when that status was lost by the writer. Preserve the manual item, valid reopen and close, scope across similarly named repositories ending in numbers and dashes, and independent graphs. Compare readback after record restore in the disposable controller harness. Leave wrong lifecycle assignment or conflicting genuine imports with different casing on [#16238](https://github.com/daniel-ospina/tortoise/issues/16238). Never infer a missing state from a name. Verify a deliberate return to name recognition fails and run the full entity identity suite without allowlisting.

**CI corrections.** On the same draft supply `createdAt` and the non-GitHub source when creating the two test observations (original follow-up writes at lines 679 and 1099). Verify the supplied data survived, retaining conflicting same-instant and malformed clock evidence, different-source exclusion and failure controls. No new low-level writes, guards or exemptions. Apply the reviewed Markdown formatting and type-check command correction. Preserve all seven changes from the [previous test review](https://github.com/daniel-ospina/tortoise/pull/16206#issuecomment-7699400896) and verify them in the single additional fresh round with this amendment. Stop on any unresolved finding. Keep the draft open and do not merge.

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
4. Use `uv run --frozen python tools/test_lane.py run -- tests/test_16155_issue_insight_repo_objects.py tests/test_issue_insight.py tests/test_8447_issue_insight_truncation.py -q`, then `uv run --frozen ruff check tortoise/sdk.py tests/test_16155_issue_insight_repo_objects.py`, `uv run --frozen --with mypy==2.4.1 mypy tortoise/sdk.py` and `git diff --check`. Report the exact output, distinguish baseline defects, and prove the refusal branches by removing them in a disposable copy. Run independent code and test review through the normal gates. One cloud implementation and one PR, with no merge or deployment instruction.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1 Lost or duplicated old imports → real mixed-format journey, revision ordering, supersession and pull-request exclusion. Removing the old arm or summing rows fails the count.
- R2 Incorrect status or changed current behavior → close and reopen the same issue in the current importer, include conflicting older history and exercise the existing lifecycle suite.
- R3 Leakage, invented zero or spurious setup → second graph, prefix collision, blank and unknown repository, incomplete and faulted reads through the SDK and MCP. An empty successful aggregate and an unread result are distinct.
- R4 Slower reads, changed ranking or truncation → integration and truncation suites, many-row and concurrent measurement with the same budget, and a comparison of returned order, count, limits and usage.
- R5 False import authority from manual records → the amendment's positive and negative cases must pass on both reader paths, with manual records preserved. Restoring name authority must fail.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** as implementation blockers unless the change causes or exposes the defect or defeats its own purpose. Historical migration, connector behavior, general storage routing, shared lifecycle repairs, unrelated cleanup and prompt changes.

**Acceptance:** every risk has evidence, no unresolved in-scope issue, no new public surface. A timeout is an availability failure.

**Rounds:** 2 (verifiers: 1, class: code)

Independent decision verification on 3d8fd31b48 returned NO ISSUES FOUND. The reviewer checked the ruling against the historical writer, edits, pull requests, distinct graph and repository identity, and the scope boundaries for related work. Implementation and code and test review remain separate.

The independent amendment review at `50b3daea2b3d` checked both producers, both read branches, manual and older imports and the test controls. NO ISSUES FOUND. Exercise invalid ID suffixes directly as well as manual display names. Compare against each snapshot's stored status separately.
