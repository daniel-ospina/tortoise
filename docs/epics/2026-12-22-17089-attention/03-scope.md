---
audience: public
title: "Exploration · Can an agent understand a business from its memory?"
type: engineering
domain: product
doc_status: draft
created: 2026-12-22
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: Tortoise Attention feed, 17089
---

# Exploration · Can an agent understand a business from its memory?

[Why this matters](01-alignment.md) · [Research context](research-brief.md) · [#17089](https://github.com/daniel-ospina/tortoise/issues/17089)

**Start with the company.** Give an unfamiliar agent the available record and ask it to explain how the business works. Let it tell the story before giving it a checklist. See what it finds important, whose perspective is missing and where it admits uncertainty. A list of related entities is insufficient.

**Current scope is discovery.** The [earlier delivery scenarios](https://github.com/daniel-ospina/tortoise/blob/43d9a2d0159e6f2873696cd288bc8f828e3a40c1/docs/epics/2026-12-22-17089-attention/03-scope.md) are archived. Run read-only studies on permitted data. Keep private material out of public artifacts. Internal participants may review the study. Do not initiate outreach, write inferred relationships into live memory or execute suggestions. Later experiments that require changes, customer participation or rollout need a separate decision.

## The first experiment

1. **Unaided account.** Start a fresh session with the company identity and a cutoff date. Ask “How does this business work, what is it trying to change, and what leads you to that view?” Save the answer and exactly which evidence it saw. Record access failures separately. Run a second, explicitly prompted pass to measure what requires guidance.
2. **Check the account.** Can someone follow a particular customer's problem through the offer, acquisition, first value, repeat use and how the company earns enough to keep serving them? Identify the user, buyer and payer separately. Explain how a current objective supports another objective, which teams and decisions affect it, what is being built, and what evidence would show progress. Look for feedback from customers that changed the plan. Allow other business models and unexpected themes.
3. **Independent reference.** When available, internal reviewers familiar with product, commercial work and operations each name consequential facts, tensions and plausible mistakes before reading the answer. Check against dated originals and outcomes withheld from the reader. Do not let a later summary leak a withheld answer. Capture disagreements. Mark missing human judgments as unassessed. Documentary intent, implementation, observed use and paid outcomes are distinct.
4. **Grade each explanation separately.** Mark it missing, named, explained through a supported relationship, or corroborated by an independent observation. Separately mark an honest unknown, unsupported certainty, stale claim or contradiction. A missing revenue figure need not be an error. Calling an interested prospect a paying customer is. Keep the sources and the consequence of each mistake. No aggregate score can cancel a consequential fabrication.

## A progression of experiments

Each round starts from the previous failure and preserves earlier examples that worked. Compare before and after on new cases as well as the originals. These are research directions with conditional stopping points.

| Round | Change one thing | Evidence for the next decision |
|---|---|---|
| 1 · Discover | Compare the unaided narrative with a guided business review using the same evidence. | Record which parts of the business emerge spontaneously, require prompting or remain unknowable. |
| 2 · Locate the loss | Fix reader, prompt, cutoff and evidence budget. Compare ordinary search, a walk from high-level goals, and an expert selection from the same graph. Separately supply a minimal set of original records. | If better selection helps, investigate retrieval. If originals alone help, trace source access, ingestion and representation. If the reader fails with clear originals, examine reasoning. Missing source evidence remains unknown. |
| 3 · Improve and repeat | Test one proposed repair in an isolated replay. Hold back a different objective, business function or period. | Keep it only if it repairs the explanation on fresh examples without new consequential errors, lost evidence or permission leaks. Otherwise revisit the diagnosis. |
| 4 · Test change over time | Reconstruct the business before and after an actual customer response, policy reversal or priority change. Hide later evidence until the first account is frozen. | Can the agent revise the affected goals and decisions, explain what changed, and leave unrelated conclusions intact? |
| 5 · Find useful questions | Let the agent propose connections and ask freely. Compare with the current approach and silence. Search for an existing answer before involving anyone. | A person identifies a specific choice or interpretation that changed. Record questions that wasted attention and needed questions the agent missed. |
| 6 · Test advice | Reconstruct a past planning moment. Compare a suggested next step with the actual plan and no action, then reveal later evidence. Follow with prospective suggestions kept private for review. | Distinguish plausible advice, changed priorities, follow-through and observed customer outcomes. A historical match alone cannot establish impact. |
| 7 · Test delivery and economics | After useful interventions repeat and a separate product decision authorizes UX and cost experiments, compare in-context help, a digest, an optional attention stream and silence. Compare cheaper approaches against the strongest examples. | Measure missed consequential cases, disruption, correction time, cost and downstream value. Stop if no delivery method earns its attention cost. |
| 8 · Test transfer and rollout | After a separate product decision, repeat with consenting teams in another domain, respecting access boundaries and [the design-partner reservation](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7109875272). | Expand gradually only where the benefit persists. Pause on unauthorized disclosure, misleading advice or rising review burden. Preserve user control and rollback. |

**Why this order matters.** A missing link in one search can be a retrieval problem. A product goal with no evidence of customer benefit can be a genuine business uncertainty. Neither justifies adding more automatic links. Reuse [operating-model evaluation](https://github.com/daniel-ospina/tortoise/issues/15521) and [planning evaluation](https://github.com/daniel-ospina/tortoise/issues/15909) for applicable controls. Keep the existing extractor and [dreaming](https://github.com/daniel-ospina/tortoise/issues/16956#issuecomment-7896908797) responsibilities intact.

## Later questions to explore once the business is understood

### 1. Which connections can the agent know?

Start from a concrete objective or decision. Try to explain why some work matters to it, through which intermediate outcome, and what evidence would disprove that explanation. Let the agent discover candidate relationships without supplying a list of missing edges.

Compare what it inferred with what the map already records, then check original sources, dates and superseding decisions. Separate an explicit fact, a supported inference, a plausible alternative and an unknowable intention. Shared words, an empty field or a disconnected item alone justify no link. Include a plausible but wrong connection and a case where nothing is missing. Ask a domain owner what important relationship the agent overlooked.

### 2. Which questions earn a person's time?

Let a capable agent generate questions freely before introducing categories, templates or ranking. Keep the raw attempts. Check the connected record for each answer. Drop repeats, questions already settled and requests to do the agent's own research. Treat inaccessible material as an access limitation.

For each survivor, write out two credible answers. What would change in the explanation, priority or next action under each? Who could answer from experience? Would the benefit justify the interruption now? Allow no question. Ask the person to judge usefulness before revealing the agent's rationale. Preserve their rewording and the rejected questions.

### 3. Can the agent suggest a useful next step?

Start from an objective, current state, dependencies and constraints. Ask what is preventing progress and what observation supports that diagnosis. Compare a proposed step with the team's actual plan and doing nothing. Check whether it duplicates work, depends on an unmade decision or confuses a closed task with an achieved result. Name an observable change that would make it useful and when to abandon it. Leave the suggestion unevaluated if the owner or outcome is unavailable.

## Earlier examples of local questions · 22 December 2026

These are selected examples from existing records, interpreted by an agent with context. They illustrate the method. There was no blind trial, owner grading or measured customer impact.

**Onboarding.** [The setup decision](https://github.com/daniel-ospina/tortoise/issues/1976#issuecomment-7960630029) and [the first actions](../../../website/apps/dashboard/src/FirstActions.jsx) offer a decision and a business map. [The GitHub analysis decision](https://github.com/daniel-ospina/tortoise/issues/1843#issuecomment-7896288549) calls for connecting issues to business entities. One plausible connection is that imported work can make that first map explain a real business decision. These sources do not prove a new user actually learns why the team did the work.

- Discard “Should setup offer a map or a decision?” The choice is recorded. Also avoid inferring that opening a map proves activation. [Completion rules](../../../tortoise/onboarding/state.py) differ by path.
- Candidate for a team choosing what to improve next — “A new teammate can name our products after seeing the map but still cannot explain why a project was funded. What, if anything, did we need them to understand on that first visit?” If orientation is enough, examine omissions and confusing labels. If explaining decisions matters, trace one work item to the decision and its rationale. Check for an existing answer before asking.
- Candidate step — take one real imported issue with a known rationale. Ask an unfamiliar teammate to explain it using the map. Then reveal the original issue. If the rationale is absent there too, the missing input matters. If it exists, trace whether extraction, linking, retrieval or presentation lost it before recommending a fix.

**False goals.** [An audit](https://github.com/daniel-ospina/tortoise/issues/15909#issuecomment-7878463251) found bare issue numbers classified as goals. Asking which strategic goal a ticket number represents would burden someone with an extraction mistake. [An existing fix](https://github.com/daniel-ospina/tortoise/issues/16987#issuecomment-7897153225) covers classification. Suppress the question and avoid suggesting the same fix again. If current evidence is needed, distinguish historic records from newly ingested examples before drawing conclusions about today's data.

## How to evaluate later interventions

1. **Discover.** Select varied real situations, including a business decision outside engineering, a stalled objective, a completed objective and a case where silence is correct. Preserve what was available at the time. Include cases chosen by someone who knows what the agent is likely to miss. Keep sensitive examples private.
2. **Challenge.** Give a fresh agent the objective and accessible record without the desired answer or previous suggestions. Save its initial output. Compare graph evidence alone with permitted original passages. Reveal a withheld decision or later outcome only after recording the predictions. Check for leakage from newer summaries. Keep historical reconstruction distinct from discovering something genuinely new.
3. **Judge.** Show anonymized alternatives in mixed order alongside the existing approach, where available, and a no-intervention option. Collect first-hand judgments, reasons, disagreements and the actual change in understanding or intended action. An interesting question may be untimely. A sensible next step may already be underway. A preferred suggestion still needs follow-up to establish impact.
4. **Generalize cautiously.** Describe patterns only after examining the outputs. Try them on different, unseen cases. Report misses, false connections, redundant interruptions, abstentions and unresolved judgments alongside successes. Track effort for later comparison. Only once useful examples recur should we test whether rules, retrieval, a classifier or a cheaper model preserve them.

## Research output and stopping point

Keep each dated company account, its evidence, a list of consequential gaps and a before-and-after comparison for each attempted improvement. Include a small set of source-backed cases showing what the agent saw, its initial attempt, what survived checking, what the person said and what changed. For each of the three questions, report what appears possible, when it fails and what evidence is still missing. Recommend further exploration, stopping, improving inputs or considering a separate product proposal. A negative result is valuable. No automatic transition to UX, feature planning or implementation.
