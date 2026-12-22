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

**Decision requested.** Is it worth exploring how a team can catch a consequential mistake, correct it once and trust the next answer without supervising every automatic change?

“Attention feed” names the information people and authorized agents can receive. The UX phase will establish how people encounter it, what they want to do and when Tortoise should stay quiet.

## Scope Boundaries

### In Scope

1. **Notice what matters.** People can discover consequential changes beyond the entities they already know to check. They can choose the kinds and amount of information they receive and revisit permitted changes later.
2. **Understand and correct.** People can tell what already took effect, what is uncertain, what might be affected and what evidence supports it. They can supply first-hand confirmation, contrary evidence or a correction that improves subsequent answers.
3. **Resolve uncertainty.** A person or permitted agent can address missing or conflicting evidence. Someone who cannot answer can leave it unresolved for others.
4. **Use an existing agent.** Actively test one opt-in consumer that receives relevant items, investigates a specific question and returns new evidence or defers. Delivery preferences and authority to respond remain independent.
5. **Check one outcome.** Explore whether a team can recognize when a closed issue still lacks proof of the promised result. A permitted harness can verify it and report what happened.

### Out of Scope

Defer general task dispatch, cross-provider recovery and other business workflows. No new notification channels, changes to existing subscriptions by default or wider rollout before design-partner evaluation under [#14404](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7109875272). No new MCP tools, ontology vocabulary, parallel maintenance schedule, mandatory review of routine changes or full database audit. Learned ranking requires comparative evidence.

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

## What the UX prototypes should settle

A team asks why it built GitHub import. Tortoise connected the work to onboarding because the ticket mentions setup. The acceptance test points to retrieval. Meanwhile the issue has closed, but nobody has checked whether a customer can find an imported document.

During UX, try contrasting interactive prototypes with the owner using this same story. One could let someone encounter the problem in their normal work. Another could invite them to review changes across the workspace. Include an interruption, a return after doing nothing and an agent offering evidence. Compare with current Clarify. Let people use each version without coaching and ask them to predict what happens next.

- Which moments deserve attention? Which feel like chores? What is missed when nobody opens the affected entity?
- What would someone want to do here? What evidence or explanation of uncertainty helps them decide?
- Can they tell what has already happened, what still needs them and what they can safely ignore?
- Does the follow-up on the customer outcome help, or belong elsewhere?

Agree on the experience and minimum useful behavior together before detailed planning. Leave navigation, grouping, labels, defaults, volume, ordering, confidence display and interactions open. Drop ideas that do not help. Return material changes in scope for approval.

## Boundaries that apply to every prototype

- A reversible automatic inference may remain provisional. An unresolved high-impact conflict waits for an authorized decision. Silence, delivery and personal preferences supply neither evidence nor permission.
- Keep impact separate from confidence. Preserve origin, disagreement and prior evidence. A first-hand assertion is attributable. Repeating a source adds no corroboration. Correcting a structural link does not itself transmit belief.
- Reuse the existing budgeted memory sweep. The optional external harness investigates only eligible work within its budget, with fresh permissions and no automatic paid overflow. It can supply evidence, never impersonate an owner. Reconnects, retries and late replies must be safe. Pausing or unsubscribing stops further dispatch.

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
**Given** a confidently wrong connection on an unfamiliar entity among routine changes, **when** a person reviews what affects their work, **then** they can discover the mistake without knowing where to look **and** adjust what they receive by type and impact while retaining access to the other permitted changes. Personal preferences leave shared evidence and teammates’ settings intact.

### E2E-2 · Do nothing
**Given** a reversible inference, a serious dispute and a suggested external action, **when** a person ignores them and returns, **then** they can tell which change already affected retrieval and which still awaits a decision **and** no new evidence, approval or external action follows from silence.

### E2E-3 · Correct once
**Given** the import scenario and authoritative contrary evidence, **when** a reviewer corrects the goal using only the keyboard while new items arrive, **then** focus remains usable and the result is announced **and** a fresh session answers with the corrected goal and permitted source, retaining prior history.

### E2E-4 · Distinguish independent evidence
**Given** an inferred claim, **when** a person confirms first-hand, a client echoes the same source twice, and a contrary source arrives, **then** only independent contributions affect support **and** the user can inspect disagreement and correct a structural connection without propagating belief through it. A previously confirmed answer must reflect a later material dispute.

### E2E-5 · Answer through the consumer
**Given** a question about which goal an issue serves and a subscription for questions only, **when** the client finds new acceptance evidence, **then** the attributed response reaches the same item and a fresh query reflects the supported answer **and** unrelated changes never wake the client. With insufficient evidence the question remains open.

### E2E-6 · Recover without repeating work
**Given** an offline subscriber, **when** it reconnects after cursor expiry and receives a duplicate plus a late reply after a human correction, **then** current eligible items are recovered once **and** neither duplicate support, repeat investigation nor silent overwrite occurs.

### E2E-7 · Respect access and limits
**Given** a restricted source, revoked access, an exhausted budget or a paused subscription, **when** review or delivery is attempted, **then** no hidden content or revealing counts leak **and** no unauthorized write, agent wake or extra spend occurs. Budget exhaustion leaves an honest pending state.

### E2E-8 · Verify the customer outcome
**Given** a merged import fix without retrieval proof, **when** the consumer receives a suggestion, **then** an authorized check exercises the deployed user path **and** only a passing observation establishes that result. Failing and unavailable checks leave distinct visible states. A repeated suggestion cannot trigger duplicate checks.

## How we judge the pilot

Compare prototypes with current Clarify on matched tasks at equal review time. Label consequential mistakes beforehand. Measure detection, unnecessary interruptions, time to correct, accuracy of fresh answers against independent evidence and whether people correctly predict the effects of acting or ignoring. Count missed cases even when nobody opens the item.

For the active pilot, compare with and without the consumer. Measure cost per useful correction, duplicate work and access violations. Test a classifier only if a simpler approach misses consequential cases. Require better detection at equal review effort within budget. Wider use requires better answers, acceptable effort, no access violations or duplicate actions in the challenge cases and design-partner validation.

**Gate** · Scope approval pending. Independent scope and duplication reviews, interactive UX exploration and agreement, test design, planning, decomposition and deployment verification are outstanding.
