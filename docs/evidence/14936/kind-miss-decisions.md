# Kind misfiles — one block per miss, for a ruling (#14936)

**Source:** the oracle run (`kind-oracle.json`) — the model classified the **source sentence itself**, with the
full 48-kind menu and every definition, so each block below is a **taxonomy/judgement disagreement, not an
extraction loss.** 25 misses with a gold kind (rows whose gold kind is `—` are excluded: they are a
recall question, not a kind question).

**On the similarity numbers:** they are low in absolute terms because a kind definition is one line — read the ORDER, not the value. A rival at 0.09 out of a 48-kind menu is the near one.

**How to rule:** for each block, say *gold right* / *model right* / *both defensible* / *neither — the concept is
missing*. A run of "both defensible" on the same pair is a **merge or disambiguate** signal.

---

## missed 1 — row 1 (lane A)

- **raw data** — The bridge is split three ways: SlackRouter (@mention routing and channel posting), HealthMonitor (process health, sole writer of session state) and Coordinator (reads GitHub and `/status`, escalates, never spawns).
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 2 — row 2 (lane A)

- **raw data** — The Coordinator never spawns an agent; it posts a Slack message and each agent's own trigger spawns it on the @mention, which is what keeps every non-coordinator agent trigger-based.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 3 — row 13 (lane A)

- **raw data** — Coordinator state lives in one JSON file written atomically (temp file → rename) by the coordinator alone, and agents never write to it.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 4 — row 14 (lane A)

- **raw data** — Failures are isolated per service: with GitHub down the Slack checks still run; with `/status` down stuck detection and reassignment are skipped entirely while agents keep working.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 5 — row 15 (lane A)

- **raw data** — Routing is rule-based rather than LLM-based, chosen for determinism and to avoid the coordination-failure category.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `decision`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `venture:tranche` (sim 0.00) — A scheduled parcel of the funds committed by a funding agreement — the release of each parcel is conditional. The tranche is the state carrier: it holds the current release position. Lifecycle: pending → conditions-met → released (a denial is recorded as a terminal non-release). The actual movement of money is the `disbursement` event, never a property of this Object.
  - `venture:program` (sim 0.00) — A multi-milestone initiative under an investment that produces deliverables — an R&D programme, product line, platform or brand. Lifecycle: proposed → prioritized → active → paused / deprioritized.
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 6 — row 16 (lane A)

- **raw data** — Go/no-go after Phase 1 requires throughput ≥ baseline and drop rate ≤ 50 % of baseline, and BOTH must fail to pause.
- **classified as** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **gold set proposed** — `target`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
  - `statement` (sim 0.06) — A durable belief, claim, or proposition — the extraction write kind
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 7 — row 18 (lane B)

- **raw data** — Roles are templates rather than named agents: one CMO template is instantiated per team and only team config (channel, project, humans) differs.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 8 — row 23 (lane B)

- **raw data** — GitHub Projects v2 custom fields must be pre-created in the UI because the API cannot create them.
- **classified as** — `dev:technicalDebt`
  - *definition:* A known shortcut that costs future velocity (register item with cost-of-delay framing: velocity tax, incident risk, owner)
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
  - `statement` (sim 0.06) — A durable belief, claim, or proposition — the extraction write kind
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 9 — row 24 (lane B)

- **raw data** — Health checks poll the agent PID with `kill(pid, 0)` every 5 s, and three consecutive failures mark the agent crashed.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
  - `dev:runbook` (sim 0.06) — Operational instructions for responding to incidents or running a service
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 10 — row 25 (lane B)

- **raw data** — Localhost-only auth is a Phase-1 decision justified by same-host deployment adding no new attack surface.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `decision`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `venture:tranche` (sim 0.00) — A scheduled parcel of the funds committed by a funding agreement — the release of each parcel is conditional. The tranche is the state carrier: it holds the current release position. Lifecycle: pending → conditions-met → released (a denial is recorded as a terminal non-release). The actual movement of money is the `disbursement` event, never a property of this Object.
  - `venture:program` (sim 0.00) — A multi-milestone initiative under an investment that produces deliverables — an R&D programme, product line, platform or brand. Lifecycle: proposed → prioritized → active → paused / deprioritized.
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 11 — row 30 (lane C)

- **raw data** — `domains: []` and `trigger_on: null` encode that the coordinator is domain-agnostic and not mention-triggered.
- **classified as** — `statement`
  - *definition:* A durable belief, claim, or proposition — the extraction write kind
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
  - `dev:risk` (sim 0.08) — A claim that a problem may occur — the potential form of the problem family
  - `dev:architectureDoc` (sim 0.08) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 12 — row 31 (lane C)

- **raw data** — The plan extends the canonical subjects schema with coordinator-specific fields additively, so the existing fields still conform.
- **classified as** — `dev:architectureDoc`
  - *definition:* Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:architecture` (sim 0.09) — The design and structural decisions for how a solution is built
  - `statement` (sim 0.08) — A durable belief, claim, or proposition — the extraction write kind
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 13 — row 32 (lane C)

- **raw data** — A Kanban card's Role and Domain are derived from the assignee's `github_login` through a four-step chain (webhook → subjects YAML match → role slug → display name), with an unmatched login leaving the field unset.
- **classified as** — `product-strategy:workflow`
  - *definition:* A reusable procedural sequence (core kind; chain step 4)
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `statement` (sim 0.08) — A durable belief, claim, or proposition — the extraction write kind
  - `dev:architectureDoc` (sim 0.08) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `pm:card` (sim 0.06) — A generic work unit on a board (supertype of issue)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 14 — row 33 (lane C)

- **raw data** — A roster of seven personas (one human overseer, one coordinator, five trigger-based agent templates).
- **classified as** — `statement`
  - *definition:* A durable belief, claim, or proposition — the extraction write kind
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
  - `dev:risk` (sim 0.08) — A claim that a problem may occur — the potential form of the problem family
  - `dev:architectureDoc` (sim 0.08) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 15 — row 34 (lane C)

- **raw data** — "Substep 3 (Prototype) skipped — no GUI."
- **classified as** — `statement`
  - *definition:* A durable belief, claim, or proposition — the extraction write kind
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
  - `dev:risk` (sim 0.08) — A claim that a problem may occur — the potential form of the problem family
  - `dev:architectureDoc` (sim 0.08) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 16 — row 36 (lane C)

- **raw data** — Activity detection is engineered to stay under 5 API calls per cycle regardless of issue count, by a bulk GitHub `since` query plus one Slack `conversations.history` call per team instead of 3×N calls.
- **classified as** — `dev:architectureDoc`
  - *definition:* Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **gold set proposed** — `target`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:architecture` (sim 0.09) — The design and structural decisions for how a solution is built
  - `statement` (sim 0.08) — A durable belief, claim, or proposition — the extraction write kind
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 17 — row 37 (lane C)

- **raw data** — Gate detection is coordinator-cycle emoji-reaction scanning rather than a Slack Events subscription, chosen to avoid subscription complexity in Phase 1.
- **classified as** — `dev:architectureDoc`
  - *definition:* Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **gold set proposed** — `decision`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:architecture` (sim 0.09) — The design and structural decisions for how a solution is built
  - `statement` (sim 0.08) — A durable belief, claim, or proposition — the extraction write kind
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 18 — row 38 (lane C)

- **raw data** — Agent state has one home — the bridge `/status` — and the coordinator's state file is a persistence layer, not a copy of agent state.
- **classified as** — `dev:architectureDoc`
  - *definition:* Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **gold set proposed** — `agent-ops:rule`
  - *definition:* An operational rule — a durable directive governing agent behavior (confusable with a generic standard; a rule carries the why)
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:architecture` (sim 0.09) — The design and structural decisions for how a solution is built
  - `statement` (sim 0.08) — A durable belief, claim, or proposition — the extraction write kind
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 19 — row 39 (lane D)

- **raw data** — Kanban population debounces 5 s and batches into one GraphQL mutation capped at 50 items.
- **classified as** — `dev:architectureDoc`
  - *definition:* Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:architecture` (sim 0.09) — The design and structural decisions for how a solution is built
  - `statement` (sim 0.08) — A durable belief, claim, or proposition — the extraction write kind
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 20 — row 40 (lane D)

- **raw data** — The work decomposition is 15 issues across 4 phases in 6 parallel groups, and the plan declares itself MECE CLEAN.
- **classified as** — `dev:epic`
  - *definition:* A large body of work decomposed into issues
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:issue` (sim 0.11) — A tracked unit of work (≡ pm:issue)
  - `pm:sprint` (sim 0.09) — A time-boxed work period in which cards are committed
  - `pm:card` (sim 0.09) — A generic work unit on a board (supertype of issue)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 21 — row 41 (lane D)

- **raw data** — The epistemic-team is not yet registered in `ONTOLOGY.md` §1.1, so team registration is filed as a dependency pre-check before Phase 3.
- **classified as** — `dev:issue`
  - *definition:* A tracked unit of work (≡ pm:issue)
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `pm:card` (sim 0.43) — A generic work unit on a board (supertype of issue)
  - `pm:issue` (sim 0.30) — A tracked work item (GitHub Issue, Linear issue, Asana task) — ≡ dev:issue
  - `pm:sprint` (sim 0.11) — A time-boxed work period in which cards are committed
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 22 — row 42 (lane D)

- **raw data** — The complexity ratings line: "Architecture: Very High · Ontology: Medium · UX: Low · Accessibility: Low".
- **classified as** — `statement`
  - *definition:* A durable belief, claim, or proposition — the extraction write kind
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
  - `dev:risk` (sim 0.08) — A claim that a problem may occur — the potential form of the problem family
  - `dev:architectureDoc` (sim 0.08) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 23 — row 43 (lane E)

- **raw data** — The detailed E2E suite is 25 tests, 16 fleshed out and 9 summarised.
- **classified as** — `statement`
  - *definition:* A durable belief, claim, or proposition — the extraction write kind
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
  - `dev:risk` (sim 0.08) — A claim that a problem may occur — the potential form of the problem family
  - `dev:architectureDoc` (sim 0.08) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 24 — row 44 (lane E)

- **raw data** — The component topology drawn as an ASCII box diagram.
- **classified as** — `product-strategy:architecture`
  - *definition:* The design and structural decisions for how a solution is built
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `dev:architectureDoc` (sim 0.09) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
  - `venture:tranche` (sim 0.00) — A scheduled parcel of the funds committed by a funding agreement — the release of each parcel is conditional. The tranche is the state carrier: it holds the current release position. Lifecycle: pending → conditions-met → released (a denial is recorded as a terminal non-release). The actual movement of money is the `disbursement` event, never a property of this Object.
  - `venture:program` (sim 0.00) — A multi-milestone initiative under an investment that produces deliverables — an R&D programme, product line, platform or brand. Lifecycle: proposed → prioritized → active → paused / deprioritized.
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

## missed 25 — row 45 (lane E)

- **raw data** — The status header ("Status: Planning (Substep 4: Data Model) · Align ✅ → Research ✅ → Scope ✅ → Plan (in progress)").
- **classified as** — `statement`
  - *definition:* A durable belief, claim, or proposition — the extraction write kind
- **gold set proposed** — `—`
  - *definition:* *(no declaration found)*
- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):
  - `product-strategy:workflow` (sim 0.08) — A reusable procedural sequence (core kind; chain step 4)
  - `dev:risk` (sim 0.08) — A claim that a problem may occur — the potential form of the problem family
  - `dev:architectureDoc` (sim 0.08) — Documentation of architecture decisions (link: the architecture artifact kind is product-strategy:architecture)
- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on this pair, or stay empty if it turns out not to earn its place)*

---

