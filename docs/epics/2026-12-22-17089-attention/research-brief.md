---
audience: public
title: "Attention feed — research for #17089"
type: engineering
domain: product
doc_status: draft
created: 2026-12-22
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: Tortoise Attention feed, 17089
---

# Attention feed — research for #17089

> **Findings date:** 2026-12-22

**Question.** People trying to correct consequential mistakes in shared memory cannot review every edit. Could a small set of exceptions help? Could history alone work? What if nobody looks?

**Method.** Complex user behaviour, familiar delivery mechanisms. Test the former with real use and the latter with repeatable examples. No parent brief. Reuse [support drift](../../architecture/SUPPORT-DRIFT.md) for the meaning of a change in support. No repeat investigation of confidence propagation. This brief covers the review experience and integration gap. It precedes implementation.

### Strategy Context

**[MEDIUM]** Review effort competes with the work people came to do. [Microsoft's human-AI interaction study](https://www.microsoft.com/en-us/research/publication/guidelines-for-human-ai-interaction/) evaluated guidelines with practitioners across multiple products. [Google's monitoring guidance](https://sre.google/sre-book/monitoring-distributed-systems/) explains why interruptions must earn attention. Neither proves that people want another queue. Compare new answers after correction against the existing Clarify workflow. If source coverage is the limiting factor, fix ingestion instead.

### UX Pattern Research

**[MEDIUM]** [Linear Inbox](https://linear.app/docs/inbox) separates priority and other updates and lets readers change grouping. Our [Clarify drawer](../../../website/apps/dashboard/src/sense-making-ui/ClarifyDrawer.jsx) already gives people controls for pending edits. [MapView](../../../website/apps/dashboard/src/MapView.jsx) requests five items and supports entity history. The UX review identified a blind spot when an important change lands on an entity nobody opens. Test a short priority view plus searchable history, with type and impact filters. Include a keyboard-only correction and an unselected entity. Never let a low-confidence cosmetic edit outrank a highly consequential mistake solely because it is more uncertain.

### Workflow Pattern Research

**[HIGH]** Reuse one memory sweep. [#15903](https://github.com/daniel-ospina/tortoise/issues/15903) covers consolidation and bounded questions. [#16956](https://github.com/daniel-ospina/tortoise/issues/16956) covers candidate generation, the capped second pass and structural semantics. [Hosted startup](../../../tortoise/hosted_api.py) schedules the sweep. In [run_consolidation_cycle](../../../tortoise/memory_consolidation.py) at 659346cb16, tokens_used starts at zero and does not increment before cost estimation. A cost ceiling does not establish that model inference runs. Verify deployment separately. The optional consumer investigates only a specific unresolved question using additional permitted evidence. If it has no independent source, abstain. A human decision stays with the authorized human.

**[MEDIUM]** [W3C PROV](https://www.w3.org/TR/prov-dm/) distinguishes attribution and derivation. Apply our [ontology](../../ONTOLOGY.md) to the underlying evidence. Keep the original source when a client relays a document. A direct attestation and an agent repeating the same document are different cases. Test a second independent source, a refutation and a replay. A structural link can be corrected without transmitting belief.

### Tech Stack Research

**[HIGH]** [Delivery](../../../tortoise/webhook_delivery.py) already provides signed retries and stable identifiers. [GitHub](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks) documents stable delivery IDs on redelivery. [Stripe](https://docs.stripe.com/webhooks) supports selecting event types. A subscription is not permission to change memory. Recheck access when reading and replying. Test a retry after a lost acknowledgement and a stale answer after a concurrent edit.

**[MEDIUM]** The systems review found that _upsert_clarify_item stores queue state separately from the event feed. The hosted sweep collects counts. [Clarify routes](../../../tortoise/sense_making_routes.py) expose list, batch accept, snooze and dismiss. I found no equivalent, versioned answer with a supporting source in those routes. Verify actual delivery of each type before claiming coverage. Keep an authorized current-state read for clients recovering from an expired cursor. Follow [storage architecture](../../architecture/STORAGE-ARCHITECTURE.md) for durable records and rebuildable views.

### Assumptions Register

| Assumption | Confidence | Source | Validation |
|---|---|---|---|
| Candidates are available | High | Worker and Clarify code above | Observe an eligible sweep in a test workspace |
| A small set of rules can rank consequential mistakes | Medium | Existing impact and uncertainty ranking, Linear precedent | Compare chronology, current ranking and rules against blind reviewer labels |
| A classifier adds enough value | Low, single-source proposal, verify when labelled data is available | Epic hypothesis | Evaluate only on ambiguous cases, count cost and misses |
| Internal use predicts external adoption | Low, single-source hypothesis, verify with design partners | Alignment | Measure repeat use and retention with opt-in users before expansion |

## Contradictions and adoption

**[HIGH]** An exhaustive log and a five-item review budget serve different needs. Keep the complete authorized history available and enforce a limited default. A high-impact unresolved conflict stays open when ignored. The recommendation to automatically investigate applies only to an opted-in external client. [#14404](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7109875272) reserves wider proactive delivery for validation. Pilot actively internally, with no new default event types for existing subscribers. Retain the existing MCP tool count. No revised ontology or new business execution authority.

## Required Evidence

Test missed high-impact items, review time, cost per useful correction, stale replies, cross-permission leakage and downstream answer accuracy. Measure usefulness with and without the consumer. Neither a dismissed item nor a successful delivery proves a customer outcome.

## Raw Notes
- **2026-12-22T13:45:40** [canonical] Microsoft study and W3C PROV. Evaluate correction in context and trace evidence to its origin.
- **2026-12-22T13:45:40** [precedent] Linear Inbox and Stripe webhook types. Separate narrowing a view from activating delivery.
- **2026-12-22T13:45:40** [pitfalls] Google SRE and GitHub webhook delivery. Limit interruptions and protect against repeat delivery.
- **2026-12-22T13:45:40** [adversarial] A user may never open a changed entity. A consumer may repeat existing evidence. Test both explicitly.
- **2026-12-22T13:48:56** [canonical] WCAG 2.2 keyboard operation https://www.w3.org/WAI/WCAG22/Understanding/keyboard.html
- **2026-12-22T13:48:56** [pitfalls] WCAG 2.2 status updates without changing focus https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html
