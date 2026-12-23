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

**Current research direction · 2026-12-22.** [The exploration](03-scope.md) supersedes the delivery proposal below. Start with a whole-company reconstruction. Compare evidence selection, coverage and reasoning before judging specific interventions. The earlier examples concern individual situations. Earlier integration and UX recommendations remain background only. No pilot is underway.

**[HIGH]** [The operating-model ruling](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7109875272) calls for qualitative checks of required and erroneous links. [Current consolidation](../../../tortoise/memory_consolidation.py) ranks a bounded set of merge, connection and finding proposals using impact and uncertainty. These provide examples for comparison. The score alone cannot establish what a human answer would change.

**[LOW]** Whether richer questions or useful action suggestions recur is unknown. The two desk examples in the study are hypothesis generation only. Verify with independent cases, original sources and domain-owner judgment.

## Earlier work on a possible feed

**Question.** People trying to correct consequential mistakes in shared memory cannot review every edit. Could a small set of exceptions help? Could history alone work? What if nobody looks?

**Method.** Complex user behaviour, familiar delivery mechanisms. Test the former with real use and the latter with repeatable examples. No parent brief. Reuse [support drift](../../architecture/SUPPORT-DRIFT.md) for the meaning of a change in support. No repeat investigation of confidence propagation. This brief covers the review experience and integration gap. It precedes implementation.

### Strategy Context

**[MEDIUM]** Review effort competes with the work people came to do. [Microsoft's human-AI interaction study](https://www.microsoft.com/en-us/research/publication/guidelines-for-human-ai-interaction/) evaluated guidelines with practitioners across multiple products. [Google's monitoring guidance](https://sre.google/sre-book/monitoring-distributed-systems/) explains why interruptions must earn attention. Neither proves that people want another queue. Compare new answers after correction against the existing Clarify workflow. If source coverage is the limiting factor, fix ingestion instead.

### UX Pattern Research

**[MEDIUM]** [Linear Inbox](https://linear.app/docs/inbox) separates priority and other updates and lets readers change grouping. Our [Clarify drawer](../../../website/apps/dashboard/src/sense-making-ui/ClarifyDrawer.jsx) already gives people controls for pending edits. [MapView](../../../website/apps/dashboard/src/MapView.jsx) requests five items and supports entity history. The UX review identified a blind spot when an important change lands on an entity nobody opens. Treat a short priority view as one hypothesis. Compare it with review during an ordinary task. Include a keyboard-only correction and an unselected entity. Never let a low-confidence cosmetic edit outrank a highly consequential mistake solely because it is more uncertain.

#### When should someone review a memory?

[updated 2026-12-22 — added direct comparisons with agent memory systems and reopened interaction choices]

**[MEDIUM]** The closest precedent is an API for reviewing inferences that can already affect retrieval. A second pattern asks before saving. A third checks the memory when it matters to an answer. These behaviors can coexist. Product documentation establishes available mechanisms. It provides no comparative evidence that a dedicated inbox improves decisions in a shared workspace.

| Product and evidence | What actually happens | What to test in Tortoise |
|---|---|---|
| [Supermemory inferred memory review](https://supermemory.ai/docs/recall/memory-review.md) | Its v3 API lists unreviewed inferences within a namespace. Approval removes the inference flag and keeps the memory searchable. Declining removes it from search. Undo restores it to review. | Can people tell that a provisional inference may already affect results? Can they repair an accidental rejection? This is evidence for a queue API. The UI, ranking and impact policy remain open. |
| [GitHub Copilot Memory](https://docs.github.com/en/copilot/concepts/prompting-and-context/copilot-memory) | Interactive CLI and app sessions can ask before storage. Cloud agent and code review do not ask. At use, Copilot is instructed to check repository citations against the current branch. That check is fallible. | A previously confirmed connection loses its supporting evidence. Does a person discover this before relying on it again? Could an authorized source check resolve it quietly? |
| [ChatGPT memory](https://help.openai.com/en/articles/8590148-memory-in-chatgpt) | People can correct a summary. Sources can appear with an answer and may omit some influences. Availability varies. | Try correcting from the answer someone is using. Also test a consequential mistake on an entity they never visit. Personal memory controls alone cannot establish authority over shared facts. |
| [Mem0 feedback](https://docs.mem0.ai/platform/features/feedback-mechanism) and [history](https://docs.mem0.ai/api-reference/memory/history-memory) | Developers can record a reaction and reason against a memory and retrieve its history. | Can people distinguish “irrelevant to me” from “this is wrong for everyone”? Only an attributable factual contribution should change shared support. |
| [Letta MemFS](https://docs.letta.com/concepts/memfs/index.md) and [tool permissions](https://docs.letta.com/agent-sdk/permissions/index.md) | Memory edits have version history. Independently, an application can approve, deny or edit tool calls. | Can someone inspect a past edit without granting permission for a future action? Neither feature alone demonstrates an inference inbox. |

**[LOW]** Each product description is a single-vendor observation. Verify against a live version when available. [LangChain's human-in-the-loop workflow](https://docs.langchain.com/oss/python/langchain/human-in-the-loop) provides an adjacent example of pausing a proposed action and resuming after a response. This is useful for the external harness. Applying it to every inference would block routine reversible learning.

**[MEDIUM]** Approval has several meanings. Permission to store a claim, testimony that it is true, preference about what to see and permission to act have different consequences. A reviewer who hides an item has supplied no factual evidence. A reviewer who knows the real goal can supply an attributed correction. A consumer repeating the original source supplies no independent corroboration. Preserve these distinctions across human and agent responses.

**[LOW]** Prototype hypothesis — compare discovering a consequential error during ordinary work with actively reviewing outstanding changes. Use the same cases and time allowance, include a confidently wrong link and a harmless uncertain one, and let people walk away. Ask what they believe changed, what will wait, and who can act. Check their next answer, missed mistakes and unnecessary interruptions. A separate review destination may add no value. No source here validates a fixed count, a classifier or a particular layout.

### Workflow Pattern Research

**[HIGH]** Reuse one memory sweep. [#15903](https://github.com/daniel-ospina/tortoise/issues/15903) covers consolidation and bounded questions. [#16956](https://github.com/daniel-ospina/tortoise/issues/16956) covers candidate generation, the capped second pass and structural semantics. [Hosted startup](../../../tortoise/hosted_api.py) schedules the sweep. In [run_consolidation_cycle](../../../tortoise/memory_consolidation.py) at 659346cb16, tokens_used starts at zero and does not increment before cost estimation. A cost ceiling does not establish that model inference runs. Verify deployment separately. The pilot consumer supplies a new observation from an explicitly authorized external check. A human decision stays with the authorized human.

[updated 2026-12-22 — separate connected-source review from obtaining new evidence]

**[HIGH]** [The consolidation decision](https://github.com/daniel-ospina/tortoise/issues/15903#issuecomment-7828389534) separates periodic memory maintenance from fast belief propagation. [The second-stage decision](https://github.com/daniel-ospina/tortoise/issues/16956#issuecomment-7896908797) limits model use to shortlisted cases. At 3656807fcc, [_load_graph_snapshot](../../../tortoise/memory_consolidation.py) reads objects, linked claim text and source identifiers for unlinked claims. I found no original-passage fetch in that cycle. [Storage architecture §12.5a](../../architecture/STORAGE-ARCHITECTURE.md) and [the sufficiency router](../../../tortoise/sufficiency_router.py) define how to assess assembled evidence, limit escalation and preserve source spans. The router itself performs no retrieval. Verify a connected-document-only answer with no external agent before counting this as working.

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
| A separate review destination improves detection | Low, single-source hypothesis | Supermemory exposes a queue API | Compare against correction in context and current Clarify with equal review time |
| People distinguish factual confirmation from granting permission | Low, unverified | Comparison above | Ask users to predict the next answer and any external effects before responding |

## Contradictions and adoption

**[HIGH]** A record of past changes and a request for a decision serve different needs. Preserve access to covered changes. Test how much to bring forward. The existing Clarify limit applies to that workflow only. A high-impact unresolved conflict stays open when ignored. Internal evidence review belongs to consolidation. Only an explicitly authorized external client performs a new live check. [#14404](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7109875272) reserves wider proactive delivery for validation. Pilot actively internally, with no new default event types for existing subscribers. Retain the existing MCP tool count. No revised ontology or new business execution authority.

**[HIGH]** Supermemory clears an inference flag on approval. Our prior [consolidation boundary](https://github.com/daniel-ospina/tortoise/issues/16956) preserves the distinction between a reversible proposal and a contested change. Keep the origin of an inference even when someone confirms it. Prior confirmation cannot settle later contradictory evidence. An agent permission check cannot resolve a factual dispute.

## Source Confidence Summary

| Claim | Confidence | Basis |
|---|---|---|
| Review timing varies across systems | Medium | Five product families, vendor documentation only |
| A memory correction and permission to execute have different effects | Medium | Supermemory, Mem0, Letta and LangChain |
| Any one documented product behavior holds in our deployment | Low | Single vendor per product, verify in a live pilot |
| A dedicated destination or learned ranking improves outcomes | Low | No comparative results in the reviewed sources |

## Required Evidence

Test missed high-impact items, review time, cost per useful correction, stale replies, cross-permission leakage and downstream answer accuracy. Measure usefulness with and without the consumer. Neither a dismissed item nor a successful delivery proves a customer outcome.

## Raw Notes
- **2026-12-22T13:45:40** [canonical] Microsoft study and W3C PROV. Evaluate correction in context and trace evidence to its origin.
- **2026-12-22T13:45:40** [precedent] Linear Inbox and Stripe webhook types. Separate narrowing a view from activating delivery.
- **2026-12-22T13:45:40** [pitfalls] Google SRE and GitHub webhook delivery. Limit interruptions and protect against repeat delivery.
- **2026-12-22T13:45:40** [adversarial] A user may never open a changed entity. A consumer may repeat existing evidence. Test both explicitly.
- **2026-12-22T13:48:56** [canonical] WCAG 2.2 keyboard operation https://www.w3.org/WAI/WCAG22/Understanding/keyboard.html
- **2026-12-22T13:48:56** [pitfalls] WCAG 2.2 status updates without changing focus https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html
- **2026-12-22T15:15:33** [competitor] Supermemory v3 reviews inferred memories already searchable. GitHub Copilot can ask before storage, then check citations at use. See linked primary documentation above.
- **2026-12-22T15:15:33** [precedent] ChatGPT exposes some sources at use. Mem0 separates feedback and history. Letta versions memory and separately mediates tool calls. LangChain pauses actions.
- **2026-12-22T15:15:33** [adversarial] A high-confidence error can escape uncertainty-only selection. Prior confirmation can go stale. Test discovery outside the current task and when nobody responds.
- **2026-12-22T15:42:07** [canonical] At 3656807fcc, memory_consolidation.py:1114–1220 reads graph data and source IDs. STORAGE-ARCHITECTURE §12.5a separates the evidence decision from actual retrieval. Use a document-only control to verify the integration.
- **2026-12-22T17:09:56** [adversarial] Reframed #17089 as discovery. Existing onboarding choices answer a tempting question. An issue number mistaken for a goal can generate a pointless question. See the two worked examples in 03-scope.md.
