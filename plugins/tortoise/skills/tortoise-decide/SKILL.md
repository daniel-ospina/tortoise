---
name: tortoise-decide
description: Make a decision with the Tortoise graph — the decision is a lifecycle-bearing Event, its options are ordinary entities, criteria and findings attach to the options, and the ranking reads read-only EP scenario confidence via tortoise_rank_options. Invoke this skill when the user needs to decide between options and the graph should hold the process.
domain: capability
type: Workflow
status: live
tags: [tortoise, graph, decision, epistemology, ep-confidence]
summary: "The decision workflow on the Tortoise graph — decision event, options as entities, criteria/findings as claims wired to the options → read-only EP scenario ranking via tortoise_rank_options. Tool-based (MCP) so it runs against hosted tenants; graph-scripts/decide.py is the self-host variant."
created: 2026-08-23
updated: 2026-12-27
allowed-tools: read write bash grep
---

> ⛔ **Read this skill in full before running a decision comparison.** The graph's reasoning (the IMPL/NAND/modulation structure) is the deliverable — the ranking is the read-out.

# tortoise-decide

Make a decision **on the graph**: the decision, its options, the criteria, the
findings, the reasons (edges), and the resulting confidence ranking all live in
Tortoise — so the decision is auditable, comparable across time, and re-runnable
as new evidence lands.

## The model, in one screen

A decision is an **Event with a lifecycle** — a process, not the instant of
choosing. It opens, is worked, and closes with a **selection** (`selectedIn`
edge on the chosen option(s), plus `endedAt` on the decision Event). Its options
are **ordinary entities**, not a kind. So:

| what | what it is in the graph | ⛔ NOT |
|---|---|---|
| the decision | an `Event` with `eventKind: decision` — `startedAt`, and `endedAt` + `selectedIn` edge(s) when it concludes | a Point |
| an option | **any entity playing that role** — a candidate that does not exist yet is a `draft` entity; one that already exists is that entity, at whatever lifecycle it already has — linked to the decision via `consideredIn` | a Point of any "option" kind |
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

**How drafts are ranked (`tortoise_rank_options`).** Committed belief
propagation (`tortoise_check_confidence(recompute=True)`) intentionally skips
drafts so an uncommitted candidate never mutates committed graph belief. To rank
a decision's options — including `draft` candidates — call
`tortoise_rank_options(decision=<decision_id>)`. It runs a **read-only what-if
scenario** over the decision's committed neighbourhood plus its own drafts,
writing no posterior, no edge message, and no dirty flag, and returns
`{option_id, rank, confidence, role, basis}` per option (`basis` is a DICT, not a string: `{"node": …, "kind": "scenario", "ep_version": …}`.
`basis["node"]` is the per-node marker — `"scenario-committed"` when NO scenario
factor reached the option, `"not-computed"` when the scenario could not compute
it — and `basis["kind"]` says the number came from a scenario read. So
`basis["node"] == "scenario-committed"` means the number IS this graph's COMMITTED
belief, not a what-if, and must never be presented to the user as a scenario result).

## Workflow overview

Follow these stages in order (the **Execution** section below breaks the operational MCP calls down step by step):

1. **Refine the decision with the user.** What exactly is being decided? Name it
   — the name is the decision event's identity, so naming it again later reuses
   the same record instead of filing a second one. Get the **options** right
   before anything else — the user owns the option set.
2. **Research options and criteria.** What are the candidate options? What
   criteria will they be judged on? What findings are relevant? (For deep
   research, pair with the `research-domain` skill — new findings land on the
   graph and connect to the options.)

   ⛔ **Check the graph BEFORE asking the user for context, and do NOT re-run an
   onboarding interview here.** This skill is invoked repeatedly, and after the
   first few decisions the user's documents and sessions are already in
   Tortoise: start from `tortoise_search_knowledge`, not from a questionnaire.
   The six-category business-context interview belongs to `tortoise-onboarding`
   (`tortoise/onboarding/SKILL.md` → "First-run context discovery") and is run
   there, once — never on every decide call.

   ### Graph-First Criteria Discovery (#16784 — before inventing criteria)

   **Before inventing fresh criteria, discover the active Goal Cascades and
   organizational criteria already in the graph.** Do not build the criteria
   list in isolation: run this discovery step first, then add only the
   decision-specific criteria the graph does not already hold.

   1. **Search the active graph** with existing tools (0 new MCP tools):
      - `tortoise_search_knowledge(query=<decision title + context>,
        entity_type="object")` — find candidate `core:goal` Objects and linked
        rules/standards/strategies/indicators whose text matches the decision.
      - `tortoise_graph_overview(section="structure")` or
        `tortoise_search_knowledge(...)` filtered to goal kinds when you need the
        active Goal population.
      - `tortoise_get_entity(id=<goal_id>)` — for a Goal entity this returns the
        Goal Cascade projection (root, descendants, indicators/targets, parent
        context), so you can see applicable cascades and their ancestry.
      - `tortoise_choices(...)` — inspect/group existing alternative or member
        sets (e.g. competing priorities/menus) rather than minting a parallel set.
   2. **Surface applicable Goal Cascades as criteria (D4 Option A, #16673):**
      reuse the existing Goal/Rule/Standard/Strategy entity **by id** — never
      mint a duplicate shadow `statement` Point. Attach applicable entities to
      the **options** with `tortoise_link_entities(relation="IMPL" |
      "NAND", from_id=<goal_or_rule_id>, target_ids=[<option_id>],
      operator=True, semantics="supports" | "refutes")`.
      Prefer `direction="->"` for a shared Goal/org criterion (it avoids
      bidirectional echo corrupting the shared node across decisions — see
      `tortoise-decide` / `#16673`). Add decision-specific criteria only for
      gaps the graph does not already cover.
   3. **Abstain cleanly — never attach irrelevant goals.** If no active Goal
      Cascade, rule, standard, or strategy matches the decision's title/context,
      record `discovered: []` and continue with decision-specific criteria.
      Do not wire a Goal just because it exists; a negative control must attach
      **zero** irrelevant goals.
   4. **Soft opt-out for hypothetical scenarios.** When intentionally mapping a
      hypothetical scenario, opt out explicitly and disclose it: pass
      `include_org_criteria=False` (or `--no-org-criteria` on
      `graph-scripts/decide.py` / `tortoise decide`), or state in the decision
      record that org criteria discovery was bypassed. The output must say
      org Goal Cascades were **not** consulted; no full scenario-mapping
      machinery is added.

   **When the user hands you a NEW document or note** (a memo, a README, a
   strategy doc, a research dump) that is not in the graph yet, ingest it with
   `tortoise_ingest_knowledge(text=..., title=..., source_url=...,
   source_kind=...)` instead of transcribing its claims one by one: the server
   scrubs secrets, registers the `:Source` under a content hash (so a re-ingest
   of a COMPLETED document is skipped — `status: "skipped_already_processed"`;
   a `partial` one is NOT a duplicate-free retry, so read `status` and re-send
   only its `failed_sections`), and files the Points + IMPL/NAND operators with
   `extractedFrom` provenance in one call. `text=` caps at 100,000 bytes — split a larger
   document by section. Then wire what landed to the options (steps 4-5); the
   extracted Points are ordinary claims and take the same `IMPL`/`NAND` edges as
   any other finding.
3. **Check with the user** (for human-requested decisions; for autonomous or deep technical trade-offs, pause only when crossing multiple org priorities or when Tortoise has low coverage — see **Mode Selection** below): list the criteria (for value, including the discovered Goal Cascade criteria) + the options (for
   completeness) — confirm before wiring edges.
4. **Connect criteria → options.** For each criterion that supports or undermines
   an option, create an operator edge via `tortoise_link_entities(..., operator=True)`:
   - `crit:1 -[IMPL]-> opt:a` — the criterion argues FOR the option
   - `crit:1 -[NAND]-> opt:b` — the criterion argues AGAINST the option
   ⛔ **Criteria attach to the OPTIONS, never to the decision.** The graph says
   *"this state is based on these reasons"* — never *"this decision was made
   because of these reasons"*. An `IMPL`/`NAND` edge that targets the decision
   event is a modelling error, not a shortcut.
5. **Research relevance modifiers for the option–criterion connections.**
   Sometimes a finding NANDs an option itself ("out of stock") — but mostly
   findings **modify the operator's relevance** (the criterion is TRUE but
   bears LESS or MORE on this option). Express fit on the operator via
   `tortoise_adjust_relationship(id=<op_id>, reason=..., magnitude=..., charge=...)`,
   never NAND the option for a bad fit.
6. **Optional: nested relevance modifiers & operator ratings.** A relevance
   modifier reason can itself carry an operator (nested relevance). When you
   can grade how sound a connection is, rate the operator with
   `tortoise_adjust_relationship(id=<op_id>, bias=..., precision=..., consistency=..., directness=...)`.
7. **Options can also couple among themselves** — mutual support (`IMPL`) or
   competition/mutual exclusivity (`tortoise_choices` / `NAND`).
8. **Rank and close the decision.** Call `tortoise_rank_options(decision=<decision_id>)`
   to present the ranked options with scenario confidence and top reasons. When
   the user decides, record the selection via
   `tortoise_link_entities(relation="selectedIn", from_id=<winner_id>, to_id=<decision_id>)`
   and set `endedAt` on the decision Event via `tortoise_update_knowledge`.
   (Use `tortoise_choices` only to group mutually exclusive option sets, never
   to record selection.) If the decision concludes without selecting any option
   or is called off, close it without a `selectedIn` edge.

## Mode Selection: Light vs. Full

Both modes use the exact same canonical graph model (`Event(eventKind="decision")`, draft/existing entity options via `consideredIn`, `statement` Points wired via `IMPL`/`NAND`, read-only `tortoise_rank_options`). Right-size the workflow depth to the question's complexity:

| Mode | When to use | Scope |
|---|---|---|
| **Light** | Moderate trade-offs (complexity `2.5–<3.2`) | Single pass: 2–3 options, 3–5 criteria/findings (search Tortoise first), skip the multi-cycle `research-domain` gap loop and nested relevance modulations, and run one `tortoise_rank_options` call. |
| **Full** | Complex, strategic, or high-stakes architecture trade-offs (complexity `>= 3.2`) | Pull existing org priorities/goals from Tortoise as criteria, run the `research-domain` UC2 gap loop (`tortoise_check_confidence(recall=True, mode="gaps", query=<decision label>)`, or pass `kind=<pointKind>` for a population scan), apply relevance modifiers/operator ratings, rank read-only with `tortoise_rank_options`, and surface open evidence gaps alongside the ranking. |

For **deep technical / architecture trade-offs**, pair `tortoise-decide` with empirical validation (benchmarks, evals, invariants) rather than asking the human owner to pick low-level technical options. Pause for a brief **Criteria Check** (confirming the criteria before wiring edges) only when the decision crosses multiple org priorities or Tortoise has low coverage of the domain.

## Revisiting or Updating a Prior Decision

Prior recorded decisions reflect the context they were made in; new decisions arrive with new context. Do not stay locked into stale conclusions or silently overwrite prior reasoning — build on top of the **WHY**:

1. Search Tortoise for the existing decision Event, follow its `consideredIn` / `selectedIn` option entities, and inspect the `statement` Points (`IMPL`/`NAND`) wired to those **options**, the relevance modifiers on those operators, and the `:Source` provenance via `extractedFrom` (the **WHY** behind the old choice).
2. Create the updated decision Event (keeping the prior decision Event concluded and its reasoning intact), link all candidate options (existing or new `draft` entities) to it via `consideredIn`, add the new context, evidence, or updated constraints as `statement` Points (with `credibility` and `extractedFrom`), and wire them to the **options** via `IMPL`/`NAND` (`tortoise_link_entities(..., operator=True)`) or `tortoise_adjust_relationship`.
3. Re-rank read-only with `tortoise_rank_options(decision=<new_decision_id>)`, close with the two calls (`tortoise_link_entities(relation="selectedIn", from_id=<winner_id>, to_id=<new_decision_id>)` and `tortoise_update_knowledge(id=<new_decision_id>, props={"endedAt": <iso_utc>})`), and record the prior decision Event ID in the new decision Event's notes/governing issue/session (optionally linking the two Events with a neutral `related` edge via `tortoise_link_entities(relation="related", from_id=<new_decision_id>, to_id=<prior_decision_id>)`; do not use `wasDerivedFrom` or `aboutEvent` between Events, and do not pass `nextEvent`, which is not in the live edge-predicate allow-list).
4. Escalate to the human owner only when the change lands in a guarded domain (UX, ontology, user-facing copy, adding/removing/renaming public MCP/SDK surfaces, P0 irreversible risk) or requires strategic re-weighting of company priorities.

## Execution (tool-based — MCP tools)

Use the live advertised Tortoise MCP tools (no local FalkorDB needed for hosted
tenants; self-hosted users with a local MCP server use the exact same names —
otherwise use `graph-scripts/decide.py` below):

**One create door, three layers** — `tortoise_create_entity(type=..., ...)`
creates the `:Event`, the `:Object` and the `:Point` alike.

1. **Create the decision Event** — `tortoise_create_entity(type="event", name=<decision_name>, props={"eventKind": "decision"})`
   (`startedAt` too if deliberation began earlier). One event per decision:
   reuse the one you have rather than filing a duplicate.
2. **Create or reference the options as ENTITIES** —
   `tortoise_create_entity(type="object", name=<option_name>, props={"objectKind": ..., "status": "draft"})`
   for candidates that do not exist yet; reuse existing entity ids as-is.
   Nothing here takes an `"option"` kind.
3. **Record the decision menu** — link each candidate option to the decision
   Event with `tortoise_link_entities(relation="consideredIn", from_id=<option_id>, to_id=<decision_id>)`
   (or group alternatives with `tortoise_choices`).
4. **Create decision-specific criteria and findings as `statement` Points** —
   `tortoise_create_entity(type="point", name=<claim_text>, props={"pointKind": "statement", "credibility": "high|medium|low"})`,
   deduped by content so a re-run converges. ⛔ **Do this only for gaps after
   Graph-First Criteria Discovery (step 2 above):** an applicable existing Goal,
   Rule, Standard, or Strategy is reused by id and wired directly (no shadow
   `statement` Point).
   ⚠️ **A `statement` gets NO system default — pass `credibility`.** Omitting
   `credibility` leaves an unsourced claim with no baseline, which EP refuses
   fail-closed. When you have an external or session `:Source`, register it
   with `tortoise_register_source(url=..., sourceKind=...)` and pass the ref as
   a props field in the create call above:
   `props={"pointKind": "statement", "credibility": <tier>, "extractedFrom": <source_url>}`.
   ⛔ `extractedFrom` is a props field, NOT a link relation —
   `tortoise_link_entities(relation="extractedFrom", ...)` is REFUSED
   (`Unknown predicate: extractedFrom`), so provenance arrives in the SAME
   write that creates the Point.
   ⛔ **One claim at a time is for claims you have already distilled.** When the
   evidence is a DOCUMENT the user handed you, do not transcribe it into Points
   by hand — `tortoise_ingest_knowledge(text=..., source_url=...)` files the
   Points AND their `extractedFrom` provenance in one call (step 2), and the
   result is ordinary claims this step then wires to the options.
5. **Wire criteria & findings → options** —
   `tortoise_link_entities(relation="IMPL"|"NAND", from_id=<claim_id>, target_ids=[<option_id>], operator=True, semantics="supports"|"refutes")`.
   ⛔ **These are NOT independent choices: the meaning FIXES the mechanism**
   (`SEMANTICS_MECHANISMS`: `supports`→`IMPL`, `refutes`→`NAND`), and it also fixes
   the DIRECTION. A cross-pairing such as `relation="NAND", semantics="supports"` is
   ACCEPTED and stored verbatim — only a `mechanism_mismatch` warning is raised — so
   the operator then propagates in the supports direction while carrying NAND as its
   mechanism, and every later reader (ranking, `tortoise_rank_options`, the
   structure audit) consumes a contradiction. Pass the pair that agrees; better,
   name only the meaning and let it resolve both.
6. **Modulate or rate operators** —
   - **Relevance modulation:**
     `tortoise_adjust_relationship(id=<operator_id>, reason=<reason_text>, magnitude="slight"|"moderate"|"strong"|"decisive", charge="decrease"|"increase", credibility="high|medium|low")`.
     Formula `w_eff = w * m` (neutral `1.0`), attenuated by the reason's own EP
     confidence:
     - `charge="decrease"`: `slight` ×0.80 · `moderate` ×0.625 · `strong` ×0.50 · `decisive` ×0.10
     - `charge="increase"`: `slight` ×1.25 · `moderate` ×1.60 · `strong` ×2.00 (`decisive` is refused on `increase`)
   - **Operator rating (SUPPORT):**
     `tortoise_adjust_relationship(id=<operator_id>, bias=..., precision=..., consistency=..., directness=...)`
     (all four required; bounded multiplier `0.5`–`2.0`, neutral `1.0`; `bias` is inverted).
7. **Rank read-only** — `tortoise_rank_options(decision=<decision_id>)` →
   returns `{decision_id, selected, options, menu, basis, boundary, scope, non_participating, unresolved}`
   with per-option `{option_id, rank, confidence, role, basis}` including `draft`
   options without mutating committed beliefs.
8. **Sanity-check structure** — `tortoise_graph_overview(section="structure_check")`
   before presenting (confirms no orphan operators and well-formed edges).
9. **Close the decision** — when the user chooses, link the winner(s) via
   `tortoise_link_entities(relation="selectedIn", from_id=<winner_id>, to_id=<decision_id>)`
   (never `tortoise_choices`, which records mutually exclusive sets rather than
   selection) and stamp `endedAt` via
   `tortoise_update_knowledge(id=<decision_id>, props={"endedAt": <iso_utc>})`.

### Output contract

```text
Decision: <name> (<decision_id>)
Options ranked by EP scenario confidence (read-only):
  1. <option_name> (<option_id>) — <confidence> (basis: <basis.kind>/<basis.node>) — top reasons: <edges>
  2. <option_name> (<option_id>) — <confidence> (basis: <basis.kind>/<basis.node>) — top reasons: <edges>
Relevance modulations applied: <n>
Selected: <selected option(s) | none | not concluded>
```

## Researching the decision (`research-domain`)

A decision is only as good as the evidence wired into it. When step 2 needs real
research rather than the user's own knowledge, let the research loop drive the
evidence set:

```text
research(broad) → mine → UC2 gaps → research(gaps) → mine → repeat
```

The control signal is
`tortoise_check_confidence(recall=True, mode="gaps", query=<decision label>)` —
the graph's UC2 query for claims that are **load-bearing but under-supported**
(`load / (1 + support)`, where load is outgoing IMPL + NAND and support is
incoming IMPL + `extractedFrom` Source edges). Each cycle sends the next research
round at exactly the options and criteria the graph cannot yet justify; the loop
stops on convergence or at the cycle budget (default 3). Two consequences for
this workflow:

- Run the loop **before** the "Modulate or rate operators" step hardens the
modulations. A criterion that is
  load-bearing and unsourced is precisely what a modulation pass otherwise
  papers over — the criterion stays TRUE and stops mattering, so the missing
  evidence never gets filed.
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

Both `graph-scripts/decide.py` and `tortoise decide` run **Graph-First Criteria
Discovery** automatically through `tortoise/decide_wiring.py`
(`discover_goal_criteria` + `wire_goal_criteria`): active Goal Cascades matching
the decision's context/title are surfaced, added as entity criteria (no shadow
Points), and wired to the options with idempotent `IMPL` operators
(`direction="->"`). Re-running is idempotent (`#6671`/`#9631`). A graph with no
matching goals abstains cleanly. For a hypothetical scenario, opt out with
`--no-org-criteria` (CLI) or `"include_org_criteria": false` in the input file
— the run then prints the explicit disclosure that org criteria were skipped.

## Anti-patterns (the corruption classes)

- ⛔ **Never write an `option` / `criterion` / `evidence` kind** into
  `pointKind`, `objectKind` or anywhere else. They are roles. Ask *what is this
  thing* (an entity that exists, or a claim about one), not *what is it to this
  decision*.
- ⛔ **Never attach criteria or findings to the decision event.** They attach to
  the options. The decision Event holds the menu (`consideredIn`), the selection
  (`selectedIn`), and its lifecycle (`startedAt`/`endedAt`).
- ⛔ **Never infer "selected" from a lifecycle word.** An option being `live`
  does not mean this decision chose it; an option rejected here can be `live`
  because it serves another purpose. Selection is recorded via `selectedIn`.
- ⛔ **Never deprecate an option because the decision rejected it.** Rejection is
  decision-scoped; the same thing can be rejected for one purpose and in use for
  another.
- ⛔ **Never pass a bare `aboutObject`/`context` as a point prop** — it's a
  node property, non-canonical + invisible to traversal. Wire edges explicitly
  (ID-based) with `tortoise_link_entities`.
- ⛔ **Never NAND an option/criterion for bad fit** — express fit on the
  operator with `tortoise_adjust_relationship` (truth vs relevance).
- ⛔ **Never let operator resolution fall back to stub nodes** — every edge
  source/target must be a real created id.
- ⛔ **Don't store decisions as first-class Points** — the decision dimension is
  the decision-as-Event timeline.
