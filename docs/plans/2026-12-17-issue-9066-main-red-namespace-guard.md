---
title: "Route test_13173's team-001 namespace through the hosted fixture (#9066)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-17
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: ci tests, namespace literal guard, hosted fixture
aboutObjects: "#9066, #16598, tests/test_13173_write_idempotency_key.py, tests/test_markers.py, tests/test_hosted_api.py"
---

<!-- research-path: docs/plans/2026-12-17-issue-9066-main-red-namespace-guard.md#research -->

# #9066 — route `test_13173`'s `team-001` namespace through the hosted fixture

**Issue:** `daniel-ospina/tortoise#9066` (P1, `type:ci-test`, `area:ci-tests`, `complexity:standard`)
**Closes:** `daniel-ospina/tortoise#16598` (the main-red naming this exact guard failure)
**Tier:** `task` / `complexity: standard` (follows the task-workflow-standard pipeline; the lane's
review/VGATE dispatch enforcement is OFF, so PLAN-VERIFY and the code review are the parent merge
chain's harness reviewer at the PR head).

---

## 1. The confirmed problem

`tests/test_markers.py::test_namespace_literals_guard_passing_or_routed` is red on `origin/main`
`bf82edd4b7`: the guard's static scan (`_sdk_call_namespace_literals`, `tests/test_markers.py:708`)
reads every `namespace="..."` literal inside a `TortoiseSDK(/_make_sdk(/sdk_factory(` call block in the
migrated test files (`tests/test_markers.py:675` `_namespace_literals_in_source`), and
`tests/test_13173_write_idempotency_key.py` carries FIVE `ha._make_sdk(namespace="team-001")` literals
at lines 305/357/409/883/969 (landed by `c91a0452f1` #16526) which are neither guard-passing
(`test_*`/`tortoise_test`/`test-`) nor declared in `ROUTED_NAMESPACES`.

The failure reproduces on a clean tree with only this lane's change absent:

```text
TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \
  tests/test_markers.py::test_namespace_literals_guard_passing_or_routed -q -p no:cacheprovider
FAILED tests/test_markers.py::test_namespace_literals_guard_passing_or_routed
AssertionError: un-routed non-test namespace literal(s) ...:
  test_13173_write_idempotency_key.py:305: namespace='team-001'  (× 5)
```

The other two defects listed in #9066's body are already green at this head, measured the same way:
item 1 `tests/test_ci_check_repair.py::test_installer_dry_run_touches_nothing` → passed, and item 3
`tests/test_embeddings.py::test_threshold_one` → passed (fixed in #10199). This change clears item 2's
live instance (`#16598`).

**Falsifier:** if replacing the literal with the fixture's own `TEST_ORG_ID` changed the graph the
hosted route writes vs. the graph the assertions read, one of the five affected tests would flip from
pass to fail. `TEST_ORG_ID = "team-001"` (`tests/test_hosted_api.py:84`) and the value is identical.

## 2. Alternatives considered

1. **Declare `{"team-001": "team-identity"}` in `ROUTED_NAMESPACES` for the file** — rejected.
   `tests/test_markers.py:296-312` records the rejected-alternative precedent (#11900 → #11905): a
   `team-001` row re-authorises every future `namespace="team-001"` literal in the module instead of
   reddening the guard; the fixture's `TEST_ORG_ID` is the single source.
2. **Rename the namespace to a `test_*` name** — rejected. `team-001` IS `TEST_ORG_ID`, the id the
   authenticated hosted fixture writes under; a rename opens a different graph than the route writes
   and the count assertions pass over nothing (same reasoning as #11905 and `test_11702`).
3. **Import `TEST_ORG_ID` from `tests.test_hosted_api` and use `namespace=TEST_ORG_ID`** — chosen.
   This is the established repo pattern (`tests/test_14232_ingest_ack_split.py:58`,
   `tests/test_11702_absent_belief_state.py:70`): the scan is literal-based so a variable is
   out of scope, the routing fact stays single-source in the fixture, and no whitelist row is added.

## 3. Complexity + domains

`complexity:standard`, domain `code` (test-only), one product test file changed plus a plan doc; no
production code, no MCP/SDK surface change, no new test file (so no `config/ci-surfaces.yml` change).

## 4. Integration Surface Map

| Surface | Test layer |
|---|---|
| static namespace-literal guard (`tests/test_markers.py:819`) | unit/static guard |
| hosted REST idempotency tests (`tests/test_13173_write_idempotency_key.py`) | integration (embedded graph + TestClient) |
| fixture identity `TEST_ORG_ID` (`tests/test_hosted_api.py:84`) | shared constant |

## 5. Research

See `## Research` below and the `<!-- research: v1 -->` comment on issue #9066. It supports the
chosen fix: the guard rejects un-routed non-test literals, and the existing in-repo precedent for a
hosted-org graph read is to import `TEST_ORG_ID` rather than spell the literal or whitelist it.

## 6. Wiring

| Call site / consumer | What it does | Effect of this change |
|---|---|---|
| `tests/test_13173_write_idempotency_key.py:29` | new `from tests.test_hosted_api import TEST_ORG_ID` import | single source of the org id |
| `tests/test_13173_write_idempotency_key.py` `hosted_env` fixture (`org_id`) | builds the authenticated team dict the hosted routes resolve | now references `TEST_ORG_ID` (same value `"team-001"`) |
| `tests/test_13173_write_idempotency_key.py:306,358,410,884,970` | `ha._make_sdk(namespace=...)` reads the graph the hosted route wrote | now `namespace=TEST_ORG_ID` (same value, no literal) |
| `tests/test_markers.py:819` `test_namespace_literals_guard_passing_or_routed` | scans `namespace="..."` literals in test files | scan finds no literal in this file → green |
| `tests/test_hosted_api.py:84` | defines `TEST_ORG_ID = "team-001"` | imported, unchanged |
| `config/ci-surfaces.yml` | registers `test_13173_write_idempotency_key.py` | unchanged (no new file) |

## 7. Implementation steps

1. Import `TEST_ORG_ID` in `tests/test_13173_write_idempotency_key.py` and replace the five
   `namespace="team-001"` literals and the fixture's `"org_id"` literal with it.
2. Prove the guard: `tests/test_markers.py::test_namespace_literals_guard_passing_or_routed` passes
   (2 passed with the select_graph sibling).
3. Prove the file's behaviour is preserved: the affected hosted idempotency tests pass; ruff passes.

## 8. Rounds

**Rounds:** 0 (verifiers: 0, class: code) — PLAN-VERIFY is not dispatched in this autonomous lane
(dispatch enforcement is OFF and there is no `task` tool); the parent merge chain dispatches the
fresh-context reviewer at the PR head, which is the binding review gate.

### Review Scope Contract

**Class:** code
**Risk surface** — what this change can break, each with the check that would catch it:

- R1 the five `_make_sdk(namespace=…)` reads could resolve a different graph than the hosted route wrote → caught by `tests/test_13173_write_idempotency_key.py` hosted REST tests and `TEST_ORG_ID == "team-001"` value equality.
- R2 the static guard might still see a literal (or a new one could slip in) → caught by `tests/test_markers.py::test_namespace_literals_guard_passing_or_routed`.
- R3 importing `tests.test_hosted_api` could add an import-time side effect/circular import to the core shard → caught by pytest collection and running the affected test file.

**Threat classes** (gate-enforcement only) — `(not adversarial)`
**Out of scope — must NOT be raised** (note, file, do not chase):

- push-to-main `python-ci` run starvation (`#15299`, `#13797`, `#11446`) — a separate structural owner;
- other main reds (`#16623`, `tests/test_hosted_api.py` SimpleNamespace `.headers`);
- pre-existing timing-sensitive failures under shared-box load.

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.

---

## Research

<!-- research: v1 -->

### Targeted Research Findings

> **Findings date:** 2026-12-17
**Search:** rung 2 (`web_search` model `sonar`) — 1/3 returned + primary docs page

**Internal**:

- `tests/test_markers.py:819` — `for fname, lineno, literal in _sdk_call_namespace_literals():` → the guard iterates every literal the scanner finds and reds unless `test_*` or declared.
- `tests/test_markers.py:708` — `def _sdk_call_namespace_literals():` → the scanner walks `TortoiseSDK(/_make_sdk(/sdk_factory(` call blocks for `namespace="..."` literals; a variable is out of scope.
- `tests/test_markers.py:308` — the comment warns "Do NOT add a `{"team-001": …}` entry here" → the repo already rejected whitelisting `team-001`; use the fixture's `TEST_ORG_ID`.
- `tests/test_11702_absent_belief_state.py:70` — `from tests.test_hosted_api import TEST_ORG_ID  # noqa: E402, RUF100` → established pattern for a hosted graph read.
- `tests/test_hosted_api.py:84` — `TEST_ORG_ID = "team-001"` → the fixture id the hosted routes resolve.
- `.github/workflows/python-ci.yml:112` — `# #4367: the nightly schedule was removed — push-to-main is now the ONLY` → no timer path; do not re-add a schedule to fix push-run visibility.

**External**:

- [GitHub Actions concurrency docs](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) → GitHub documents that a concurrency group keeps one pending run, and a newer queued run cancels the existing pending one "even when `cancel-in-progress: false`" (which protects only the running run). This confirms the measured push-run eviction mechanism in #9066 and why this PR does NOT change `python-ci.yml` concurrency (that redesign is #15299/#13797, not a literal-only repair).

**FALSIFIER:** if `TEST_ORG_ID` were not `"team-001"` or if one of the five hosted idempotency tests failed after replacing the literal, the single-source choice would be wrong and the literal would have to stay with a different routing fix.
**Gaps:** the structural push-to-main starvation is unaddressed here and stays open on #9066 (`Still open`), tracked by #15299 / #13797 / #11446.

## Raw Notes

- 2026-12-17 [internal] `pytest tests/test_markers.py::test_namespace_literals_guard_passing_or_routed` on clean HEAD `bf82edd4b7` fails with five `test_13173_write_idempotency_key.py:…: namespace='team-001'` violations.
- 2026-12-17 [internal] item 1 `test_ci_check_repair.py::test_installer_dry_run_touches_nothing` and item 3 `test_embeddings.py::test_threshold_one` pass at the same head.
- 2026-12-17 [external] GitHub Actions concurrency docs confirm pending-run eviction semantics.
