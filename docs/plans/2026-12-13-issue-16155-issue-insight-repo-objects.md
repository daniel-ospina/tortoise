# #16155 — `issue_insight` reads the issue Objects the indexer writes

**Issue:** [#16155](https://github.com/daniel-ospina/tortoise/issues/16155) · `complexity:standard` · `bug` · `team:epistemic-team`
**Branch:** `feat/16155-issue-insight` · **Plan date:** 2026-12-13 · **Base:** `91de642984e2b7b0b79a81f7f64b3f95f00aac05`

<!-- research-path: the `<!-- research: v1 -->` comment on issue #16155 (posted 2026-12-13) -->
<!-- plan-review: cycles=3, status=capped, version=2.3.0 -->

## 1. Confirmed problem

`tortoise_issue_insight` — the one door the MCP description advertises as *"call BEFORE filing"* —
answers its repo stage from a population that **no producer writes**:

- `tortoise/sdk.py:50774-50777` — `self._query(kind="observation", source="github", github_repo=repo)`
- `_query` always `MATCH (n:Point)` (`tortoise/sdk.py:33627`), and `observation` is a **removed**
  kind — `docs/ONTOLOGY.md:550`: *"`observation` is removed"*.
- since #1844 the indexer writes **no Point at all** — `tortoise/indexer/github_indexer.py:1383-1390`
  (*"#1844 OBJECT-ONLY: NO statement write"*), and `tortoise/github_map.py:29-30` — *"issues become
  Object + lifecycle Events + Source only"*.

So the stage has never matched a real indexer write: an ingested repo reads
`repo_not_indexed: true` (populated graph) or `no_prior_knowledge: true` (zero Points), and the
reply tells the agent to re-run whole-source setup for a repository that is already indexed. Both
are **positive absence claims derived from a dead read** — the #8447 / #11469 class.

**Falsification check:** this is refuted if any producer in `tortoise/` writes a Point with
`pointKind='observation'` **and** `source='github'` **and** `github_repo`. Measured: the only writer
of `github_repo` is the dormant `github_map.issue_to_statements`, and it wrote
`pointKind='statement'` + `source='github:<repo>'` — never `observation`, and never exact-match
`source='github'`. The only **test fixtures** that create that shape are
`tests/test_issue_insight.py:55` `_seed_graph`, `tests/test_hosted_api.py:6113`
(`test_cross_team_isolation`), and the dedup-script fixtures at
`tests/test_github_index_lifecycle.py:1666-1672`, `:1684-1690`, `:1706-1712`. **Confidence: high** (also measured end-to-end in
`/home/cmux/diagnostics/1843-20261213/report.md`).

## 2. Alternatives considered

| # | Alternative | Verdict |
|---|---|---|
| A | **Repo stage reads the `pm:issue` Objects the indexer writes, keyed by the Object `name` prefix `{repo}#`, counting `open` off the position axis** (chosen) | The exact population the field report counted ("126 Objects"). Needs no new property, no new index, no write-side change: `github_map.issue_to_object` already stamps `objectKind='pm:issue'` and `name='{repo}#{n}'` (`tortoise/github_map.py:270-285`), and the graph stores both (`tortoise/projection/entities.py:5839`). |
| B | Read the `:Event` layer (`source='github:{repo}'`) and dedupe per issue | Rejected: an issue has 1..n events (created/closed/reopened, `-2` suffixes), so it answers "events", not "issues" — `repo_stats.prior_issues` would inflate on every reopen. The Object is the unit the operator counts. |
| C | Keep the Point arm and add an Object arm | Rejected: the Point arm matches nothing any producer wrote (measured above), so it is dead code that re-introduces the exact read the fix exists to remove. A legacy arm would also double-count a re-indexed graph (pre-#1844 statement rows are never deleted). |
| D | Change the default search population to Objects (so `tortoise_search` finds imported issues) | **Out of scope and forbidden by the issue** — *"No … index rebuild or changes to the default search type"*. It is also the wrong boundary: this is one read's repo stage, not the search contract. |

## 3. Complexity + domains

`complexity:standard` (as labelled). Domains: `code` (Python SDK read — the class this contract
declares, per `review-discipline`'s path table: runtime code, not `AGENTS.md`/`skills/**`),
`test-design` (an E2E import leg through the real indexer). The response contract of an existing MCP
tool is the risk surface, and no surface grows.

## 4. Integration Surface Map

| Surface | Layer | Test |
|---|---|---|
| `TortoiseSDK._issue_insight` repo stage (contract: `has_prior`, `no_prior_knowledge`, `repo_not_indexed`, `repo_stats`, `data_points`, `insight`, `more_in_graph` — the keys `mcp_server.py:6980` promises — plus the #8447 `truncated` marker) | unit + E2E | `tests/test_16155_issue_insight_repo_objects.py` (real indexer import → inquiry) |
| `tortoise_issue_insight` MCP handler (`tortoise/mcp_server.py:6973`) | wiring only — `_safe(sdk._issue_insight)`; unchanged | existing `tests/test_issue_insight.py` E2E drives this handler |
| `GET /v1/issue-insight` (`tortoise/hosted_api.py:45272`) | relay only — returns the SDK dict verbatim; unchanged | existing `tests/test_hosted_api.py::TestIssueInsightAPI`, whose `_seed_graph` shape must move to the producer's |
| `tortoise_search_knowledge(mode="issue_insight")` router (`tortoise/sdk.py:34626`) | wiring only; unchanged | existing router tests |
| Truncation contract (#8447) | unchanged — every return keeps `_with_truncation` | `tests/test_8447_issue_insight_truncation.py` |
| Tenant isolation | namespace/graph boundary, unchanged: the new read is a plain `MATCH` in the same `proj` | `tests/test_hosted_api.py::TestIssueInsightAPI::test_cross_team_isolation` (seed updated to Objects) |

## 5. Research

See the `<!-- research: v1 -->` comment on #16155. Decisions this supports:

- **#1844** (owner, 2026-08-28) — object-only issue ingest. Not reversed: this change writes nothing
  and mints no claims; it *reads* the Objects #1844 chose.
- **#8447** — a bounded operation must mark incompleteness, never satisfy absence from a partial
  read. Preserved: the repo stage is a `count()` (complete by construction) and a graph fault still
  propagates to `_safe`, so an unread store is never reported as "no issues".
- **#12378** and the curation doc it governs, `docs/architecture/CURATION-11469.md:197` — *"a
  ZERO-ROW read with no reported count (an empty layer and an unread one are the same bytes)"*: the
  empty-graph claim (`no_prior_knowledge`) must be proven against **both** populated layers, not just
  Points — the same rule the curation census refuses on.
- **#13034** (`live._terminal_excluded`) — the ONE spelling of the ended-on-either-axis predicate;
  the `open` count uses it rather than re-spelling `isClosed`/`pipelineSlot`.

## 6. Wiring

| Call site / consumer | What it does with this change |
|---|---|
| `tortoise/sdk.py::_issue_insight` | the changed body — repo stage + branch order |
| `tortoise/mcp_server.py::tortoise_issue_insight` | `_safe(_get_org_sdk()._issue_insight, …)` — no change; handler docstring's "zero indexed points" becomes "zero indexed issues" (docstring only; the MCP **description** in `tortoise/tool_registry.py:1079` is untouched — it already says "prior indexed issues for the repo") |
| `tortoise/hosted_api.py:45272` GET `/v1/issue-insight` | relays the dict verbatim — no change |
| `tortoise/sdk.py::search_knowledge(mode="issue_insight")` | routes to `_issue_insight` — no change |
| `tortoise/session_link.py:185` | **precedent, not a consumer**: the same `o.objectKind='pm:issue'` + `o.name` predicate, proving the read shape works on this engine |
| `tortoise/live.py::_terminal_excluded`, `tortoise/commit_ops.py:88 OBJECT_TERMINAL_STATUSES` | imported by the new repo-stage helper — the shared ended-axis predicate and the Object status vocabulary |
| `tortoise/github_map.py::issue_to_object` | the producer of the population read; unchanged |
| `tests/test_issue_insight.py::_seed_graph`, `tests/test_hosted_api.py::test_cross_team_isolation` | fixtures re-pointed at the producer's shape (`issue_to_object` applied through the projection, and a real `GitHubIndexer` run for the E2E leg) — the issue names the legacy fixture explicitly |

## 7. Implementation steps

1. **Red first** — `tests/test_16155_issue_insight_repo_objects.py`: one E2E test that imports two
   repos through the **real `GitHubIndexer`** (mock REST transport, `tests/_github_mock.py`), one
   issue open and one closed, then asserts, on the zero-Points graph state and after adding
   unrelated Points: the imported repo is recognized (`repo_stats.prior_issues`/`open` with
   `open == 1`, `has_prior: True`, `no_prior_knowledge: False`, no `repo_not_indexed`, no "enable"
   advice, the repo row present in `data_points`, `len(data_points) <= limit` **on a `repo=` read
   whose semantic hits are fewer than `limit`** — the only case where the repo row is appended at
   all — plus an exact top-level key-set assertion for the body), a different repo never bleeds, an
   unindexed repo still fails closed, a seeded **position-less `status='completed'` `pm:issue`
   Object** is not counted open (the legacy arm), and a graph-fault in the repo-stage read surfaces
   an error rather than an absence claim.
   The two imported repos are deliberately `acme/widget` and `acme/widgets`, so dropping the prefix
   terminator (`f"{repo}#"` → `f"{repo}"`) reddens the cross-repo assertion. Red against `HEAD`.
2. **Green** — add `_issue_insight_repo_issues(proj, repo)` (count of `pm:issue` Objects by name
   prefix + live-count via `_terminal_excluded`), replace the dead `_query` arm, and re-order the
   branches: an empty-graph claim requires **both** Point and Object populations empty; the
   `repo_not_indexed` arm only fires when the count proves it; the no-semantic-match arm keeps the
   repo row, sets `has_prior: True` and names the repo's counts instead of claiming absence; the
   `open` count reads the position axis **and** the indexer's own legacy lifecycle-word arm
   (`_STATUS_TO_STATE`, `tortoise/indexer/github_indexer.py:294`) so a pre-S0 position-less
   `status='completed'` row is not counted open. ⛔ That import must be **function-local** — inside
   `_issue_insight_repo_issues`, never in `sdk.py`'s import block: `github_indexer.py:155`
   (`from tortoise.sdk import (  # #5475: a refused kind fails the RUN`) imports `sdk.py`'s
   module-level names (`_is_lifecycle_word` at `sdk.py:7240`), so a top-level import in `sdk.py`
   raises `ImportError` on every `import tortoise.sdk`.
3. **Fixture move** — re-point `tests/test_issue_insight.py::_seed_graph` and
   `tests/test_hosted_api.py::test_cross_team_isolation` at the producer's real shape: apply
   `github_map.issue_to_object(...)` **and** `github_map.issue_to_event(...)` through `proj.apply`, so
   the projection folds the state exactly as a real poll does (`tortoise/projection/entities.py:7210`
   `SET o += $props`, fed from `tortoise/pipeline.py:430-431` `"pipelineSlot": target.slot,
   "isClosed": target.is_terminal`). An Object-only seed cannot produce a closed row —
   `issue_to_object` carries no state at all (`github_map.py:270-285`) — so the fixture asserts the
   closed row landed `pipelineSlot='terminal'`/`isClosed=true` before it is trusted, else
   `test_issue_insight.py:154`'s `open: 1` would silently become `open: 2`.
   ⛔ **Keep the existing `kind="observation"` Points beside the new Objects** — the SEMANTIC stage
   legitimately reads Points, and those two Points are load-bearing there: one is the source of the
   fixture's `IMPL` edge (`test_issue_insight.py:100-103`, `MATCH (a:Point), (b:Point) …` — an
   Object has no `:Point` label, so MATCHing it would silently skip the edge and the posterior SET)
   and both are among the 3 gate-passing candidates the `limit=5`/`limit=2` assertions depend on.
   The fixture asserts the decision's incoming `IMPL` edge exists (the source of
   `ep.evidence.total > 0`) before it is trusted.
4. **Prove** — run the new E2E + the touched suites through `tools/test_lane.py` on this lane's
   private FalkorDB; mutation-prove the fail-closed arms: delete the object-count gate → the
   "wrong repo" test reddens; delete the empty-graph object count → the zero-Points E2E reddens;
   delete the `_STATUS_TO_STATE` arm → the position-less legacy-row assertion reddens.
5. **The one pre-existing test this change legitimately reddens — DELETED, not re-pinned.**
   `tests/test_read_ledger.py::test_the_internal_readers_pass_record_reads_false` was a SOURCE
   CENSUS: `len([ln for ln in sdk.py if ln.strip().startswith("_record_reads=False")]) >= 10`.
   Removing the dead `_query(kind="observation", …)` repo stage removes one of those argument
   lines, so the floor reddens — and its only repair would be re-pinning `9`, which is the
   re-pin treadmill AGENTS.md's test rule names (the count constrains HOW the readers are built,
   never what they do; a legitimate re-arrangement reddens it while a lost property stays green).
   **Classification:** `design-pin / census` (not behaviour, not a contract surface) → delete.
   **Timing (measured before deleting, per "Measure before deleting"):** the deleted body is one
   `Path.read_text()` of `sdk.py` + a line scan = **0.026 s** average over 20 runs; the whole
   `tests/test_read_ledger.py` file runs **5.90 s** of test time (11 s wall incl. lane start), so
   the deletion buys no meaningful CI time — it is a correctness-of-the-test decision, not a speed
   one. Its genuine claim is re-measured BEHAVIOURALLY in
   `tests/test_16155_issue_insight_repo_objects.py::TestTheLedgerSeesOnlyRealReads`: with the read
   ledger armed, an `_issue_insight` call whose internal stages RAN (repo aggregate = 2 imported
   issues, candidate pool) records **no** `read` event, while the same graph's SERVED hit is
   recorded exactly once. A second, separate `main`-red test in that file
   (`test_key_fields_match_the_record_identity_contract`: `Concept: id` missing from
   `read_ledger.KEY_FIELDS`) is pre-existing, untouched by this change, and filed as **#16160**.

## 8. Rounds

**Rounds:** 3 (verifiers: 1, class: code)

Plan gate closed at its `proportional-gates` §Review Cycles cap (standard → Low-Medium → 3) with
**every finding resolved in this document**, disclosed as a bounded exit — not a clean one:

- **Round 1** (initial): 7 findings — R2 not falsifiable (no `#`-terminator fixture); R4 cited a
  non-existent path and bundled risks its checks cannot see; `open` semantics undeclared; two Q2
  locator/citation errors (`sdk.py:33648`→`33627`, "the only code" when a second fixture exists);
  one external over-read (FalkorDB index claim). All fixed.
- **Round 2** (re-check): 3 findings — R4's fix never landed (P1); step 3's `issue_to_object`-only
  seed cannot produce a CLOSED row; `has_prior` unspecified on the no-semantic-match arm. All fixed.
- **Round 3** (re-check): 4 findings — R4b's justification was false (`:183` **is** a `repo=` read
  whose semantic hits already fill `limit`, so the append arm never runs there); R7's legacy-row
  case was named in the contract but produced by no step; step 3 as written would have silently
  deleted the two `kind="observation"` Points the SEMANTIC stage depends on (the `IMPL` edge source
  and two of the three gate-passing candidates), making the #3277 rank tests green over one
  candidate; the `_STATUS_TO_STATE` import must be function-local or `import tortoise.sdk` breaks
  on a cycle. **All four fixed above** — verified against the reviewer's own quoted evidence, but
  **not re-dispatched**: the gate had spent its 3-cycle cap, and a 4th fresh verifier would be a cap
  overrun (`AGENTS.md` §Hard Cap: a fresh reviewer never replenishes the budget).

The residual risk this disclosure carries is a plan-text edit verified only by its author. It is
mitigated at the next gate: the exact-head `code-review` re-examines the whole declared surface
(R1–R7) against the real diff, and PROVE's mutation runs are what prove each named check reddens.

### Review Scope Contract

**Class:** `code`

**Risk surface** — what this change can break, each with the check that would catch it:

- R1 **False absence persists or moves**: a repo WITH imported issues still answers
  `repo_not_indexed`/`no_prior_knowledge`, or the "enable every repo" advice still fires, or the
  machine-readable `has_prior` stays `False` on an arm that returns repo knowledge → caught by the
  E2E assertion block (both graph states), which asserts `has_prior is True` beside the repo row.
  `has_prior` answers "did this read surface prior knowledge" (semantic hits OR the repo's imported
  issues), so on the no-semantic-match arm with a populated `repo_stats` it is `True`.
- R2 **Cross-repo bleed / a prefix without its terminator**: `acme/widget`'s read returns
  `acme/widgets`' issues → caught by the E2E importing exactly `acme/widget` **and** `acme/widgets`
  and asserting `acme/widget`'s `repo_stats` counts only its own issues (deleting the `#` from the
  prefix reddens it).
- R3 **A partial/unread store proves absence**: a graph fault in the repo read returns a
  `no_prior_knowledge`/`repo_not_indexed` body instead of an error → caught by the unavailable-read
  arm (the read propagates; `_safe` converts to an error dict).
- R4 **Declared surface growth** (a new MCP tool/param/SDK method, or a changed MCP description) →
  `uv run python tools/surface_manifest.py check` (the declaration surface — it cannot see a
  *response* field) plus the unchanged `tool_registry.py:1079` description.
- R4b **Response-shape drift** (a new/changed response field, or `data_points` exceeding `limit` on a
  `repo=` read) → the E2E's **exact top-level key-set assertion** on the body, plus a
  `len(data_points) <= limit` assertion on a `repo=` read **whose semantic hits are fewer than
  `limit`** — the case where the append CAN happen, plus the CAP test
  (`test_the_repo_row_never_pushes_past_the_limit`): two gate-passing Points already fill `limit=2`,
  so an uncapped append returns three rows and reddens. (The one-hit case does not bite — 1 < 2
  always has room — and the existing exact-dict assertions pin `repo_stats` only, never the
  top-level body.)
- R5 **Truncation regression (#8447)**: a return path misses `_with_truncation` → caught by
  `tests/test_8447_issue_insight_truncation.py`.
- R6 **Tenant isolation**: the new read escapes the org namespace → impossible by construction (same
  `proj`), pinned by `test_cross_team_isolation`.
- R7 **`open` counts a closed issue as open** (a folded-closed issue excluded wrongly, or a pre-S0
  position-less row with `status='completed'` counted open) → caught by step 1 importing one open +
  one closed issue through the real indexer (the close folds through the real projection, so
  `isClosed`/`pipelineSlot='terminal'` are the row's own values) and asserting `open == 1`; plus a
  seeded position-less `status='completed'` `pm:issue` Object asserted not-open, AND a **reopened**
  pre-S0 row asserted OPEN — the legacy word is a FALLBACK that applies only where the row carries
  no position, mirroring the indexer's own reader (`_object_state_to_issue_state`), so a leftover
  `status='completed'` cannot override a folded `active` position. The legacy arm reads
  `_STATUS_TO_STATE` (`tortoise/indexer/github_indexer.py:294`) by a FUNCTION-LOCAL import, never a
  re-spelling. Mutation evidence: step 4 deletes that arm → the legacy-row assertion reddens.
**Threat classes:** (not adversarial)
**Out of scope — must NOT be raised** (note, file, do not chase):
- the default `tortoise_search` population being Point-only (the issue forbids changing it; #1843
  impact analysis owns discoverability),
- legacy pre-#1844 `statement` Points not counted as `prior_issues` (a re-index writes Objects;
  counting both would double-count),
- a bare (non-`owner/name`) `repo` argument not resolving (identical to today's contract; resolving
  it needs ambiguity rules the issue does not ask for),
- measurement latency / 504s (#16154), fixture style, prose preference.
**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.
