---
title: "Attribute dispatch escalation spend to the serving route"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-31
subjects.team: epistemic-team
aboutSubjects: Tortoise capture
aboutObjects: dispatch spend, S2 decision seam
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/15959#issuecomment-8263118921 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
# Dispatch escalation spend

The epistemic team maintains this capture path under the S2 Decision Seam accounting contract.

## Scope + Plan — #15959

1. **Confirmed problem** (high confidence). Two successful responses can have different prices. At `c10a1892dac6` one aggregate assigns 100,100 prompt tokens to the final provider. Two correct buckets with only 100 rated tokens would falsify the diagnosis.
2. **Alternatives considered**. Rejecting every mixed capture loses known prices. Keeping a full call log grows with call volume. Instead, group successes by serving provider and model, separating reported and silent prices and calls with and without tokens. This bounds storage per route. Keep legacy totals and name a scalar route only on agreement.
3. **Complexity and domains**. Standard backend integration, dispatch metering and session accounting.
4. **Integration Surface Map**. Drive the public escalation callable with scripted model responses through the session rollup. Check receipts with the capture integration test and exercise existing flat inputs.
5. **Research**. [Reproduction and source locators](https://github.com/daniel-ospina/tortoise/issues/15959#issuecomment-8263118921) support capturing identity at success and using the existing pricing and merge paths. This replaces the separate pattern search. Prior decision lookup was incomplete.

### Wiring

| Producer or reader | Behavior and verification |
|---|---|
| RoutingModel and RotatingModel → llm_choice | Read the served pair after each successful call. Test changing provider, changing model and absent identity. |
| Single, batch and confirm calls through _record_call | Keep aggregate metering for replay and as_decider. Preserve the confirmation subset. The unmetered relation candidate fallback remains a no-op. |
| extractor_v2 receipt and rollup_dispatch_spend | Preserve ceiling precedence. Feed each group once into existing pricing and _rollup_llm. Count failed attempts separately with no invented serving identity. Keep flat inputs, closed-choice and Stage 1 unchanged. |
| Session cost readers | Preserve by_stage → provider → model, missing-cost counts, cache split and charge provenance. Reconcile all buckets against totals, including a negative control with one route omitted. |

Discover affected callers with `git grep -nE 'as_escalate|rollup_dispatch_spend|dispatch_escalate|escalate_stats' -- '*.py'`. Classify production, replay and tests separately. Historical receipts and comments are not runtime readers.

### Implementation steps

1. Add failing cases to the dispatch spend telemetry suite. Check both route orders and repeated routes against the committed rate table.
2. Accumulate JSON-safe groups alongside flat totals in llm_choice. Prevent one route's invoice or usage from covering another response.
3. Expand those groups in extractor_v2 and reuse the existing rollup. Run the broader choice, capture and cost suites, lint and repository checks.

### Attribution and reconciliation checks

- R1 follows the existing adapter order in `tortoise/extractor_v2.py:28572` through the two assignments below it. Read last_route, then route, then provider, and model then id, from this response only. RoutingModel publishes `self.last_route = adapter.provider` in `tortoise/model_adapters.py:1866`. RotatingModel publishes `self.route = p.provider` at `tortoise/model_adapters.py:2183` and `self.model = getattr(p, "id", self.model)` at `tortoise/model_adapters.py:2195`. Exercise both shapes, a model change on one provider and a provider change for the same model. Check contradictory cache hits per call.
- R2 uses the existing unknown/unknown bucket for failed attempts on grouped input. Assert failures affect no served bucket, add no tokens or cost, increment missing price and usage once each and leave the session incomplete. A provider invoice of zero counts as reported. A tokenless call without an invoice remains unpriced even when another call on that route reports tokens.
- R2 and R3 never borrow an identity from a previous call. Missing components use unknown bucket keys and cannot be table-priced. A partial identity or disagreement clears both scalar fields. Round-trip a named and unnamed pair through JSON and assert the unknown bucket and known subtotal survive.
- R1 and R3 independently sum all stage buckets including failed attempts against session calls, token and cache totals, missing counts, table counts and cost. In a negative control remove one served route from the breakdown alone and require reconciliation to fail.

### Session reader discovery

Extend the direct caller search with `git grep -lE 'by_stage|cost_by_stage|price_usage_envelope|_capture_cost_props|_emit_capture_ledger' -- '*.py'`. Review any new runtime member before accepting the inventory. Exclude fixture archives, prose and unrelated same-name counters. The SDK session path retains the stage map. The hosted ledger passes it through (`tortoise/hosted_api.py:64734`, `"by_stage": llm.get("by_stage") or {},`). Usage, costing and report tools under tools/longmem_eval traverse nested provider/model maps (`tools/longmem_eval/costing.py:163`, `for stage, providers in by_stage.items():`). Preserve those keys for the downstream report, spend guard, window reconciliation and capture cost tools. Verify with existing capture and pricing suites and discovery checks rejecting both omitted and unexpected readers.

**Rounds:** 2 (verifiers: 1, class: code)

### Review Scope Contract

**Class:** code

- R1 Wrong route or double count → compare each provider/model bucket and session tokens, cache splits and costs for one route, two different rates and a return to the first route. Run the omitted-route negative control above.
- R2 False completeness or lost invoices → assert exact priced amounts, source, missing price and missing usage counts for both unrated orders, unnamed and zero-token responses, failures, and mixed provider/table evidence. Check the separate unknown failure bucket and explicit zero invoice.
- R3 Receipt regression → verify discovered readers, JSON round trip, unnamed-route veto and scalar consensus, aggregate calls and explicit charges, existing flat meter tests and Stage 1 / closed-choice session totals.

**Threat classes** (not adversarial)

**Out of scope** Routing policy, rate changes, public API changes, pre-existing unrelated defects and style preferences.

**Acceptance** Every risk has passing evidence and no unresolved attributable finding.
