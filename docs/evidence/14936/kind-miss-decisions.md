# Kind misfiles — one block per miss, for a ruling (#14936)

**Source:** the oracle run (`kind-oracle.json`) — the model classified the **source sentence itself**, with the
48-kind menu and every definition. A block whose gold kind is a declared
kind is a **taxonomy/judgement disagreement, not an extraction loss**; a block whose gold is `—` is
an UNRATED row — a recall question, listed here because it has no kind to rule on. 14 in-vocabulary misses, counted against the CURRENT vocabulary (78 claim kinds — the run was scored against the 48-kind menu it records, so this is not the run's own score). Counted apart from those, so every reason stays named: 0 out-of-vocabulary rows (no declared kind shares the gold's word — a vocabulary question, not a model one), 0 ambiguous rows (the gold word is declared on two kinds), and 11 unrated rows (no gold kind at all, `—` — a recall question).

**On the similarity numbers:** a kind definition is ONE line, so the values are NOT
comparable across blocks or against a cut-off — read the RANKING inside one block,
where the top entry is the nearest rival in the vocabulary the set was ranked over.

**Definitions and confusion sets are resolved against the CURRENT vocabulary (78 claim kinds); this run was scored against the 48-kind menu it records.** A kind retired since then names its declared successor (the old spelling stays readable through `LEGACY_KIND_ALIASES`), and a spelling no kind ever declared says that instead — neither borrows a definition from a different kind.

**A block may name a kind a BARE recorded spelling stood for**: the pre-#15897 instrument recorded only the bare word. Where today's vocabulary declares that word on two kinds AND a rebuild of that instrument's menu (`pack_kinds` + `points`) singles one out, the block names that key. That rebuild is consulted only because its SIZE equals the menu size the run RECORDS — not because it reproduces the run's own key set, which has moved since — so such a line is a reading of the recording, not a resolution the run made. Where the rebuild holds both spellings, the block reports the ambiguity; where the rebuild is not consulted at all (a run whose recorded menu size does not match it), the block falls back to today's vocabulary alone and reports whatever that says — an ambiguity, an out-of-vocabulary note, or a kind that word uniquely names.

**How to rule:** for each block, say *gold right* / *model right* / *both defensible* / *neither — the concept is
missing*. A run of "both defensible" on the same pair is a **merge or disambiguate** signal.

---

## missed 1 — row 1 (lane A)

- **raw data** — The bridge is split three ways: SlackRouter (@mention routing and channel posting), HealthMonitor (process health, sole writer of session state) and Coordinator (reads GitHub and `/status`, escalates, never spawns).
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:incident` (sim 0.05) — A production problem — service deviates from its SLO/standard (problem family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 2 — row 2 (lane A)

- **raw data** — The Coordinator never spawns an agent; it posts a Slack message and each agent's own trigger spawns it on the @mention, which is what keeps every non-coordinator agent trigger-based.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:incident` (sim 0.05) — A production problem — service deviates from its SLO/standard (problem family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 3 — row 13 (lane A)

- **raw data** — Coordinator state lives in one JSON file written atomically (temp file → rename) by the coordinator alone, and agents never write to it.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:incident` (sim 0.05) — A production problem — service deviates from its SLO/standard (problem family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 4 — row 14 (lane A)

- **raw data** — Failures are isolated per service: with GitHub down the Slack checks still run; with `/status` down stuck detection and reassignment are skipped entirely while agents keep working.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:incident` (sim 0.05) — A production problem — service deviates from its SLO/standard (problem family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 5 — row 15 (lane A)

- **raw data** — Routing is rule-based rather than LLM-based, chosen for determinism and to avoid the coordination-failure category.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `core:decision`
  - *definition:* A commitment event — a choice made with reasons that resolves confidence
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `venture:actionItemCompleted` (sim 0.10) — The dated completion of an action item. An Event: it records when the commitment closed and carries no state. The action item Object holds open / in-progress / done.
  - `venture:actionItem` (sim 0.09) — An owned, dated commitment produced by a meeting or a review — the "next steps" list. Lifecycle: open → in-progress → done. Completion is recorded as the dated `actionItemCompleted` event.
  - `core:review` (sim 0.08) — A review event — a review of work, code, plan, or content
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 6 — row 16 (lane A)

- **raw data** — Go/no-go after Phase 1 requires throughput ≥ baseline and drop rate ≤ 50 % of baseline, and BOTH must fail to pause.
- **classified as** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **gold set proposed** — `core:target`
  - *definition:* A target state (commitment-state family)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:strategy` (sim 0.60) — A strategy state (commitment-state family)
  - `core:plan` (sim 0.60) — A plan state (commitment-state family)
  - `core:goal` (sim 0.60) — A goal state (commitment-state family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 7 — row 18 (lane B)

- **raw data** — Roles are templates rather than named agents: one CMO template is instantiated per team and only team config (channel, project, humans) differs.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:incident` (sim 0.05) — A production problem — service deviates from its SLO/standard (problem family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 8 — row 23 (lane B)

- **raw data** — GitHub Projects v2 custom fields must be pre-created in the UI because the API cannot create them.
- **classified as** — `dev:technicalDebt`
  - *definition:* A known shortcut that costs future velocity (register item with cost-of-delay framing: velocity tax, incident risk, owner)
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:risk` (sim 0.06) — An identified hazard, before it becomes an incident.
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 9 — row 24 (lane B)

- **raw data** — Health checks poll the agent PID with `kill(pid, 0)` every 5 s, and three consecutive failures mark the agent crashed.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:incident` (sim 0.05) — A production problem — service deviates from its SLO/standard (problem family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 10 — row 25 (lane B)

- **raw data** — Localhost-only auth is a Phase-1 decision justified by same-host deployment adding no new attack surface.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `core:decision`
  - *definition:* A commitment event — a choice made with reasons that resolves confidence
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `venture:actionItemCompleted` (sim 0.10) — The dated completion of an action item. An Event: it records when the commitment closed and carries no state. The action item Object holds open / in-progress / done.
  - `venture:actionItem` (sim 0.09) — An owned, dated commitment produced by a meeting or a review — the "next steps" list. Lifecycle: open → in-progress → done. Completion is recorded as the dated `actionItemCompleted` event.
  - `core:review` (sim 0.08) — A review event — a review of work, code, plan, or content
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 11 — row 30 (lane C)

- **raw data** — `domains: []` and `trigger_on: null` encode that the coordinator is domain-agnostic and not mention-triggered.
- **classified as** — `statement`
  - *definition:* A rationale — a justification, or an argument for or against, another entity (including Points); or bearing on the relevance between entities via the operator (a mitigation or a relevance boost)
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:organization` (sim 0.05) — An organization — a company, agency, or other collective entity
  - `core:legalPerson` (sim 0.05) — A legal person — an entity with legal standing (company, foundation, org)
  - `core:Problem` (sim 0.05) — A deviation between actual and desired state — problem-family parent (2026-08-31)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 12 — row 31 (lane C)

- **raw data** — The plan extends the canonical subjects schema with coordinator-specific fields additively, so the existing fields still conform.
- **classified as** — `architectureDoc`
  - *definition:* *(a DOCUMENT kind — `dev:architectureDoc` labels a whole `:Source`, so #14936's ruling keeps it out of the claim menu. Not a vocabulary gap.)*
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - *(neither side resolves to a declared claim kind, so there is no vocabulary overlap to rank — see the notes above for why.)*
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 13 — row 32 (lane C)

- **raw data** — A Kanban card's Role and Domain are derived from the assignee's `github_login` through a four-step chain (webhook → subjects YAML match → role slug → display name), with an unmatched login leaving the field unset.
- **classified as** — `product-strategy:workflow`
  - *definition:* A reusable procedural sequence (core kind; chain step 4)
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:workflow` (sim 0.43) — A reusable procedural sequence
  - `core:other` (sim 0.09) — No fitting kind - the explicit uncertain bucket
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 14 — row 33 (lane C)

- **raw data** — A roster of seven personas (one human overseer, one coordinator, five trigger-based agent templates).
- **classified as** — `statement`
  - *definition:* A rationale — a justification, or an argument for or against, another entity (including Points); or bearing on the relevance between entities via the operator (a mitigation or a relevance boost)
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:organization` (sim 0.05) — An organization — a company, agency, or other collective entity
  - `core:legalPerson` (sim 0.05) — A legal person — an entity with legal standing (company, foundation, org)
  - `core:Problem` (sim 0.05) — A deviation between actual and desired state — problem-family parent (2026-08-31)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 15 — row 34 (lane C)

- **raw data** — "Substep 3 (Prototype) skipped — no GUI."
- **classified as** — `statement`
  - *definition:* A rationale — a justification, or an argument for or against, another entity (including Points); or bearing on the relevance between entities via the operator (a mitigation or a relevance boost)
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:organization` (sim 0.05) — An organization — a company, agency, or other collective entity
  - `core:legalPerson` (sim 0.05) — A legal person — an entity with legal standing (company, foundation, org)
  - `core:Problem` (sim 0.05) — A deviation between actual and desired state — problem-family parent (2026-08-31)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 16 — row 36 (lane C)

- **raw data** — Activity detection is engineered to stay under 5 API calls per cycle regardless of issue count, by a bulk GitHub `since` query plus one Slack `conversations.history` call per team instead of 3×N calls.
- **classified as** — `architectureDoc`
  - *definition:* *(a DOCUMENT kind — `dev:architectureDoc` labels a whole `:Source`, so #14936's ruling keeps it out of the claim menu. Not a vocabulary gap.)*
- **gold set proposed** — `core:target`
  - *definition:* A target state (commitment-state family)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:strategy` (sim 0.60) — A strategy state (commitment-state family)
  - `core:plan` (sim 0.60) — A plan state (commitment-state family)
  - `core:goal` (sim 0.60) — A goal state (commitment-state family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 17 — row 37 (lane C)

- **raw data** — Gate detection is coordinator-cycle emoji-reaction scanning rather than a Slack Events subscription, chosen to avoid subscription complexity in Phase 1.
- **classified as** — `architectureDoc`
  - *definition:* *(a DOCUMENT kind — `dev:architectureDoc` labels a whole `:Source`, so #14936's ruling keeps it out of the claim menu. Not a vocabulary gap.)*
- **gold set proposed** — `core:decision`
  - *definition:* A commitment event — a choice made with reasons that resolves confidence
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `venture:actionItemCompleted` (sim 0.10) — The dated completion of an action item. An Event: it records when the commitment closed and carries no state. The action item Object holds open / in-progress / done.
  - `venture:actionItem` (sim 0.09) — An owned, dated commitment produced by a meeting or a review — the "next steps" list. Lifecycle: open → in-progress → done. Completion is recorded as the dated `actionItemCompleted` event.
  - `core:review` (sim 0.08) — A review event — a review of work, code, plan, or content
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 18 — row 38 (lane C)

- **raw data** — Agent state has one home — the bridge `/status` — and the coordinator's state file is a persistence layer, not a copy of agent state.
- **classified as** — `architectureDoc`
  - *definition:* *(a DOCUMENT kind — `dev:architectureDoc` labels a whole `:Source`, so #14936's ruling keeps it out of the claim menu. Not a vocabulary gap.)*
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:standard` (sim 0.07) — A standard, spec, or canonical reference
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:incident` (sim 0.05) — A production problem — service deviates from its SLO/standard (problem family)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 19 — row 39 (lane D)

- **raw data** — Kanban population debounces 5 s and batches into one GraphQL mutation capped at 50 items.
- **classified as** — `architectureDoc`
  - *definition:* *(a DOCUMENT kind — `dev:architectureDoc` labels a whole `:Source`, so #14936's ruling keeps it out of the claim menu. Not a vocabulary gap.)*
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - *(neither side resolves to a declared claim kind, so there is no vocabulary overlap to rank — see the notes above for why.)*
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 20 — row 40 (lane D)

- **raw data** — The work decomposition is 15 issues across 4 phases in 6 parallel groups, and the plan declares itself MECE CLEAN.
- **classified as** — `dev:epic`
  - *definition:* A large body of work decomposed into issues
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:WorkItem` (sim 0.14) — A unit of work
  - `dev:issue` (sim 0.11) — A tracked unit of work (≡ pm:issue)
  - `pm:sprint` (sim 0.09) — A time-boxed work period in which cards are committed
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 21 — row 41 (lane D)

- **raw data** — The epistemic-team is not yet registered in `ONTOLOGY.md` §1.1, so team registration is filed as a dependency pre-check before Phase 3.
- **classified as** — `issue`
  - *definition:* *(ambiguous — two or more declared kinds share this word)*
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - *(neither side resolves to a declared claim kind, so there is no vocabulary overlap to rank — see the notes above for why.)*
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 22 — row 42 (lane D)

- **raw data** — The complexity ratings line: "Architecture: Very High · Ontology: Medium · UX: Low · Accessibility: Low".
- **classified as** — `statement`
  - *definition:* A rationale — a justification, or an argument for or against, another entity (including Points); or bearing on the relevance between entities via the operator (a mitigation or a relevance boost)
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:organization` (sim 0.05) — An organization — a company, agency, or other collective entity
  - `core:legalPerson` (sim 0.05) — A legal person — an entity with legal standing (company, foundation, org)
  - `core:Problem` (sim 0.05) — A deviation between actual and desired state — problem-family parent (2026-08-31)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 23 — row 43 (lane E)

- **raw data** — The detailed E2E suite is 25 tests, 16 fleshed out and 9 summarised.
- **classified as** — `statement`
  - *definition:* A rationale — a justification, or an argument for or against, another entity (including Points); or bearing on the relevance between entities via the operator (a mitigation or a relevance boost)
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:organization` (sim 0.05) — An organization — a company, agency, or other collective entity
  - `core:legalPerson` (sim 0.05) — A legal person — an entity with legal standing (company, foundation, org)
  - `core:Problem` (sim 0.05) — A deviation between actual and desired state — problem-family parent (2026-08-31)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 24 — row 44 (lane E)

- **raw data** — The component topology drawn as an ASCII box diagram.
- **classified as** — `architecture`
  - *definition:* *(RETIRED since this run — its declared successor is `product-strategy:component`. The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a roster change, not an invented kind.)*
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - *(neither side resolves to a declared claim kind, so there is no vocabulary overlap to rank — see the notes above for why.)*
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 25 — row 45 (lane E)

- **raw data** — The status header ("Status: Planning (Substep 4: Data Model) · Align ✅ → Research ✅ → Scope ✅ → Plan (in progress)").
- **classified as** — `statement`
  - *definition:* A rationale — a justification, or an argument for or against, another entity (including Points); or bearing on the relevance between entities via the operator (a mitigation or a relevance boost)
- **gold set proposed** — `—`
  - *definition:* *(no gold kind — an unrated row, a recall question)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `core:organization` (sim 0.05) — An organization — a company, agency, or other collective entity
  - `core:legalPerson` (sim 0.05) — A legal person — an entity with legal standing (company, foundation, org)
  - `core:Problem` (sim 0.05) — A deviation between actual and desired state — problem-family parent (2026-08-31)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*
