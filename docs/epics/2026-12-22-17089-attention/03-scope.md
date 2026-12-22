---
audience: public
title: "Exploration · What can Tortoise infer, ask or suggest?"
type: engineering
domain: product
doc_status: draft
created: 2026-12-22
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: Tortoise Attention feed, 17089
---

# Exploration · What can Tortoise infer, ask or suggest?

[Why this matters](01-alignment.md) · [Research context](research-brief.md) · [#17089](https://github.com/daniel-ospina/tortoise/issues/17089)

**Research question.** Given the imperfect record of a real business, can an agent find something consequential that the team does not already know, or help someone make a better decision?

Start by looking at the work. Keep proposed changes on paper. No writes of speculative relationships into shared memory, notifications, external actions or new maintenance jobs. The [previous delivery scenarios](https://github.com/daniel-ospina/tortoise/blob/43d9a2d0159e6f2873696cd288bc8f828e3a40c1/docs/epics/2026-12-22-17089-attention/03-scope.md) are archived examples for a possible later phase.

## Three independent lines of inquiry

### 1. Which connections can the agent know?

Start from a concrete objective or decision. Try to explain why some work matters to it, through which intermediate outcome, and what evidence would disprove that explanation. Let the agent discover candidate relationships without supplying a list of missing edges.

Compare what it inferred with what the map already records, then check original sources, dates and superseding decisions. Separate an explicit fact, a supported inference, a plausible alternative and an unknowable intention. Shared words, an empty field or a disconnected item alone justify no link. Include a plausible but wrong connection and a case where nothing is missing. Ask a domain owner what important relationship the agent overlooked.

### 2. Which questions earn a person's time?

Let a capable agent generate questions freely before introducing categories, templates or ranking. Keep the raw attempts. Check the connected record for each answer. Drop repeats, questions already settled and requests to do the agent's own research. Treat inaccessible material as an access limitation.

For each survivor, write out two credible answers. What would change in the explanation, priority or next action under each? Who could answer from experience? Would the benefit justify the interruption now? Allow no question. Ask the person to judge usefulness before revealing the agent's rationale. Preserve their rewording and the rejected questions.

### 3. Can the agent suggest a useful next step?

Start from an objective, current state, dependencies and constraints. Ask what is preventing progress and what observation supports that diagnosis. Compare a proposed step with the team's actual plan and doing nothing. Check whether it duplicates work, depends on an unmade decision or confuses a closed task with an achieved result. Name an observable change that would make it useful and when to abandon it. Leave the suggestion unevaluated if the owner or outcome is unavailable.

## First desk exercise · 22 December 2026

These are selected examples from existing records, interpreted by an agent with context. They illustrate the method. There was no blind trial, owner grading or measured customer impact.

**Onboarding.** [The setup decision](https://github.com/daniel-ospina/tortoise/issues/1976#issuecomment-7960630029) and [the first actions](../../../website/apps/dashboard/src/FirstActions.jsx) offer a decision and a business map. [The GitHub analysis decision](https://github.com/daniel-ospina/tortoise/issues/1843#issuecomment-7896288549) calls for connecting issues to business entities. One plausible connection is that imported work can make that first map explain a real business decision. These sources do not prove a new user actually learns why the team did the work.

- Discard “Should setup offer a map or a decision?” The choice is recorded. Also avoid inferring that opening a map proves activation. [Completion rules](../../../tortoise/onboarding/state.py) differ by path.
- Candidate for a team choosing what to improve next — “A new teammate can name our products after seeing the map but still cannot explain why a project was funded. What, if anything, did we need them to understand on that first visit?” If orientation is enough, examine omissions and confusing labels. If explaining decisions matters, trace one work item to the decision and its rationale. Check for an existing answer before asking.
- Candidate step — take one real imported issue with a known rationale. Ask an unfamiliar teammate to explain it using the map. Then reveal the original issue. If the rationale is absent there too, the missing input matters. If it exists, trace whether extraction, linking, retrieval or presentation lost it before recommending a fix.

**False goals.** [An audit](https://github.com/daniel-ospina/tortoise/issues/15909#issuecomment-7878463251) found bare issue numbers classified as goals. Asking which strategic goal a ticket number represents would burden someone with an extraction mistake. [An existing fix](https://github.com/daniel-ospina/tortoise/issues/16987#issuecomment-7897153225) covers classification. Suppress the question and avoid suggesting the same fix again. If current evidence is needed, distinguish historic records from newly ingested examples before drawing conclusions about today's data.

## How to learn from the next cases

1. **Discover.** Select varied real situations, including a business decision outside engineering, a stalled objective, a completed objective and a case where silence is correct. Preserve what was available at the time. Include cases chosen by someone who knows what the agent is likely to miss. Keep sensitive examples private.
2. **Challenge.** Give a fresh agent the objective and accessible record without the desired answer or previous suggestions. Save its initial output. Compare graph evidence alone with permitted original passages. Reveal a withheld decision or later outcome only after recording the predictions. Check for leakage from newer summaries. Keep historical reconstruction distinct from discovering something genuinely new.
3. **Judge.** Show anonymized alternatives in mixed order alongside the existing approach, where available, and a no-intervention option. Collect first-hand judgments, reasons, disagreements and the actual change in understanding or intended action. An interesting question may be untimely. A sensible next step may already be underway. A preferred suggestion still needs follow-up to establish impact.
4. **Generalize cautiously.** Describe patterns only after examining the outputs. Try them on different, unseen cases. Report misses, false connections, redundant interruptions, abstentions and unresolved judgments alongside successes. Track effort for later comparison. Only once useful examples recur should we test whether rules, retrieval, a classifier or a cheaper model preserve them.

## Research output and stopping point

Keep a small set of source-backed cases showing what the agent saw, its initial attempt, what survived checking, what the person said and what changed. For each of the three questions, report what appears possible, when it fails and what evidence is still missing. Recommend further exploration, stopping, improving inputs or considering a separate product proposal. A negative result is valuable. No automatic transition to UX, feature planning or implementation.
