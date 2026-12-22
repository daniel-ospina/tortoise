---
audience: public
title: "Attention feed — scope for approval"
type: engineering
domain: product
doc_status: draft
created: 2026-12-22
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: Tortoise Attention feed, 17089
---

# Attention feed — scope for approval

[Issue #17089](https://github.com/daniel-ospina/tortoise/issues/17089) · [Rationale](01-alignment.md) · [Research](research-brief.md)

**Approval requested for a pilot.** Can a team catch a consequential mistake, correct it once, and trust the next answer without supervising every automatic change?

## Scope Boundaries

### In Scope

1. **Review what matters.** Open one feed from the map. Default to Important, at most five grouped items at a time. All shows the authorized history of covered changes, newest first. Filter both by Changes, Questions and Suggestions. Choose minimum impact and types separately for a subscription. A change remains inspectable even when it needs no approval.
2. **Inspect and correct.** Show what changed, what it affects, the supporting sources, who or what inferred it, whether it already took effect and uncertainty where available. Confirm from first-hand knowledge, add a source, correct a link or leave it alone. Record who supplied each contribution and what earlier evidence it revises.
3. **Answer questions.** Resolve a conflict or missing connection from the UI or a permitted agent. Permit “I don’t know”. A user can defer without hiding a question from teammates. The existing policy governs which changes can happen automatically.
4. **Subscribe with an agent.** Provide a filtered, recoverable data feed and response method. Actively pilot one opted-in consumer that looks up additional evidence for a specific question, returns it or defers to a person. Use the same items and permissions as the UI. The user chooses delivery independently of how they handle it.
5. **Follow a goal.** Exercise one suggestion when a linked issue closes without the promised verification. The harness can run an allowed check and return the result. Show whether the customer outcome was verified, remains unknown or failed.

### Out of Scope

Defer other business workflows, general task dispatch and cross-provider recovery to the execution layer. Defer new notification channels, changing existing subscribers and broad rollout until design-partner evaluation under #14404. Defer learned ranking until a controlled comparison. No new MCP tools, ontology vocabulary, parallel maintenance schedule or approval requirement for routine changes. All covers the pilot's meaningful events, not a raw database audit.

### Boundary Rationale

Tortoise maintains its own model and publishes information. A customer or their harness owns external action. The pilot puts both sides to work on one problem without requiring the customer to install our fleet. An outbound message is never a grant of authority.

## Customer Value Map

| Capability | What someone gets |
|---|---|
| Review | Find the one important change without opening every entity or clearing an inbox. |
| Inspect and correct | Understand why the connection appeared and fix the next answer. |
| Answer | Resolve uncertainty once, even if several records depend on it. |
| Subscribe | Let an existing agent gather evidence without losing control of shared memory. |
| Follow a goal | See when a closed ticket still leaves the customer problem unsolved. |

## Pilot example

> **Changed automatically · High impact**
>
> Tortoise linked “Improve GitHub import” to “Faster onboarding”. This affects the explanation of why the team is building it. The issue mentions the setup screen, but its acceptance test measures retrieval.
>
> **Inspect sources** · **Confirm** · **Correct** · **Add evidence**

If the user ignores a permitted provisional link, it stays provisional and can change with new evidence. An unresolved high-impact contradiction stays unresolved. No click, snooze, delivery or passage of time counts as support.

**Impact** answers what could change if this were wrong. **Confidence** describes the available support for the inference. Show the basis and label unknowns. Do not present a matching score as a calibrated probability. A user confirmation is an attributed assertion. An agent quoting an existing document preserves the original source. Recompute support where applicable. Structural links remain separate from claim belief.

## What wakes a worker

- The existing periodic Tortoise worker reviews internal evidence under its budget. Reuse its output for the feed. A new item does not start another full graph scan.
- A subscription can wake a consumer for an eligible revision. Recheck freshness, access, whether a new source is available, existing work ownership and available budget. One investigation per matching item revision and policy. No automatic paid overflow, repeated self-replies or give-up-as-success.
- A harness with permission can read a linked acceptance comment or run a named verification. It may submit evidence, never impersonate an owner. If the answer needs authority, ask the responsible person. When offline, reconcile from current state on reconnect. Pause and unsubscribe prevent further dispatch.

## Complexity

| Axis | Rating | Reason |
|---|---|---|
| UX | High | People need to distinguish already-applied changes from unanswered questions. |
| Architecture | High | Subscriptions, delayed replies, replay and access changes cross environments. |
| Ontology | Medium | Reuse existing claims and sources without turning a structural edit into belief. |
| Accessibility | Medium | Live updates and corrections must preserve focus and convey state without color. |

### Axis Research Notes

> **Findings date:** 2026-12-22

UX, architecture and ontology reuse [UX Pattern Research, Tech Stack Research and Workflow Pattern Research](research-brief.md), respectively. Those sections cover the boundary questions of filtering, delegation and source identity. Accessibility needed two additional primary reads (2 of 2 returned). Follow [keyboard operation](https://www.w3.org/WAI/WCAG22/Understanding/keyboard.html) and [status messages](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html) when new items arrive during review.

## High-level end-to-end tests

### E2E-1 · Catch the important mistake
**Given** 100 routine automatic changes and one high-impact wrong link on an unopened entity, **when** a user reviews Important, **then** the error appears in the first five **and** they can find all 101 changes in All, inspect groups and filter by type and impact without changing anyone else's settings.

### E2E-2 · Do nothing
**Given** a reversible automatic connection, a serious disputed connection and an action suggestion, **when** nobody responds, **then** the first stays provisional, the dispute stays open **and** no evidence, approval or business action is invented.

### E2E-3 · Correct once
**Given** the example above and authoritative contrary evidence, **when** a reviewer corrects the goal using only the keyboard while new items arrive, **then** focus remains usable and the result is announced **and** a fresh session answers with the corrected goal and permitted source, retaining prior history.

### E2E-4 · Distinguish independent evidence
**Given** an inferred claim, **when** a person confirms first-hand, a client echoes the same source twice, and a contrary source arrives, **then** only independent contributions affect support **and** the user can inspect disagreement and correct a structural connection without propagating belief through it.

### E2E-5 · Answer through the consumer
**Given** a question about which goal an issue serves and a subscription for questions only, **when** the client finds new acceptance evidence, **then** the attributed response reaches the same item and a fresh query reflects the supported answer **and** unrelated changes never wake the client. With insufficient evidence the question remains open.

### E2E-6 · Recover without repeating work
**Given** an offline subscriber, **when** it reconnects after cursor expiry and receives a duplicate plus a late reply after a human correction, **then** current eligible items are recovered once **and** neither duplicate support, repeat investigation nor silent overwrite occurs.

### E2E-7 · Respect access and limits
**Given** a restricted source, revoked access, an exhausted budget or a paused subscription, **when** review or delivery is attempted, **then** no hidden content or revealing counts leak **and** no unauthorized write, agent wake or extra spend occurs. Budget exhaustion leaves an honest pending state.

### E2E-8 · Verify the customer outcome
**Given** a merged import fix without retrieval proof, **when** the consumer receives a suggestion, **then** an authorized check exercises the deployed user path **and** only a passing observation establishes that result. Failing and unavailable checks leave distinct visible states. A repeated suggestion cannot trigger duplicate checks.

## How we judge the pilot

Compare current Clarify, chronological history and simple impact rules on matched examples. Label consequential errors before ranking. Track first-five recall, blind accuracy of subsequent answers, reviewer time, false alarms, model use and duplicate actions. Sample lower-ranked items for misses. Try a classifier on ambiguous cases only if rules miss consequential items. Keep the simpler option unless the classifier improves recall at the same review volume within budget. No wider rollout without improved answer quality, tolerable review time, zero access violations and zero duplicate actions on the challenge set.

**Gate** · Scope approval pending. Independent scope and duplication reviews, UX choices, test design, planning, decomposition and deployment verification are outstanding.
