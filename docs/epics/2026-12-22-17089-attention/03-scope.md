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
3. **Resolve uncertainty from connected knowledge.** The existing memory consolidation process (“dreaming”) checks the available evidence, including permitted original source material where needed. It can resolve a routine gap, record a provisional inference or leave a question open for an authorized person.
4. **Share selected items with a chosen agent.** Provide a recoverable data feed and an attributed response path. Test one opt-in consumer for work outside Tortoise. People can answer directly without installing a harness. Delivery preferences and authority to respond remain independent.
5. **Check one outcome.** A closed issue can still lack evidence for its goal. Distinguish existing proof from a need for a new observation. Exercise one external check through the opted-in harness.

### Out of Scope

Defer general external research, general task dispatch, cross-provider recovery and other business workflows. No new notification channels, changes to existing subscriptions by default or wider rollout before design-partner evaluation under [#14404](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7109875272). No new MCP tools, ontology vocabulary, parallel maintenance schedule, mandatory review of routine changes or full database audit. Learned ranking requires comparative evidence.

### Boundary Rationale

Use the evidence needed to decide who does the work.

- **Dreaming examines what is already connected.** Start with existing claims and evidence. If needed, use the agreed storage and access paths to inspect the relevant original passage within budget. A connected document can live outside Tortoise. Its location does not make it external research. Keep its source, version and passage. Never count the extracted claim and its original as independent witnesses.
- **Attention exposes the result.** Make applied changes inspectable. Surface unresolved, consequential questions and accept authorized answers against the current revision. A missing permission, failed read or exhausted budget leaves the result unverified. It never authorizes a second search through a more privileged agent.
- **People supply judgment.** A disputed objective or decision requiring authority stays open even if the system finds supporting material. A person can also correct an automatic change after the fact.
- **A user or their harness obtains new evidence.** Looking outside the connected corpus or running a live check requires separate authorization. The pilot uses only the live check for external work. Tortoise can publish a request and record a result. Subscription alone cannot start or authorize a business action.

[Consolidation](https://github.com/daniel-ospina/tortoise/issues/15903#issuecomment-7828389534) owns the internal investigation. [Its approved two-stage design](https://github.com/daniel-ospina/tortoise/issues/16956#issuecomment-7896908797) bounds expensive work. Retrieving permitted original passages through that worker is a dependency to demonstrate. This epic owns the full round trip and must expose any missing connection to those existing workstreams. No second scanner, cron job or budget.

## Customer Value Map

| Capability | What someone gets |
|---|---|
| Review | Find the one important change without opening every entity or clearing an inbox. |
| Inspect and correct | Understand why the connection appeared and fix the next answer. |
| Answer | Resolve uncertainty once, even if several records depend on it. |
| Subscribe | Choose what an agent receives and what it may do independently. |
| Follow a goal | See when a closed ticket still leaves the customer problem unsolved. |

## What the UX prototypes should settle

A team asks why it built GitHub import. Tortoise connected the work to onboarding because the ticket mentions setup. The acceptance test points to retrieval. Meanwhile the issue has closed, but nobody has checked whether a customer can find an imported document.

During UX, try contrasting interactive prototypes with the owner using this same story. One could let someone encounter the problem in their normal work. Another could invite them to review changes across the workspace. Include an interruption, a return after doing nothing and a new verification result. Compare with current Clarify. Let people use each version without coaching and ask them to predict what happens next.

- Which moments deserve attention? Which feel like chores? What is missed when nobody opens the affected entity?
- What would someone want to do here? What evidence or explanation of uncertainty helps them decide?
- Can they tell what has already happened, what still needs them and what they can safely ignore?
- Does the follow-up on the customer outcome help, or belong elsewhere?

Agree on the experience and minimum useful behavior together before detailed planning. Leave navigation, grouping, labels, defaults, volume, ordering, confidence display and interactions open. Drop ideas that do not help. Return material changes in scope for approval.

## Boundaries that apply to every prototype

- A reversible automatic inference may remain provisional. An unresolved high-impact conflict waits for an authorized decision. Silence, delivery and personal preferences supply neither evidence nor permission.
- Keep impact separate from confidence. Preserve origin, disagreement and prior evidence. A first-hand assertion is attributable. Repeating a source adds no corroboration. Correcting a structural link does not itself transmit belief.
- Reuse the existing budgeted memory sweep. The optional external harness runs only the explicitly allowed check within its budget, with fresh permissions and no automatic paid overflow. It can supply evidence, never impersonate an owner. Reconnects, retries and late replies must be safe. Pausing or unsubscribing stops further dispatch.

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

Use isolated workspaces and fixed examples. Exercise the real producer, user and subscription paths. Check stored evidence, fresh reads and the consumer’s execution records. Use the same issue with different evidence in separate runs. The examples specify observable outcomes. They do not prescribe an interface or exact wording.

### E2E-1 · Recover an automatic change
**Given** an automatic change to an unopened issue and a routine change of a different type and impact, **when** an authorized user narrows and then widens their selection, **then** the narrow result contains only the matching change and the wider result contains both **and** the user can inspect the affected link, origin, evidence and applied state. A second user’s selection stays unchanged. Vary type and impact separately to prove both preferences work.

### E2E-2 · Resolve a gap from the original document
**Given** an unlinked issue, an existing objective and a permitted connected document whose text alone names their unambiguous routine relationship, **when** the scheduled consolidation runs with the harness disabled, **then** a fresh read returns the expected provisional link and cites the correct document version and passage **and** no question or external job is created for that gap. A repeat sweep adds no second link or independent support. Removing the passage in a fresh control workspace must prevent that sourced result.

### E2E-3 · Preserve an unresolved decision
**Given** two permitted sources supporting incompatible goals for a consequential issue, **when** consolidation runs twice and nobody responds, **then** one unresolved question remains with both sources and no newly approved goal **and** ignoring it neither increases support nor triggers external work. A separate low-risk provisional link remains provisional. In a second run, an authorized owner answers the question with an attributed decision. Verify that the question closes once, the selected goal appears in a fresh read and both original sources remain inspectable.

### E2E-4 · Correct once and verify the next answer
**Given** an automatic onboarding link and an authorized owner who knows the issue serves retrieval, **when** the owner corrects it with first-hand evidence using the keyboard as another update arrives, **then** focus is preserved, the result is announced and a fresh session returns retrieval with the owner’s attribution **and** the prior link remains in history only. Replaying the same evidence leaves the independent source count unchanged. A subsequent high-impact contradiction creates one pending question and preserves the correction history.

### E2E-5 · Deliver and receive a result
**Given** an opt-in consumer subscribed solely to missing verification and a workspace with an unrelated question, **when** a closed issue lacks a required live observation, **then** the consumer receives that request alone and can return an attributed observation against its revision **and** the human and programmatic reads agree on the issue, revision and evidence. An existing valid observation for that same release and acceptance criterion produces no new request.

### E2E-6 · Recover after interruption
**Given** an offline subscriber and an outstanding request, **when** its cursor expires, it reconnects, receives a duplicate and replies after a human has superseded the request, **then** the current request is recovered and executed at most once **and** the stale reply cannot overwrite the correction or add duplicate support. Verify one execution for an eligible recovered request and zero for a request already superseded before dispatch.

### E2E-7 · Enforce access and cost limits
**Given** separate runs with a restricted source, a failed source read, exhausted internal budget, a paused subscription, revoked reply rights or exhausted external budget, **when** each affected operation is attempted, **then** hidden content and counts stay absent, failed or capped reads give no verified answer, paused delivery stops, revoked writes fail and capped work incurs no extra spend **and** none of those failures redirects the investigation to a different agent. Check each case independently against a permitted control.

### E2E-8 · Prove the promised customer result
**Given** a release that promises imported documents can be found, **when** an authorized harness imports a uniquely named document and searches for it as the intended user in the deployed test workspace, **then** only retrieval of that document records a pass with the release, observation and source **and** a completed search missing it records failure while an unavailable test stays unverified. Closing a ticket or delivering a request alone leaves the outcome unverified. Run this once for a standalone fix and once for a component. In the latter, closing the component leaves the parent outcome unverified until the full path passes.

## How we judge the pilot

**Functional acceptance.** Require the outcomes above on fixed cases, including negative controls. Distinguish a real source read from an already-extracted answer and a real consumer run from successful delivery. Record a missing dependency as unverified. An isolated simulation cannot establish the deployed result.

**UX evaluation.** Compare prototypes with current Clarify on matched tasks at equal review time. Label consequential mistakes beforehand. Measure unaided detection, unnecessary interruptions, time to correct and whether people predict the effects of acting or ignoring. A reachable change can still go unnoticed.

**Customer value and cost.** Check fresh answers against independent evidence, count unnecessary questions and measure the cost of useful corrections and completed checks separately. Compare the live check with manual verification. Track unresolved customer outcomes after issue closure. An individual passing check establishes only the tested behavior on that release. Set pilot thresholds before evaluation. Consider learned ranking only if simpler approaches miss important cases. Wider use requires better answers, acceptable effort, no access violations or duplicate actions in the challenge cases and design-partner validation.

**Gate** · Scope approval pending. Independent scope and duplication reviews, interactive UX exploration and agreement, test design, planning, decomposition and deployment verification are outstanding.
