---
title: "Epic #14934 — Scope proposal (3 options, recommendation, owner decisions)"
type: scoping
issue: "#14934"
date: 2026-12-01
status: proposed
doc_status: draft
domain: data
subjects.team: epistemic-team
created: 2026-12-01
aboutObjects: ["epic:#14934", "repo:daniel-ospina/tortoise"]
stage: "epic-workflow — Scope gate (HUMAN APPROVAL REQUIRED; nothing proceeds to Plan until approved)"
---

# Scope proposal — Epic #14934

**⚠️ This is a PROPOSAL, not an approved scope.** The Align verdict was **PROCEED — narrowed** (see
[`RESEARCH-AND-ALIGN.md`](./RESEARCH-AND-ALIGN.md) §1.6). Nothing here is built, no child issue exists, and
Plan does not start until you approve.

**Read this first if you read nothing else:** §1 (what the research changed), then §5 (the decisions).

---

## 1. What the research changed about the epic — in seven lines

1. **Your recollection about supermemory is confirmed.** SDKs and plugins are MIT; the **connector runtime,
   the OAuth flows and the hosted control plane are proprietary**. The industry pattern is "open the thin
   layer, own the thick one".
2. **The mirror-vs-index question is not "mirror or don't".** The field converges on **hybrid**: mirror the
   claims for retrieval, but read through to the system of record for anything mutable or access-controlled
   — *until you also mirror the permissions*. Your earlier research is right about **how to answer** and
   silent about **what to trust**, which is where the expensive failures live.
3. **The meeting-recorder unknown is much smaller than we thought — on one half.** Granola and Fireflies **both**
   expose verbatim **transcripts with timestamps** via API, so we are not limited to AI summaries. ⚠️ **Named
   speakers are a different matter:** Granola attributes them by participant name only *when the meeting app
   supplies participants*, and otherwise returns `"Me"/"Them"` or anonymous `"Speaker A"` (documented for
   phone/watch, ⚠️ single-source). *That* half — whose claim is it? — stays a live risk (**A1b**), and it is
   what D5 asks you about.
4. **But two new risks replaced it** — and neither is on the epic's list of six questions:
   our extractor **throws away timestamps and has no title/source field**, reconstructing provenance by
   quote-matching (which the one measured run shows failing); and **anonymous speaker labels** (`"Speaker
   A"` on phone/watch recordings) make some claims unattributable to a person.
5. **Attio already models what you described.** It has `Meetings` and **`Call recordings` carrying transcript
   *and* speaker data**, linked to meetings, plus `Notes` with a single parent record, `People`, `Companies`,
   and webhooks. So *"Attio is the system of record for the raw recording, Tortoise for the derived beliefs"*
   is **already expressible** — one connector can reach the same raw material as two.
6. ⛔ **Your input changed the shape of the epic — and this may be the highest-leverage item here.** You said
   X/LinkedIn could be **fed by an agent like DMeer** rather than by Tortoise. That dissolves the API-access
   ground for *not* doing them, and it generalises: **a meeting recorder and a forwarded email are the same
   class** — a conversation captured outside Tortoise by something that already has access. So the epic may not
   be *"seven connectors"* at all; it may be **one door + CRM connectors** (see **D8**). I have **not** decided
   that for you, because it presumes DMeer keeps existing and it moves work out of Tortoise.
7. **The eval instrument does not exist, and the field's benchmarks would not measure what you asked for.**
   LoCoMo / LongMemEval / MemoryAgentBench score **retrieval and answer quality**; **none** measures whether
   the graph is *connected*. The metrics that answer your question come from a different literature
   (orphan rate, cross-source linkage, entity-resolution quality). Nothing in this repo measures it either.
   **So the instrument is buildable, nameable, and missing — which is why it goes first.** (§4)

**And the uncomfortable one:** the only end-to-end extraction run ever measured here (5 synthetic
transcripts, one small business) found that a **deliberately planted cross-document contradiction was not
surfaced** (`supersessions: 0`; the NAND was held at an identity gate with no hold store), that retrieval
**returns the refuted claim as the best answer**, and that raw conversational turns **rank as knowledge**.
Five synthetic documents is the easiest corpus we will ever have. That is the reason this proposal puts the
eval before the connectors — not because the epic is wrong, but because **a connector feed is worthless if
the graph cannot resolve a disagreement, and disagreement between sources is the entire product thesis.**

---

## 2. The candidate scopes (three primary + one variant the owner may prefer)

### Option A — **"One vertical slice, instrument first"** ✅ *recommended*

**What ships (in this order, each a hard stop):**

1. **The connectedness instrument** (§4) — a harness that takes an extraction run and reports linkage rate,
   orphan rate, entity-resolution rate, contradiction-surfaced rate, provenance-anchor rate, and answer
   integrity. Runs against the existing evidence-bundle corpus so its verdicts are anchored to numbers we
   already have.
2. **One real meeting, measured end to end** through the existing extractor — token cost, chunk count, and
   **the subset of §4's metrics this door can actually carry**: a **step-2 variant of the provenance anchor**
   — *verbatim span only, no timestamp and no speaker*, because **step 3 is the step that adds those** and
   today's door (`extract_session_v2(model, conversation, *, …, session_date, …)`) has neither — plus
   **within-source orphan rate**, **per-meeting cost**, and **entity-extraction precision against a hand-pulled
   CRM roster** — *of the persons and companies the meeting names, the fraction that appear as `:Subject` /
   `:Object` at all* (an export, not a connector, so it is measurable before step 4). ⚠️ **Note what this is
   not:** it is **not** §4's `entity-resolution rate`, which asks whether a mention *resolves to an existing*
   `:Subject` and therefore reads `UNMEASURED` before step 4 exists. An earlier draft wrote "claim quality
   judged against a roster", which named no metric and no threshold — corrected.
   ⛔ **Corrected at review:** an earlier draft called this gate *"if it scores badly on connectedness, nothing
   else is worth building"* — but **connectedness is defined as cross-source** (§4: linkage rate counts edges
   to a claim from a *different* source; contradiction-surfaced rate needs planted contradictions; entity
   resolution needs the CRM roster). With one meeting and no connector yet, those three read **`UNMEASURED`**,
   not `0` — and that is the document's own rule. Worse, the structural drop arm **guarantees** cross-capture
   edges are dropped, so a cross-source score of `0` here would say nothing about conversation data.
   **So the cross-source gate moves to after step 4**, where it can actually be computed — **and so does the
   full `provenance-anchor rate` (span + timestamp + speaker)**, which is zero by construction until step 3
   lands. ⚠️ An earlier draft put the full anchor metric in the step-2 gate; it would have fired deterministically
   on the unfixed door and said nothing about the data. **Step 2 measures the span-only variant and labels it as
   such.**
   **This gate's job is narrower and still decisive:** does a real meeting produce anchored, non-orphaned,
   affordable claims at all — and how many tokens does it cost?
3. **The extractor door fix**: carry the recorder's **timestamps, speaker identity and a source title/URI**
   through `extract_session_v2` instead of reconstructing them by quote matching; **and guarantee one meeting =
   one `:Source` by STITCHING chunk-captures at the ingest door — NOT by raising `MAX_SESSION_TURNS`.** ⛔ That
   cap is a **recorded security control** (`docs/plans/2026-08-07-329-security-hardening.md`: *"Turn cap ≤
   MAX_SESSION_TURNS per request → 400 (checked FIRST)"*; `tortoise/quota.py:97`) and its refusal path is a
   **#2335 demand indicator**, so **raising it is an owner question, not a step in this epic** (research doc §6).
   Keep the **`sources-per-meeting == 1` assertion** before any linkage verdict — a split meeting corrupts the
   rubric both ways (research doc §4.3). Reuses the existing
   `:Source` path (`sourceKind: agentSession` today) — **no new kind on the kind axis** (recorded decision
   #5013/§4.4).
4. **ONE connector path to ONE CRM (Attio)**: `People`, `Companies`, `Notes`, `Meetings`, `Call recordings`
   — read-only, with the **single-connector** contract pieces that do not exist today: cursor/watermark,
   backoff+retry, tombstone handling, an explicit ACL answer, and a **stated** decision that a read-only Attio
   token needs no auth-refresh. ⚠️ **What is NOT in this step and must not be priced into it:** the **shared base
   class / Protocol across connectors** — that is what the epic defers, and it is what makes connector #2 cheap
   and connector #1 expensive. Step 4 is expensive because of the pieces above, not because it generalises.
5. **The pack question answered by modelling one real meeting** against `packs/marketing` and against a
   throwaway draft pack — then decide, with evidence, extend-vs-new (§5, D6).
6. **The profit test, so §1.5's hypothesis is falsified rather than asserted** — one design-partner account
   answers **five questions about its own business** through Tortoise with **no repo connected**, and the
   person who asked them judges whether the answers were useful. **Pass/fail recorded.** This step exists
   because the Align gate's profit chain otherwise rests on a sentence nothing in the plan tests; it is not
   droppable at Decompose. ⛔ **Dependency A8 (UNVERIFIED):** it needs an account that will answer and a person
   who will judge. **Fallback:** the owner's own founder-shaped Attio workspace — the exact shape the hypothesis
   names, so the test can run at n=1 on this box.

**What it defers:** **LinkedIn, X and WhatsApp** — with a **named path** (agent-side capture, e.g. DMeer → an
agent-captured ingest door; see D8), not eliminated · **Granola direct (the recorder connector you specifically
asked for)** — deliberately,
because Attio already stores the meeting transcript and speaker data, so a Granola→Attio→Tortoise path needs
one connector instead of two (**conditional on assumption A7**: nothing yet verifies that your Granola→Attio
flow actually populates Attio's `Call recordings`; verify before step 2) · HubSpot, Gmail, Fireflies · the
multi-source connector contract · the
ontology pack *build* (it decides the shape, it does not build the pack) · the licensing rollout (it records
the decision, it does not restructure the repo) · any surface change (D3).

⛔ **If A7 fails, this option has a declared fallback — and it belongs here, not only in A-minus:** a **direct
Granola transcript export**, plus a hand-built roster. No Attio, no connector. Steps 2, 5 and 6 are all still
runnable on that path; only step 4 (the CRM connector) loses its input, and in that case the epic reports that
A7 failed rather than silently substituting. **Write the fallback into the step-2 brief.**

**What it does NOT contain — stated so nobody assumes otherwise:** **the agent-captured ingest door** (D8 — it is
*deferred with a path*, not built here); and a **fix** for the connectedness defect.

⛔ **What a `D8 = (b)` answer concretely changes — so the answer has somewhere to land:** the one-day
`/v1/sessions` provenance check runs **before Plan**, and the **door becomes child issue #1** (a schema +
contract job, not a new pipeline) with step 4's Attio connector second. A `D8 = (a)` answer leaves Option A
exactly as written and files the door as a **named separate lane**, the way D9(a) files the repair. **An answer
to D8 that changed no step would be a decision that did not happen** — which is why this sentence exists.
#14592's G1 has two arms (research doc §1.2a): a missing hold store (fixable) and a **same-capture resolution
limitation that a cross-source edge can never satisfy** (structural). This option *measures* both and repairs
neither. **The epic must name who owns the repair before Decompose**, or it is measuring a defect nobody is
scheduled to fix. If you want the repair inside this epic, say so — it changes the scope materially.

**What the slice commits, and what it leaves open — corrected at review.** An earlier draft claimed the slice
*"is on the common ground of both answers, which is why it can go ahead before D1 is settled"*. That was
**false about its own contents**: every metric in §4 is defined over **claims stored in the graph**, and step
3 writes timestamps/speaker/URI **into extracted claims**. Under a pure pointer answer there are no stored
claims for any of those metrics to count.

So, plainly: **the slice commits to the retrieval half of D1 — claims are mirrored, the raw artefact is
pointed at.** What it leaves genuinely open is the **authority half**: whether Tortoise may answer a mutable
fact (deal stage, contract value) from its own copy, or must read through to the CRM. §5's ranking is
corrected to match — *the authority half of D1, plus D2–D4, block Plan.*

**Cost:** 1 connector **contract** (cursor/watermark, backoff+retry, tombstone handling, ACL answer, stated
no-auth-refresh) **+** the connector itself **+** 1 extractor door change **+** 1 harness. The **shared base
class / Protocol across connectors is deferred** — that is the thing that makes connector #2 cheap, and it is
what separates A's cost from A-minus's. **Risk:** it does not deliver the multi-source story
this quarter, and a single CRM path proves less about the fleet than five connectors would.

---

### Option B — **"The epic as filed"** — all seven connectors

**What ships:** Attio, HubSpot, Gmail, Granola, Fireflies, LinkedIn, X + an ontology pack + evals, as one
programme.

**What it defers:** nothing.

**Why I do not recommend it:**
- It **scales a connectedness step that is measured failing** (§1, last paragraph) and puts the instrument
  that would detect that at the *end* of the pipeline, in Verify.
- It requires a **connector contract that does not exist**: no base class, no cursor, no retry, no rate
  limiting, no tombstone, no ACL — and the shipped manifest currently **raises on load**
  (`supabase_org` is `active: true` pointing at a module that does not exist). Five more connectors on that
  contract means writing the contract five times.
- **LinkedIn and X** have no system of record to mirror from, and both have heavily restricted or paid-tier
  APIs. ⚠️ **Corrected at review:** an earlier draft added *"there is **no measured demand** for either"* —
  that claim does not survive checking. `tortoise/demand.py::demand_tile_inventory()` accepts only
  `DEMAND_DECLARED_TILES` (`github_issues`, `github_documents`, `agent_sessions`) plus keys in
  `config/connector_manifest.yaml`, and LinkedIn/X are in **neither** — so a demand click naming them is
  **rejected by construction**, and the absence of a record is a property of the instrument, not a finding
  about the market. **Revised on the owner's input:** they are **deferred with a named ingest path** (an
  agent-side capturer such as DMeer — see D8), not eliminated, because an agent removes the API-access ground
  entirely. Building them as **Tortoise connectors** is still not recommended, for the reason that survives:
  there is no system of record to mirror *from*.
- **Gmail already has a recorded position against it.** The recorded **decision** is at
  `docs/scoping/2026-09-06-2409-inbound-channel-scoping.md:61` — *"Gmail-API polling of the personal inbox
  fragile"*, with email v1 scoped as *"dedicated address the founder forwards unknowns to"*. The fuller
  sentence *"polling a personal Gmail inbox (Gmail API + OAuth) is fragile (auth scope, personal-inbox noise)"*
  is the **research finding** at `docs/research/2026-09-06-2409-inbound-channel-sota.md:117` (an earlier draft
  of this document cited the parenthetical to the scoping file, where it does not appear). Adding a Gmail
  connector has to engage with that recorded position, not quietly overturn it.
- **Attio may make Granola redundant as a Tortoise connector** (it already stores meeting transcripts and
  speaker data), so at least one of the seven may be unnecessary.

**Cost:** 7 integrations + a shared contract + OAuth for 3 auth models + an ontology pack + a harness, with
the trustworthiness of the output unmeasured. **Risk:** the delivery is real and the graph is not trustworthy
— the worst outcome, because it looks like success.

---

### Option C — **"Attio as the hub"** — one connector, no recorder connector

**What ships:** a single Attio connector (all five objects) + the instrument + the extractor door fix. **No
Granola connector**: Granola writes into Attio (which you already do), and Tortoise reads Attio.

**What it defers:** Granola direct, Fireflies, HubSpot, Gmail — and LinkedIn / X / WhatsApp, deferred with a named
path like everywhere else (D8) — and, importantly, the
*mirror-vs-index* question, because Attio structurally answers it: Attio owns the raw recording, Tortoise owns
derived claims.

**Why it is attractive:** smallest possible delivery; one auth model; one API to maintain; matches your
mental model exactly; the fan-in is someone else's product.

⛔ **Stated honestly, because an earlier draft of this section misrepresented it: Option C ships the SAME
connector as Option A.** Both are "one read-only Attio connector, recorder reached through the CRM, social deferred
with a named path". The difference is only that **C is A minus steps 2, 5 and 6** (the real-meeting measurement, the
pack modelling, and the profit test). The three grounds an earlier draft gave for rejecting C — *"Tortoise
reads your CRM"* as the product story, Attio's roadmap as a dependency, and mirror-vs-index answered by
accident of the hub — **apply equally to A**, which is why they are not grounds for preferring A and are
withdrawn as such. (They remain real *costs of both*, and are why D6 and the licensing question are asked at
all.)

**What actually distinguishes C from A, and why I do not recommend it:** C removes the **three steps that
produce this epic's evidence** — it measures nothing on real data, decides the ontology on no evidence, and
never tests whether a design partner gets value. It is therefore not a smaller version of A; it is A without
the learning, and it would leave the epic's six questions answered by assertion. **That is the whole
difference, and it is a difference in what we would know, not in what we would ship.**

---

### Option A-minus — **"pure fix-first"** — the same slice without the CRM connector

**What ships:** Option A steps **1–3 only** — the connectedness instrument, one real measurement, and the
extractor door fix. **No connector at all.**

**Why it is offered as an option rather than a rejected alternative.** An earlier draft listed fix-first as
*rejected*, **twice**, and both rejections were wrong: first on the premise that the contradiction defect
"cannot be tested until meeting-shaped input exists" (false — #14592's corpus *is* five meeting transcripts),
and then on the premise that only a second source can expose the structural drop arm (also false — the corpus
had *one capture per document* and the lost NAND was doc-05 → doc-01, a cross-capture edge). A CRM roster is
also obtainable by a **one-off export**. So there is no surviving argument that fix-first is *impossible*.

**What genuinely separates A from A-minus:** volume and realism (how the structural arm behaves across *many*
captures is unmeasured), a **maintained** rather than ad-hoc entity roster, and the fact that **the connector
contract is itself unbuilt and needs testing**.

**The discriminator, stated so the recommendation is not a preference:** if exercising the **connector contract**
— the thing §1.2b of the research doc measures as *absent* (no base class, no cursor, no retry, no tombstone,
no ACL) — is worth the first connector's cost, pick **A**; if it is not, pick **A-minus**. That is the whole
choice, and it is a judgement about risk appetite, not about evidence: the evidence is identical for both. A
recommendation that refused to name this would be post-rationalisation, which is why it is named.

⛔ **A-minus is not risk-free either: it inherits assumption A7.** Its "one real meeting" and its hand-pulled
CRM roster both arrive through the same unverified Attio path, so **if A7 fails, A-minus fails too** — the
fallback is a **direct Granola transcript export** (no Attio, no connector), and the roster is hand-built.
That fallback should be written into the step-2 brief, so the conservative option does not silently depend on
the assumption the aggressive option was flagged for.

**When to pick A-minus:** if you would rather learn whether the pipeline can be trusted **before** spending
anything on a connector — which is the more conservative reading of the same evidence. **Cost:** the epic
ships nothing a customer can connect to, and the question "does this class of data integrate or merely
ingest?" gets answered only on synthetic data.

---

## 3. Recommendation

**Option A**, sequenced so that **the instrument and one real measurement come before any connector work**,
and with a **hard stop after step 2**: if a real meeting scores badly on the metrics step 2 can actually
measure, we stop and fix the
pipeline rather than continuing to step 4.

**The discriminator (see Option A-minus):** A over A-minus **principally** because the **connector contract is itself
unbuilt and untested**, and one read-only Attio connector is the cheapest way to exercise it before the epic is
judged. ⚠️ An earlier draft said *"solely"*, which the same paragraph contradicts by listing three separating
factors and conceding none is decisive. It is a **risk-appetite call**, not an evidence call. If you would rather
not spend that, **A-minus is the more conservative pick on identical evidence** — say so and I will plan it instead.

Rationale in one line: *the epic's value depends on the graph resolving disagreement between sources; that
capability is currently measured missing; the cheapest way to find out whether it can work on real
conversation data is one meeting and an instrument, not seven connectors.*

**And the one thing this option does not do — said up front, not buried:** it does not **fix** the defect it
measures. See the boxed note under Option A. If the repair is meant to live in this epic, the scope changes
and you should say so at the gate.

**The hard stop is after step 2**, and it is a real stop: if a real meeting scores badly on the metrics that
step can measure (span-only anchors, within-source orphans, entity-extraction precision, per-meeting cost), the
remaining steps are not worth building,
and we will have learned that for the price of one meeting plus an instrument. **The cross-source gate — the
one that answers your original question — sits after step 4**, because it cannot be computed before a second
source exists (corrected at review; see step 2). Step 6 (the profit test) is the one a Decompose pass would most like to drop; it is named here so
dropping it is visible.

**What that means in practice for the next 2 weeks vs the next 2 months** — this is a sequencing proposal,
not a size claim: steps 1–2 are the learning step and should not wait; steps 3–5 are the build step and can be
decomposed after step 2's numbers exist.

---

## 4. How we would measure that the data is *properly integrated*

Your criterion, verbatim: *"a meeting that produces twelve disconnected claims has failed even if every claim
is right."* Here is the instrument that tests exactly that.

**Six metrics, each with a threshold that gets calibrated on the first real run — not invented now.**

| metric | definition | what it catches | what it is measured against |
|---|---|---|---|
| **linkage rate** | fraction of extracted claims carrying ≥1 edge to a claim or entity from a **different source** (meeting→meeting, meeting→CRM record) | your "twelve disconnected claims" failure, directly | a gold linkage set hand-labelled from **one real meeting + the matching CRM record** |
| **orphan rate** | fraction of claims with **zero** non-structural edges | the same failure at its extreme; the metric the KG-integration literature names | same gold set |
| **entity-resolution rate** | fraction of persons/companies mentioned that resolve to an existing `:Subject` rather than minting a duplicate; plus a **merge-error** count | `"Speaker A"`; the inverted-`ownedBy` defect (G2); duplicate inflation of graph size | a person/company roster from the CRM — **the CRM is the ground truth here, which is one more reason to start with it** |
| **contradiction-surfaced rate** | of the contradictions deliberately planted in a corpus, the fraction that produced a **NAND or supersession** rather than two live claims | **the G1 defect**, promoted from a one-off finding to a standing metric | planted contradictions (the existing #14592 corpus has one; a new corpus needs several) |
| **provenance-anchor rate** | fraction of claims with a **verbatim** source anchor (span + timestamp + speaker), not a token-overlap guess | **G11** — and the reason the extractor door must carry timestamps | the transcript itself |
| **answer integrity** | on a probe set: (a) fraction of answers whose top hit is a **claim**, not a raw conversational turn (**G4**); (b) fraction of answers that return a **refuted** claim as the best answer (**G3**) | retrieval treating conversation as knowledge | a hand-written probe set per corpus |

**Three design rules, each learned from this repo:**

1. **`UNMEASURED` is never `0`.** A cell the tool cannot measure reads `UNMEASURED` with the issue that owns
   it — the convention `tools/pack_relation_census.py` already uses. Copying it prevents the exact class of
   false green this repo has been burned by.
2. **Never let a count stand in for a rubric.** A twelve-claim meeting with twelve edges *to the same
   already-known entity* would score well on edge count and be useless. That is why linkage is measured
   **across sources**, not in total.
3. **The instrument runs on the existing evidence-bundle corpus first**, so its verdicts can be checked
   against the numbers we already published — and the number to check against is **120 Points**, not 98.
   ⚠️ **Corrected at review:** an earlier draft said *"`98 points`"*. `REPORT.md:105` gives
   `"taxonomy": {"Point": 120, …}` and `REPORT.md:177` reconciles it explicitly: **120 = 96 Points behind the
   `claim` door (62 `statement` + 34 `event`) + 24 operator Points** (`120 - 96`). `98` appears in the report
   only as an unrelated deployment census (`98,430 Points across 122 graphs`). **And the 96-vs-120 question is
   exactly the ambiguity the instrument must pin down** — does an operator Point count as a claim? — so the
   instrument must state which door produces its number before its verdict can be compared to anyone else's.
   ⚠️ **But the 120-Point figure is ONE LLM run, not a constant:** `REPORT.md` pins
   `extractor_v2.py @ 51f444fd088` and `deepseek-v4-flash`, and states *"One corpus, one run, one model … no
   re-run"*. So a re-run against today's extractor may legitimately produce different counts, and a rule that
   treated any difference as instrument failure would declare a correct instrument broken — or, worse, pressure
   it to be tuned to hit a number. **The anchor is therefore a stated tolerance band, and the instrument must
   print the extractor sha, the model and the settings it ran under** so a difference can be *explained* rather
   than adjudicated. A miss outside the band is a finding about the extractor, not automatically about the
   instrument.

**What this deliberately does NOT measure:** whether the *answer* was good. That is the `battery/` probes'
job and they are the right tool for it — they explicitly ban graph vocabulary from judged text, which is
correct for grading deliberation and means they structurally cannot grade this.

**Out of scope, restated:** propagation, and the agent/human surface for *"confidence has moved"* — that is
**#14404**'s lane (`docs/architecture/DECISION-REVERSAL.md` answers its design question). ⚠️ **Corrected at
review:** the epic body points at *"the #14904 family"*, but **#14904 is an onboarding config bug**
(`tortoise onboard --harness pi` writes the wrong config file) — a boundary that delegates to an onboarding
bug has no owner. The right reference is **#14404**, *"EP → notification: the loop that makes Tortoise 'learn
and tell you'"*. **The epic body should carry the correction too**, since that is where it originates.
This epic verifies that the data **lands**; it does not design what Tortoise does with it.

---

## 5. Decisions only you can make

**Ranked: the *authority half* of D1 (whether Tortoise may answer a mutable fact from its own copy), plus
D2–D4, block Plan.** The *retrieval half* of D1 — claims are mirrored, the raw artefact is pointed at — is
already committed by the slice, because every metric in §4 counts stored claims (§2, corrected). **D7 is asked now
because the profit band is otherwise unsourced; D8 because it is a scope-shape decision; D9 because Decompose
cannot start with an unowned repair.** D5–D6 can be answered with the slice's evidence, if you prefer.

---

### D1 — When Tortoise answers a question, may it answer from a **copy**, or only from a **pointer**?

The research says the honest answer is **per object class**, not one global choice:

- **A copy** is the only shape where *"Attio says the deal is at stage 3, the meeting note says they
  verbally agreed to pause"* can be **shown as a disagreement** rather than silently resolved by whichever
  source was called last. That is your product thesis.
- **A pointer** is the only shape where a **deleted** record cannot be resurrected, and where **permissions**
  cannot leak — because there is nothing stored to leak.

**Options:**
- **(i) Mirror claims + provenance, point at the raw artefact.** *(This is the **baseline the slice already
  commits to** — §2 — not a second recommendation: §4's metrics all count stored claims. Read it as the floor
  both (ii) and (iii) are built on.)* Tortoise stores the claim,
  the date, the speaker and a pointer to the recording; it never stores the audio or the full transcript.
- **(ii) Mirror claims; read through for authority.** Same as (i), but for anything that changes or is
  access-controlled (deal stage, contract value, who is on the account), Tortoise **checks the CRM at answer
  time** instead of trusting its copy.
- **(iii) Mirror everything**, including transcript and CRM field values.

**Cost of each:** (i) needs the tombstone path we do not have, and an answer that says "I have a copy from
Tuesday" — cheap, honest, buildable. (ii) needs a live CRM call inside the answer path — latency, an auth
story per user, and a failure mode when the CRM is down; buys correctness on mutable facts. (iii) is the
cheapest to build and the **only one that can leak a deleted or restricted record** — it is the option the
entire published failure literature is about.

**My recommendation — the only one in this decision:** **(ii)**, expressed as a rule per object class: *claims are mirrored; mutable
authority facts are read through; the raw artefact is never copied.*

---

### D1b — For the slice: does Granola write into Attio and we read Attio, or do we read Granola directly?

Only matters for Option A. **Recommendation: read Attio** — ⛔ **conditional on assumption A7 (UNVERIFIED)**: Attio *has* the objects and the
schema carries transcript + speaker data, but nothing yet verifies that your Granola→Attio flow populates them
— a single API read settles it, and it must be done before step 2. Assuming A7 holds, it already stores the transcript and speaker
data, so it is one auth model and one API instead of two, and it makes "who owns the raw recording" answer
itself. **Cost:** it excludes Fireflies-written-to-Granola cases, and it assumes your Granola→Attio flow keeps
running. If you would rather Tortoise talk to the recorder directly (a stronger product story: "Tortoise
connects your recorder"), say so and the slice builds one recorder connector instead of the CRM read — but
then the CRM is not the ground truth for entity resolution and the instrument loses its reference set.

---

### D2 — Which layer is the **moat**: the graph, or the connectors?

Not "open or closed". The question is what you are protecting.

- **Option A — connectors inside the existing BSL.** Cost: ~zero (one licence file already covers the repo).
  Protects: the engine, and the licence's own protective intent. **Recommended** — the BSL already forbids
  offering *"a substantially similar product… as a hosted or managed service"*, so opening connectors *under
  the same licence* buys adoption without giving away what the licence protects.
- **Option B — connectors proprietary / kept out of the repo.** Cost: a **second** licence artefact, a CI
  check to enforce the boundary, and a `connector_manifest.yaml` whose entries point at code that is not in
  the repo — while `LICENSE` still says *"Tortoise… (all versions)"*, which becomes inaccurate. Buys: the
  connector fleet as a moat — supermemory's bet.

⛔ **Not offered:** putting connectors under **MIT/Apache** beside a BSL engine. That silently reverses the
recorded licence position for that layer — it would hand a competitor the connectors on a permissive licence
while the engine stays protected, which is precisely what the BSL's hosted-service restriction exists to
prevent. If you want that, it is a **reopen of the BSL decision**, argued with the licence in front of you —
not a scope option I can pick.

**My recommendation:** **A**, and revisit only if connectors become the thing customers actually buy.

---

### D3 — How does a connector's output reach a user? *(this is the surface decision)*

Today `load_connectors()` is called **only from tests** — nothing in the SDK, the MCP server, or the hosted
API uses it. So "add a connector" implies a **surface decision**, and the MCP/SDK surface is owner-approved
and cannot be changed without you.

**Options:**
- **(i) Config-only** — connectors are loaded by whatever already ingests (e.g. a hosted worker), no new MCP
  tool, no new SDK method. **No surface change, so no approval needed.** Cheapest; weakest story.
- **(ii) A hosted route** — e.g. `POST /v1/connectors/{id}/sync`, mirroring how `/v1/sessions` already works.
  Not an MCP/SDK surface change, but it is a new public API.
- **(iii) A new MCP tool** (e.g. `tortoise_sync_connector`) — **needs your explicit approval first**.
- **(iv) A new SDK method** — same, needs approval first.

**My recommendation:** **(i) config-only.** ⚠️ An earlier draft offered *"(i) or (ii)"* — a disjunction between
materially different routes (no surface change vs a **new public hosted API**), which left the very question
this decision exists to settle undecided. Pick **(i)**: it needs no approval, it is reversible, and the
connector's semantics are not stable enough to publish. **Revisit when** step 4 has run for a real account and
the sync semantics (cursor, retry, tombstone) have stopped moving — then (ii), and only then consider (iii)/(iv).

---

### D4 — Do connector-sourced claims enter the graph **live**, or as **drafts**?

This one is not cosmetic. Confidence propagates across Point/Subject/Object/Event (#7813), so **one bad
extraction moves the confidence of a real company or a real person.** The measured run already inverted
`ownedBy` on 8 rows (person ⇄ thing).

- **Live** — the memory is immediately useful; a bad extraction silently pollutes the entity that matters most.
- **Draft + quarantine** — claims land as `draft` until something promotes them; safe, and **manual work with
  no UI today**, so in practice nothing gets promoted.

**My recommendation:** **draft for connector-sourced claims, with promotion on the connectedness score** (a
claim that links to an existing entity and carries a verbatim anchor is promotable; an orphan is not). That
turns the instrument into the gate rather than a report.

---

### D5 — Is an **anonymous speaker** acceptable, or is it a blocker?

Granola labels speakers by name *when the meeting app supports it*, and otherwise `"Me"/"Them"` or
**`"Speaker A"`** — notably for phone and watch recordings.

- **Accept** — we ingest more; but a claim attributed to `"Speaker A"` has no owner, and *who committed to
  what* is the thing a CRM-adjacent memory exists to answer. It also poisons D4's entity-resolution metric.
- **Refuse** — phone/watch meetings are excluded. If most of your real customer conversations are phone
  calls, that is most of the value.

**My recommendation:** **accept but mark.** Ingest, tag the claim as speaker-unresolved, exclude it from
`entity-resolution rate`, and report the fraction so you can see how big the gap is before deciding. Cheap,
and it keeps the evidence.

---

### D6 — The ontology: extend `packs/marketing`, or a new pack? *(answer with the slice's evidence)*

Two facts that make the epic's framing unsafe: `packs/marketing` is **89 lines with zero `eventKinds`** (a
conversation domain is *event-shaped*: call held, stage changed, email sent), and **packs cannot extend
packs** — `ontology.extends` is pinned to `'core'`, so "extend marketing" is only available as *references*
plus a `depends_on` that is diagnostic-only.

**My recommendation:** do not decide now. **Model one real meeting in both** — an extended `marketing` and a
throwaway `customer-conversations` draft — and look at which one had to invent vocabulary it should not have.
That costs a day and replaces a guess with an answer.

---

### D7 — Two unsourced inputs the revenue band needs: the account count, and what `loss_leader` means

The revenue band in `RESEARCH-AND-ALIGN.md` §1.5 is **$19–25 per account per month**, and everything above that
is that figure × an account count. The count (**10–50**) is **the only input in that section with no source**,
and an earlier draft declared it an assumption and then never asked you for it — so the one number only you can
supply would have gone unasked while the band was presented as if it had been derived.

**Options:** 10 · 50 · a target you set · *"not a target yet — treat the band as per-account only."*

**And a second question, because an earlier draft claimed the count was the only unsourced input and it was not:**

- **What does `"loss_leader": true` on `tiers.solo` mean?** It is the one marker in `product/pricing.json` that
  speaks directly to revenue-vs-margin, and it sits on **the band's floor** ($19). It has **no definition and no
  reader anywhere in the repo** (grepped). If it means *priced below cost*, then the research doc's
  *"storage is billed, so not margin-negative"* reasoning holds for **pro** and **not for solo**, and the band
  should be quoted on pro. **Only you can say.**
- (The third input — a **money-per-token rate** — is missing too: step 2 measures **tokens**, and the evidence
  bundle records `stats.llm.cost_usd = 0.0` with `calls_without_cost: 19`, so the product cannot currently price
  its own inference. The repo does record such a rate elsewhere (`docs/architecture/S2-DECISION-SEAM.md`), so
  this is a *re-use* question, not a research question — recorded as a defect, not asked of you.)

**Why it matters even at n=1:** step 6 tests usefulness at **one** account. That tells us whether the product
works for a founder; it says nothing about whether the band is `$190/month` or `$1,250/month`, and those imply
very different things about whether connectors are worth a fleet. **Cost of answering:** none. **Cost of not
answering:** the profit line stays a per-account fact dressed up as a business case.

ℹ️ **"Not a target yet" is a perfectly good answer** — in which case the band should be read as per-account
only, and this epic should not pretend to a monthly figure at all.

---

### D8 — Do we build **N connectors**, or **one door for agent-captured conversations**? *(your input — and possibly the highest-leverage item in the epic)*

You raised that a local agent like **DMeer** could fetch X, LinkedIn and WhatsApp conversations, so Tortoise need
not talk to those platforms itself. That generalises further than social: **a meeting recorder and a forwarded
email are the same class** — a conversation captured *outside* Tortoise, by something that already has access.

**Options:**

- **(a) Keep building per-source connectors.** Cost: OAuth/API terms per platform, a paid X tier, LinkedIn's
  restricted surface, and a connector each for Granola and Fireflies — the fleet that made Option B expensive.
- **(b) ONE *agent-captured ingest door*** — a single documented way for any local agent (DMeer, a recorder
  export, a forwarded thread) to hand Tortoise a transcript **with its provenance** (capturer, timestamp,
  participants, source URI), plus **CRM connectors** for the systems of record. Cost: one door, one contract,
  one provenance story; **and it does not need platform API access at all**, because the agent has it.
  ⚠️ It does **not** dissolve the governance question: consent, erasure, retention and ToS exposure on captured
  content still land on us as the holder, and a scraped conversation needs the same tombstone path a mirrored
  record does.
- **(c) Both** — the door *and* first-party connectors where the API is friendly.

**Why (b) may be the most important thing in this epic:** the epic is currently shaped as *"seven connectors"*.
If a large share of the sources are things a local agent can capture, the epic is really **"one door + CRM"** —
which is smaller, cheaper, license-cleaner (no per-platform ToS surface), and covers sources the epic never
listed (WhatsApp) for free. It also changes **D2**: connectors stop being the product surface, and the *door*
becomes the integration contract.

**Why I am not choosing it for you:** it presumes an agent-side capturer exists and keeps existing (DMeer is
yours and evolving), and it pushes work out of Tortoise that a connector would otherwise own — including a
support surface for "my agent isn't sending anything". **Recommendation: (b) as the epic's shape, with (c) as the
later answer for any source where the API is genuinely friendly (Attio, Gmail).** If you agree, this replaces
most of the seven-connector surface — which is a *bigger* change than anything else at this gate, so it is yours.

**Research this opens, flagged not answered:** whether the existing `POST /v1/sessions` / `mine_knowledge_from_session`
door already IS this door with a provenance field added (it takes `list[{role, content}]` plus `source`,
`session_id`, `machine_id`, `harness`) — in which case (b) is mostly a **schema + contract** job, not a new
pipeline. That is a one-day check against the code, not a research pass.

---

### D9 — Who owns the **connectedness repair**? *(an owner is needed before Decompose, or the epic measures a defect nobody is scheduled to fix)*

Option A **measures** G1 and repairs neither arm: the missing **hold store**, and the **same-capture resolution
limit** that a cross-source edge can never satisfy (research doc §1.2a). The proposal says *"the epic must name
who owns the repair before Decompose"* — and then gave the gate no way to collect it. This is that question.

**Options:** **(a)** a **separate lane, filed now**, named here — the epic measures and hands over; **(b)** **inside
this epic** (Option A grows: the hold store plus the cross-capture arm, which is the larger of the two);
**(c)** **accepted as unowned for now**, recorded on the issue so it cannot be forgotten.

**My recommendation: (a)** — file the repair lane now and cite it from the epic, so the epic's evidence has a
place to land. **(b)** is defensible if you would rather not have the epic produce a finding whose fix is
nobody's job, but it materially grows the scope and I would want to re-cut the option to include it.

---

## 6. What is explicitly out of scope — restated from the epic, PLUS what this gate changes

- **Propagation and the agent/human surface for "confidence has moved"** — that is **#14404**'s lane (the
  epic body says "#14904", which is an onboarding bug; corrected above). This epic
  verifies the data lands; it does not design what Tortoise does with it.
- **Any MCP tool or SDK method** without your explicit approval (D3).
- **Child issues** — none until this gate is passed; then the Test-Design gate, Plan, Decompose, Verify run in
  order per `epic-workflow`.
- **LinkedIn, X and WhatsApp — DEFERRED with a named ingest path; NOT eliminated (revised on your input).**
  You said: *"twitter and linkedin could be fed not by tortoise itself but by a scraper like DMeer that evolves to
  be able to fetch conversations from X, linkedin, and whatsapp."* ⛔ **That dissolves the ground an earlier draft
  eliminated them on** — the objection was **API access**, and an agent-side capturer takes Tortoise out of the
  API question entirely, exactly as Attio-as-hub took Granola out of it. They are **deferred with a path** (D8),
  and **WhatsApp joins the class** though the epic never listed it.
  **The ground that survives:** they are **not built as Tortoise connectors**, because there is **no system of
  record to mirror from** — the only reason stated anywhere now.
  ⚠️ **What your route does not remove:** the *ingest* question. Provenance, consent, erasure and ToS exposure on
  captured content still land on us as the holder — legal exposure sits with the capturer, but **data-governance
  obligation does not leave with it** (the research doc's §4.1 tombstones/erasure findings apply to a scraped
  conversation exactly as to a mirrored record).
  **Not** on demand grounds either: `demand_tile_inventory()` cannot record a click on any of the three, so an
  earlier draft's "no measured demand" was a property of the instrument, not a finding.

---

## 7. What happens when you approve

1. **You answer the decisions** — the authority half of D1, **D2–D4**, **D7**, **D8** and **D9** (or tell me to
   proceed on my recommendations, which is a valid answer; D7 may be answered *"not a target yet"*). D5–D6 can
   wait for the slice's evidence.
1b. **If you answer `D8 = (b)`** (the agent-captured ingest door as the epic's shape), the `/v1/sessions`
   provenance check runs before Plan and the door is decomposed as child issue #1 — Plan is re-cut that way, not
   layered on Option A's step list. Say the word and I will re-cut the options rather than plan against a shape
   you did not choose.
2. **Test-Design gate** — I dispatch `test-design` to produce the integration-surface map for the approved
   scope and file it as a child issue. Plan cannot start without it.
3. **Plan** (second human gate) — `epic-plan`'s substeps, brought back to you at the coherence gate.
4. **Decompose** → child issues via `issue-creation`, MECE-first, each carrying its slice of the surface map.
5. **Capstone verification issue**, then **Verify**.

**If you would rather redirect again** — e.g. "Option C, drop the recorder entirely" or "just do the
instrument and stop" — say which and I will re-cut this proposal rather than plan against a scope you did not
choose.
