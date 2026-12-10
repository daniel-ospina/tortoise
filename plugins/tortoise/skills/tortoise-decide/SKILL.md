---
name: tortoise-decide
description: Make a decision with the Tortoise graph — the decision is a lifecycle-bearing Event, its options are ordinary entities, criteria and findings attach to the options, and the ranking reads EP confidence. Invoke this skill when the user needs to decide between options and the graph should hold the process.
domain: capability
type: Workflow
status: live
tags: [tortoise, graph, decision, epistemology, ep-confidence]
summary: "The decision workflow on the Tortoise graph — decision event, options as entities, criteria/findings as claims wired to the options → EP confidence ranking. Tool-based (MCP) so it runs against hosted tenants; graph-scripts/decide.py is the self-host variant."
created: 2026-08-23
updated: 2026-12-04
allowed-tools: read write bash grep
---

> ⛔ **Read this skill in full before running a decision comparison.** The graph's reasoning (the IMPL/NAND/mitigation structure) is the deliverable — the ranking is the read-out.

# tortoise-decide

Make a decision **on the graph**: the decision, its options, the criteria, the
findings, the reasons (edges), and the resulting confidence ranking all live in
Tortoise — so the decision is auditable, comparable across time, and re-runnable
as new evidence lands.

## The model, in one screen (this is what changed)

A decision is an **Event with a lifecycle** — a process, not the instant of
choosing. It opens, is worked, and closes with an **outcome**. Its options are
**ordinary entities**, not a kind. So:

| what | what it is in the graph | ⛔ NOT |
|---|---|---|
| the decision | an `Event` with `eventKind: decision` — `startedAt`, and `endedAt` + an **outcome** (the selected option's id, or the literal `none`) when it concludes | a Point |
| an option | **any entity playing that role** — a candidate that does not exist yet is a `draft` entity; one that already exists is that entity, at whatever lifecycle it already has | a Point of any "option" kind |
| a criterion | a **claim** — a `statement` Point — attached to the **options** it judges | a "criterion" kind |
| a finding | a **claim** — a `statement` Point; the *evidence* is the `:Source` behind it | an "evidence" kind |

**There is no `option`, `criterion` or `evidence` kind, and you must not write
one.** Those are roles, not types. A kind that is not declared is accepted with a
warning and then read as nothing — the graph will look populated and answer no
question you asked.

**Why an option is a `draft` entity.** A candidate that does not exist yet is
`draft`: that is what makes "considered and never committed" a state rather than
a cleanup problem, and it is why ten candidates can sit in one decision and the
pool filters itself. An option that **already exists** is simply that entity —
do not mint a second one, and do not deprecate it because a decision rejected it.

⚠️ **A `draft` is inert in the committed ranking.** Committed belief propagation
skips drafts, so a pool made only of drafts ranks nothing. That is by design (a
candidate must not move committed belief before it exists) and the read-only
ranking for drafts is a separate surface that is not built yet (#15147 S8). So:
if the options are things that **already exist**, use them as they are; if they
are not yet real, expect no ranking and say so rather than reporting zero.

## The 8-step workflow (authoritative)

1. **Refine the decision with the user.** What exactly is being decided? Name it
   — the name is the decision event's identity, so naming it again later reuses
   the same record instead of filing a second one. Get the **options** right
   before anything else — the user owns the option set.
2. **Research options and criteria.** What are the candidate options? What
   criteria will they be judged on? What findings are relevant? (For deep
   research, pair with the `research` skill — new findings land on the graph and
   connect to the decision.)
3. **Check with the user:** list the criteria (for value) + the options (for
   completeness) — confirm before wiring edges.
4. **Connect criteria → options.** For each criterion that supports or undermines
   an option, create an operator edge:
   - `crit:1 -[IMPL]-> opt:a` — the criterion argues FOR the option
   - `crit:1 -[NAND]-> opt:b` — the criterion argues AGAINST the option
   ⛔ **Criteria attach to the OPTIONS, never to the decision.** The graph says
   *"this state is based on these reasons"* — never *"this decision was made
   because of these reasons"*. An `IMPL`/`NAND` edge that targets the decision
   event is a modelling error, not a shortcut.
5. **Research IMPL/NAND MITIGATIONS to the option–criterion connections.**
   Sometimes a finding NANDs an option itself ("out of stock") — but mostly
   findings **mitigate the operator** (the criterion is TRUE but matters LESS).
   Express fit on the operator, never NAND the option for a bad fit.
6. **Optional: sub-mitigations.** A mitigation can itself carry an operator on
   the edge → mitigations of mitigations (nested relevance).
7. **Options can also IMPL/NAND among themselves** — two go well together
   (IMPL), three are mutually exclusive (NAND) with those two.
8. **Close the decision.** When the user has decided, record the **outcome** on
   the decision event — the selected option's id, or `none` if the deliberation
   concluded without choosing — and set `endedAt`. If the decision is instead
   called off, it ends **without** an outcome; a decision that is still open has
   neither. Do not invent a third field to tell these apart: the pair
   `(endedAt, outcome)` is what distinguishes them.

Then run the EP computation and present the **ranked options with their
confidence** — plus the *why*: the top reasons (edges) that moved each option.

## Execution (tool-based — MCP tools)

Use the Tortoise MCP tools (no local FalkorDB needed for hosted tenants; self-hosted users with a local MCP server use the same names — otherwise use the script variant below):

**One create door, three layers** — `tortoise_create_entity(type=..., ...)`
creates the `:Event`, the `:Object` and the `:Point` alike. Use it rather than a
per-layer verb: the layer is the thing you decide, and the door is the same.

1. **Create the decision event** — `tortoise_create_entity(type="event", ...)`
   with `props={"eventKind": "decision"}` and the decision's name (`startedAt`
   too if the deliberation began earlier than now). One event per decision: a
   second call for the same decision files a **second** record, so reuse the one
   you have.
2. **Create the options as ENTITIES** — `tortoise_create_entity(type="object",
   ...)` per option with `props={"objectKind": ..., "status": "draft"}`. A
   candidate that does not exist yet is created `draft`; anything that already
   exists is referenced by its id and left alone. Nothing here takes an "option"
   kind.
3. **Create the criteria and findings as `statement` Points** —
   `tortoise_create_entity(type="point", ...)` with
   `props={"pointKind": "statement", "credibility": "high|medium|low"}`, dedup
   by content so a re-run converges. ⚠️ **A `statement` gets NO system default —
   pass the word.** The #2199 birth provision (Beta(3,1), provenance
   `system-default`) is granted to the decide-part kinds only — and those are
   exactly the kinds this flow no longer writes. A `statement` is an ordinary
   evidence claim: a word you pass is ONE weak evidence body on top of the flat
   Beta(1,1), i.e. Beta(1.1,1.0) recorded `set-by-author`, and **omitting it
   leaves the claim with no baseline, which EP refuses** — fail-closed, because
   ranking an uncalibrated evidence claim is worse than not ranking. Attach a
   `:Source` as well when you have one; that is what raises the claim properly.
   There is NO promote/calibrate step in this workflow: give the credibility as
   you write the claim and the flow ranks on the first try.
4. **Record the menu** — link the decision event to each option it weighed with
   `tortoise_link_entities(relation="aboutObject", ...)`, one call per option.
   ⚠️ Wire them one at a time: the event door's `aboutObject` takes the single
   string form and silently writes nothing for a LIST (a known defect), so a
   list would leave the menu empty while looking successful.
5. **Wire the edges** — an operator per criterion→option / finding→option edge,
   and for a mitigation use strength in `[0.10, 0.50]` (0.50 = strongest
   dampening — single source: `tortoise/weights.py` module docstring, #2315).
   `strength` is the graded DAMPENER of the operator's effective EP weight:
   `w_eff = w * (1 - strength)` — a 0.30 mitigation keeps 70% of the weight,
   0.50 keeps 50%; dampened, never refuted. It is NOT how true the reason is
   and is NOT fused into any prior (the mitigation POINT's own belief is
   calibrated like any decision part). EP reads `mitigation_strength` via
   `compute_operator_weight`.
6. **Compute** — `tortoise_compute_confidence` (EP belief propagation on the
   decision subgraph) → the per-option confidence.
7. **Sanity** — `tortoise_check_structure` before presenting (the graph must
   be structurally sound: no orphan operators, edges well-formed).
8. **Close it** — record the outcome and `endedAt` on the decision event (step 8
   above). A run that ranks and never closes leaves the decision open, and an
   open decision reads identically to a concluded one by its lifecycle word
   alone — only the outcome slot tells them apart.

### Output contract

```text
Decision: <name>
Options ranked by EP confidence:
  1. opt:a  — <confidence> — top reasons: <edges>
  2. opt:b  — <confidence> — top reasons: <edges>
Mitigations applied: <n> (relevance-adjusted operators)
Outcome: <selected option | none | not concluded>
```

If the options are all drafts the ranking will be empty — say **that**, naming
the reason, instead of presenting a zero as a result.

## Researching the decision (`research-domain`)

A decision is only as good as the evidence wired into it. When step 2 needs real
research rather than the user's own knowledge, let the research loop drive the
evidence set:

```text
research(broad) → mine → UC2 gaps → research(gaps) → mine → repeat
```

The control signal is `tortoise_recall(mode="gaps", query=<decision label>)` —
the graph's UC2 query for claims that are **load-bearing but under-supported**
(`load / (1 + support)`, where load is outgoing IMPL + NAND and support is
incoming IMPL + `extractedFrom` Source edges). Each cycle sends the next research
round at exactly the options and criteria the graph cannot yet justify; the loop
stops on convergence or at the cycle budget (default 3). Two consequences for
this workflow:

- Run the loop **before** step 5 hardens the mitigations. A criterion that is
  load-bearing and unsourced is precisely what a mitigation pass otherwise papers
  over — the criterion stays TRUE and stops mattering, so the missing evidence
  never gets filed.
- The open-gaps list is the honest answer to "why is this option ranked where it
  is?". Present it alongside the ranking, so low confidence reads as *unresolved
  evidence* rather than as disagreement.

## Self-host variant

`graph-scripts/decide.py` runs the same model locally against a FalkorDB
(`--db` URI / `TORTOISE_DB_URI`): `--options/--criteria/--findings/--edges/
--truth-edges/--relevance-edges/--decision` (JSON) or `--input file.json|yaml`
with the full decision definition. Same input shape as the tool-based flow — an
option is a description (minted as a `draft` entity) or `{"id": "<existing>"}`,
and `--decision` carries the outcome. Hosted tenants use the MCP tools above.

## Anti-patterns (the corruption classes)

- ⛔ **Never write an `option` / `criterion` / `evidence` kind** into
  `pointKind`, `objectKind` or anywhere else. They are roles. If you find
  yourself choosing between them, you have skipped the layer decision — ask
  *what is this thing* (an entity that exists, or a claim about one), not
  *what is it to this decision*.
- ⛔ **Never attach criteria or findings to the decision event.** They attach to
  the options. The one thing the decision record holds about its answer is the
  **outcome**.
- ⛔ **Never infer "selected" from a lifecycle word.** An option being `live`
  does not mean this decision chose it; an option rejected here can be `live`
  because it serves another purpose. Selection is recorded as the outcome, at
  close.
- ⛔ **Never deprecate an option because the decision rejected it.** Rejection is
  decision-scoped; the same thing can be rejected for one purpose and in use for
  another.
- ⛔ **Never pass a bare `aboutObject`/`context` as a point prop** — it's a
  node property, non-canonical + invisible to traversal. Wire edges
  explicitly (ID-based).
- ⛔ **Never NAND an option/criterion for bad fit** — express fit on the
  operator (truth vs relevance).
- ⛔ **Never let operator resolution fall back to stub nodes** — every edge
  source/target must be a real created id.
- ⛔ **Don't store decisions as first-class Points** — the decision dimension is
  the decision-as-Event timeline.

> ⚠️ **Two known gaps in this skill, stated rather than hidden.** (1) Some tool
> names above may be retired in favour of a container verb; refreshing them is
> tracked separately (#8080), so follow the tool list your agent actually has
> when a name does not resolve. (2) The **participation role** — *which* option
> this decision weighed, selected or passed over, recorded per decision on the
> edge between the option and the decision — is declared in the model but not
> yet writable: the structural-edge lane has no attribute carrier for it
> (#15147 S4). Until it lands, the menu is recorded by linking the decision event
> to its options (`aboutObject`) and the outcome records the winner, so *what we
> weighed* and *what won* are answerable while *which we rejected, and why per
> decision* is not.
