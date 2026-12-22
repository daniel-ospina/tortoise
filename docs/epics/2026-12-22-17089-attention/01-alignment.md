---
audience: public
title: "Attention feed — alignment for #17089"
type: engineering
domain: product
doc_status: draft
created: 2026-12-22
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: Tortoise Attention feed, 17089
---

# Attention feed — alignment for #17089

**Recommendation — proceed to a bounded pilot.** Important, with no evidence of an emergency. Customer reliability fixes take precedence. Scope remains subject to approval.

Someone trying to use a business map needs to find the few mistakes that change an answer. A list of every link asks them to reconstruct the consequences. A list limited to unresolved questions hides mistakes the system already made.

## Alternatives and reasons to stop

1. Improve ingestion first if missing sources explain most incorrect answers. A feed cannot replace absent evidence.
2. Keep the existing Clarify drawer alone if its open questions are sufficient. It offers the lowest review burden but misses automatic links on entities the reviewer never opens.
3. Expose the existing event log alone if every user has an integration. This moves interpretation and access control work onto clients.

Unsolicited reviews might make trust worse. Compare matched cases against current Clarify. Score fresh answers against held-out evidence, measure review time and check repeat use. Stop expansion if answer quality does not improve or unnecessary review outweighs gains. A working internal loop does not establish external demand.

## Assumptions

High confidence that existing consolidation can supply candidates. Medium confidence that simple impact rules can surface them. Low confidence that internal usage predicts customer adoption.

Independent strategy review, cycle 1, 2026-12-22 — NO ISSUES FOUND. The commercial assessment stays private. See [the epic](https://github.com/daniel-ospina/tortoise/issues/17089).
