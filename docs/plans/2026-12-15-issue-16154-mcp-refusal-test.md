---
title: "Verify that an HTTP timeout reaches a waiting MCP search (#16154)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, hosted search, model queue
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7718274582 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Verify that an HTTP timeout reaches a waiting MCP search

## Scope + Plan — #16154

### Confirmed problem

The [existing scope R1](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7714546354) requires the caller's final timeout to leave its unstarted question out of the model. All 349 selected tests still passed when a disposable copy disconnected the MCP search from the HTTP refusal. The caller received the right error but the original question reached the model. The [post-merge evidence](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7718130526) and [direct JSON transport control](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7718274582) reproduce the gap. High confidence in this missing coverage. The unmodified code passed. This is no estimate of frequency on the hosted service.

**FALSIFIER:** Do not add the test if equivalent existing coverage detects the broken link, the real authenticated search never queued, the tool deadline wins first, the new check survives the broken link, or it depends on timing luck.

### Research and alternatives

The [contradiction check and primary sources](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7718274582) retain the existing refusal and one-count policy. Restoring the removed status-only check would accept an inner authentication failure. Delaying entry to the application exercises a different case where the dispatch need never begin. An extra buffering application proved the behavior in isolation but duplicates transport machinery. Use the actual one-response JSON option before mounting the existing authenticated application. Keep the existing streaming cases, including live work.

### Complexity and domains

Standard. Low product, architecture, operational and UX risk. Medium testing risk from concurrent work and restoration of global test settings. This is one test-only follow-up. No production, copy, feature, dependency, analytics, public surface, default setting or deployment changes.

### Integration Surface Map

| Surface | Risk | Proof |
| --- | --- | --- |
| Authenticated MCP over HTTP | A rejected login, an inner timeout or a request that never reached search makes the test misleading | A real eligible request is pending behind a held active request before the outer 504. There is exactly one breach. |
| Worker and neighboring tests | The caller sees the correct status but its input is encoded later, or cleanup contaminates another request | Observe actual input and normal completion, prove a disconnected implementation fails, run the existing streaming cases in both orders. |

### Wiring

At `41c485d32c54` the following are the relevant connections. Recheck on the implementation base before editing.

| Producer | Consumer and test |
| --- | --- |
| `tests/test_10893_pre_handler_parts.py:638–669, 757–797, 1031–1061` | The existing authentication, temporary Organization, mounted client and first-call blocker supply real request handling and observable inputs. The 200-only helper cannot assert an HTTP 504. |
| `tortoise/mcp_server.py:12790–12797` | The application builds a Streamable HTTP transport. The locked FastMCP 4.2.7 factory consults its JSON response setting when no explicit argument is supplied. Select this only for the isolated test before the client fixture is constructed. |
| `tortoise/hosted_api.py:8080–8090, 8128–8131, 8317–8324` | The outer wait owns the final HTTP refusal. The active exchange carries the refusal to a pending request. |
| `tortoise/mcp_server.py:1817–1828, 1843–1847, 1903–1905, 1965–1978` and `tortoise/query_refusal.py:77–98` | Before dispatch an existing refusal prevents work. After dispatch an eligible child inherits the exchange. The tool also has its own deadline. Order these deadlines for this test only. The omission must follow from the real refusal. |
| `tests/test_10602_wait_bound_breach_visible.py:344–382` and `tests/test_10893_pre_handler_parts.py:1242–1250` | The tool-first double-count case and the inner-timeout test are controls. Preserve them and exercise their paths with the new case. |

### Implementation and proof

1. Verify the clean base, current surface and neighboring plans. Use one cloud checkout, disposable HOME and data, locked dependencies and the approved test lane. Check the existing controls, including the test without a valid outer link. If that fault is already caught, report the test and stop.
2. Add one behavior test in `tests/test_10893_pre_handler_parts.py`, with only minimal test setup. Use the existing mounted fixture, temporary key and held active request. Arrange only test-local response mode and deadline order. Prefer events to sleeps. Bound every wait. No production instrumentation or source checks. Set up a true concurrent caller and positively witness the eligible pending input before the outer refusal, not just an elapsed duration.
3. After the caller's 504 release the active work. Require normal completion of the live request and the abandoned handler with no cancellation or unobserved exception. Check that no expired text entered a model batch and the count rose by one. Always release and join work on failure. Restore the fixture and global settings even if setup or the response fails. In the same interpreter, compare the actual FastMCP response option before fixture setup and after its teardown, for both the passing path and a forced error. A subsequent successful response alone cannot prove this because the existing helper accepts both formats.
4. Demonstrate green on the real code and red on isolated copies that sever just the child link and separately suppress publication on the outer final-refusal path. Verify both still have a true queued request and a single 504 and that each fails for the extra model input. Use invalid authentication as a negative control. In an isolated process deliberately suppress restoration of the changed JSON option. Require the before/after comparison to catch that leak on normal and forced-error exits. Re-run after restoring clean bytes. Run the test in both orders with the streaming control, repeat the focused check at least three times, then run the pre-handler, read-stage, batching, transport, expansion and breach-visible suites. Record per-file time, including the incremental cost. Use the normal fresh code and test reviews and exact-head evidence. Reference #16154 without closing it.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. A false positive accepts an unstarted request, an authentication failure or an independent tool timeout. Require direct evidence of eligible queued work and an outer 504 with one breach. A broken key must invalidate the control. A disconnected child must produce an unwanted model input and fail.
- R2. A stopped neighbor, late failure or leaked change to response mode hides a regression. Require the active result, termination of abandoned work, full cleanup on all exits, confirmed restoration of the pre-test JSON option and a subsequent working streaming control. Omitting restoration must fail the before/after comparison. Removing outer publication must fail on actual input. Both standard and reversed order must pass on the unmodified implementation.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless caused by this test, newly reachable or defeating its purpose.

- New product behavior, changes to the test framework, live traffic, settings outside the disposable test, other backlog work and broad rewrites of existing checks.

**Acceptance:** Both risks demonstrated at the reviewed head. No runtime change. Clean independent code and test reviews. Normal reviewed PR only.

## Independent plan review

**Rounds:** 2 (verifiers: 1 per round, class: code)

1. R1. Corrected the tool-first order in the research record and added quoted internal lines, the falsifier, remaining uncertainty and raw notes. R2. A successful client call accepts both response types. Require a direct comparison before setup and after teardown, including a forced error. Suppressing restoration must be detected.
2. Reopened the plan, issue evidence, code and locked transport sources in a fresh context. The reviewer confirmed both controls can detect the stated faults. NO ISSUES FOUND.
