---
title: "Connectors, mirror-vs-index, and evals that prove integration — Align + Research (#14934)"
type: scoping
issue: "#14934"
date: 2026-12-01
status: draft
doc_status: draft
domain: data
subjects.team: epistemic-team
created: 2026-12-01
aboutObjects: ["epic:#14934", "repo:daniel-ospina/tortoise"]
stage: "epic-workflow — Align (complete) + Research (complete); Scope is a PROPOSAL awaiting the owner"
---

# Align + Research — Epic #14934

**This document does not decide scope.** It records the Align verdict and the research the Scope gate depends on.
The scope options and the decisions only the owner can make are in
[`SCOPE-PROPOSAL.md`](./SCOPE-PROPOSAL.md), which is a **proposal awaiting approval**.

**Stage discipline honoured:** no child issues created, no connector code written, no pack changes, no
decision pre-made by building one of the alternatives.

---

## PREFLIGHT (research skill — mandatory lines)

**Search tool:** `web_search` model `sonar` — **rung 2** (rung 1 `mcp__seo-intelligence__perplexity_*
unavailable on this machine) — queries: **6 attempted / 6 returned**. One query returned HTTP 429 on the
first attempt and succeeded on a serial retry (backoff, single re-run, never re-fanned); it is counted as
returned. **No gated model was used** (`sonar-deep-research` / `sonar-reasoning-pro` untouched).
**Partial angle, declared:** the Attio query did not return HubSpot documentation, so the HubSpot API shape
below is marked unverified rather than asserted.

**The six queries, verbatim** (so each §4 subsection maps to a named query and the `6/6` is checkable):

| # | query (abridged to its operative clause) | → section |
|---|---|---|
| q1 | *mirroring SaaS data (CRM, email, meeting notes) into a knowledge graph vs agents querying systems of record at read time — staleness, upstream deletes, conflicting records, permission propagation* | §4.1 |
| q2 | *connector library licensing for AI memory companies: supermemory closed-source connectors, Mem0, Zep, Letta, Onyx — open vs proprietary, moat vs adoption, BUSL practice* | §4.2 |
| q3 | *Granola AI meeting notes: what the saved note actually contains — summary vs verbatim transcript with speaker labels and timestamps; same for Fireflies* | §4.3 |
| q4 | *Attio API objects and endpoints for notes, meetings, call recordings, people, companies; compare with HubSpot CRM API v3 and its webhooks* | §4.4 |
| q5 | *how knowledge-graph integration quality is measured — entity-resolution P/R, orphan-node rate, edge density, cross-document linkage; do memory benchmarks (MemoryAgentBench, LoCoMo, LongMemEval) measure connectedness or only recall* | §4.5 |
| q6 | **(adversarial)** *why mirroring a system of record into a second store fails in production — dual-write consistency, CDC lag, backfill cost, schema drift, permission leakage, right-to-erasure propagation into derived embeddings* | §4.1 |

q2 returned HTTP 429 on the first attempt and was retried **serially** (single re-run, no re-fan-out) and
succeeded — counted `returned`. No query was silently dropped.

**Graph (Step 0.0b):** **degraded, and not reported as a miss.** `health` →
`"status":"unknown"`, `graph_size_error: "graph_size not measured: probe not observed (allowance clamped)"`,
`setup_timeout_clamped: true`, and `quota.state: "closed"` with
`QuotaExceededError: Team graph_storage allowance reached (102 MB on the Builder plan, used 354)` — reading **at the health probe** — i.e.
**writes are refused** on this account and the health probe timed out.
Reads: **`1 hit over 2 GRAPH queries that ran`** — labelled `g1..g3` deliberately, to avoid colliding with the
search-query table's `q1..q6` above:
  - **g1** (hybrid): *"mirror systems of record into graph versus agents querying independently"* — returned
    `pt_6eb9dbbe09aa834cac032e91e9d1dddff6958ccebe8757fa64483276f123fe` (*"the three coming-soon connectors
    (asana, google_drive, notion) with active:false and empty module/class are genuinely inert: the connector
    loader skips inactive configs before reaching importlib.import_module…"*), which **corroborates** the
    internal finding and is cited by id at **I6** below;
  - **g2** (`full_text`, query `connector`): **ran**, and is neither a hit nor a miss — it returned
    `total: 67123`, i.e. the **whole point population**, so the `full_text` arm has **no usable precision
    right now** and was not used as a hit source.
  - **g3** (hybrid): *"meeting recorder transcript extraction Attio CRM system of record mirror index
    decision"* — returned the server wait budget; **did not run**.
Disposition: **`partial`** — the graph was consulted and answered one question; it did not answer the rest,
and a re-query is owed. `wrote:` **not written — the write WAS attempted, on the named route, and was
refused: `tortoise_create_point` → MCP error `-32006` — *"Team graph_storage allowance reached (102 MB on the
Builder plan, used 391)… The hard stop is 153 MB measured (1.5x the cap)"*. The `IMPL`/`NAND` edge record was
therefore not attempted either (an edge needs both endpoints; `POST /v1/sessions` was deliberately NOT used,
because it has no edge API and would produce an orphan). Re-attempt when the quota is raised; B2 owns the
remedy.** ⚠️ **Corrected at review:** an earlier version recorded *"write not attempted — health reports the
gate raising"*, which infers a refusal from a **probe**. The refusal is now evidence from the write route
itself, which is the distinction this check exists to draw.
`failed: g3 'meeting recorder transcript extraction Attio CRM system of record mirror index decision' — server wait budget exceeded (did not run).`

> **Query-text note:** `<k> = 2` counts only the **graph** reads that RAN (g1, g2). g3 is listed under
> `failed:` and is therefore neither in `<k>` nor counted as a miss — that angle is **unanswered**, which is
> what `partial` records. **The graph's `g1..g3` and the search table's `q1..q6` are separate namespaces on
> purpose:** an earlier draft reused `q1/q2/q3` for both, and because table-`q3` is the Granola/Fireflies
> query that *did* return, a reader reconciling the two could conclude the meeting-recorder query had failed —
> which would have undercut §4.3's finding when in fact that query succeeded.

> The graph's *silence* on mirror-vs-index is **not** evidence that it holds nothing. The write-back is
> blocked by a plan quota, not by absence of a conclusion, and that must be fixed before this epic's
> findings can be filed where the next lane will find them (see §7, blocker B2).

---

## 1. Align — the adversarial test, run honestly

### 1.1 The case for the epic, as the owner frames it

Tortoise's input surface today is developer-shaped: `github` (the only active connector), plus `slack` and
`linear` written but inactive. A company whose buyers live in meetings, a CRM, and email therefore gets a
memory of *code and tickets*, not of *its own customer conversations*. Opening that surface is how the
product stops being a dev-tool memory and becomes usable by the person who owns the customer relationship.

That argument is sound and I am not arguing against the goal.

### 1.2 The case AGAINST building it as framed — the strongest version

**(a) The derived-graph step this epic would scale is measured broken today.**
`docs/evidence/14592-operating-model-validation/REPORT.md` is the only end-to-end v4 extraction run
measured in this repo: **5 synthetic meeting transcripts, 1,160 tokens, 34 turns, one small business.**
It found, with numbers:

| gap | measured |
|---|---|
| **G1** a deliberately planted cross-document contradiction was **not surfaced** | both claims `status: live`, `conf 0.5`; **`supersessions: 0`**; the NAND was **HELD at the S3 identity gate** (`stats.held: 3`, six `operator endpoint HELD not minted (#10997 S3 HOLD)` warnings) and *"no hold store was supplied"* |
| **G3** retrieval returns the **refuted** claim as the best answer | top hit: the certificate claim, `status: live` |
| **G4** raw episodic turns rank as **knowledge** | `[user] And the auditor?` at rank 1 on a constraint probe; 3 of top 5 on two probes |
| **G9** `check_confidence(topic=…)` | returned `[]` for **every** probe |
| **G11** traceability at extraction | spans by token-overlap, not verbatim: *"has no resolvable source turn (no quote match)"* |
| **G10** cost | **148,839 tokens for 1,160 tokens of corpus — 128× amplification** |
| **G7** | *"no document-corpus door"* exists |

**This is the epic's central problem.** Five synthetic documents about one small business is the *easiest
possible* corpus. If the graph cannot resolve a contradiction at that scale, then a feed of a dozen real
meetings will produce a graph that cannot resolve one either — and a customer-conversation graph that
cannot resolve contradictions has no value over a search box, because *disagreement between sources is the
entire product thesis*. Building five connectors on top of that scales a pipeline whose connectedness step
is measured failing.

**G1 has TWO arms, and only one of them is easy to fix.** The report is explicit, and this matters enough to
quote rather than summarise:

1. **the hold store** — the edge was held at the S3 identity gate and *"no hold store was supplied"*, so
   nothing existed for a later drain to pick up. **Fixable**: give the hold a store.
2. **same-capture resolution** — `REPORT.md:383` records the second loss: the arm that requires *both*
   endpoints *"to resolve to an emitted point/event **within the same capture**, which a cross-document
   edge can never satisfy when the other document's point was never in that capture's payload."* ⛔ **That
   arm is structural for exactly the capability this epic depends on.** A cross-*source* edge (a meeting
   claim ⇄ a CRM record) is by definition never in the same capture. Fixing the hold store alone does not
   fix it.

This is why §4.1 item 4 says the pro-mirror argument *is the capability measured missing* — and why the
earlier draft of this document was too soft here: it called G1 *"a named, specific defect… not a law of the
architecture"*, which is true of arm 1 and **false of arm 2**. Corrected.

**The consequence for scope, stated plainly:** Option A **measures** both arms and contains **no work to fix
either**. That is not a hidden gap — it is the point of the ordering (measure first), but it means the epic
must name **who owns the fix** before Decompose, or it is measuring a defect nobody is scheduled to repair.
The honest framing is: *this epic produces the evidence; the repair is a separate lane whose scope is set by
that evidence.* If the owner wants the repair inside this epic, that changes the scope materially and should
be said at the gate.

And the counter-argument I do accept: the epic itself asks for evals, which is the right response. **But it
puts them at stage 6 (Verify).** If connectedness is measured broken *today*, the instrument that detects it
must exist **before** the connectors that depend on it, not after.

**(b) The connector contract this epic would extend does not exist as a contract.**
Measured in this worktree:

- There is **no base class, no Protocol, no ABC, no shared record type** across
  `tortoise/connectors/{github,slack,linear}.py` — three hand-written classes that agree by convention on
  `poll()` / `ingest()` / optional `start_webhook()`.
- **No cursor / watermark / sync state** anywhere. The window is an implicit wall-clock lookback
  (Slack `days: 7`, Linear `days: 30`). Dedup is by deterministic `eventId` string.
- **No rate limiting, no retry, no 429 handling** in any of the three.
- **No delete / tombstone path at all** — GitHub's closed state is an `eventKind`, not a retraction.
- **No permission or ACL model.** The connectors read with a single org token; nothing per-user exists.
- `tortoise/connector_loader.py` is **74 lines**, has **no licence gate, no allow-list, no signature check,
  no tenancy check**, and does `importlib.import_module(cfg["module"])` on whatever dotted path the YAML
  names. It is **called only from tests** — nothing in the SDK, the MCP surface, or the hosted API calls it.
- **The shipped manifest is broken:** `supabase_org` is `active: true` with `module: "connectors.supabase_org"`
  (missing the `tortoise.` prefix) and no such file exists anywhere. ⚠️ **Precisely:** YAML dict order is
  `github, slack, linear, supabase_org`, so `github` — the only active, importable connector — **is**
  constructed first; the `ModuleNotFoundError` on `supabase_org` then propagates and **the whole load
  yields nothing**. So the failure is not "it never got started", it is "it built the one working connector
  and then threw the result away" — which is worse, and is what the loader's absence of any per-entry
  isolation costs. (The three `active: false` tiles are fine — the loader skips them before import, which is
  a deliberate and correct design.)

So "add a connector" is not an incremental act. It means writing the contract first: auth-refresh, cursor
persistence, backoff, tombstone propagation, and an ACL decision. ⚠️ **Corrected at review:** an earlier draft
said *"the epic does not name this work, and it is larger than any single connector in it"* — the first half
is no longer true (Option A step 4 names it) and the second was doing rhetorical work it could not support.
**The honest split:** step 4 writes the **single-connector** pieces (cursor/watermark, backoff+retry, tombstone
handling, an explicit ACL answer, and for a read-only Attio token a **stated** no-auth-refresh decision); what
stays deferred is the **shared base class / Protocol across connectors** — the thing that makes connector #2
cheap and connector #1 expensive. That cost belongs on step 4, not hidden inside "~1 connector".

**(c) Anonymised speaker labels make the recorder's output an entity-resolution problem, not just an
ingestion problem.** Granola returns participant names *when the meeting app supplies them*, and otherwise
`"Me"/"Them"` or anonymous diarization (`"Speaker A"`) — notably for phone and watch recordings. A `"Speaker
A"` utterance cannot be attached to a `:Subject`, so the claim lands with no owner — and *who committed to
what* is the single thing a CRM-adjacent memory exists to answer. This is not on the epic's list of six
questions and it should be.
⚠️ **single-source:** this is Granola's documented behaviour and it is **unverified for Fireflies** — see
§4.3 and the confidence table in §8.

**(d) Opportunity cost.** The same engineering could go to (i) the S3 hold store and the contradiction path
so the one measured capability actually works; (ii) retrieval — the evidence bundle states its numbers are a
**floor** because `sentence_transformers`/`torch` were absent, so the dense leg never ran and *"retrieval is
FTS-only"*; or (iii) the "confidence has moved" surface that **#14404** owns (`docs/architecture/DECISION-REVERSAL.md`
answers #14404's design question). Each is plausibly higher leverage
per unit of work than connector #4, #5, #6.

**(e) Size.** Seven connectors (Attio, HubSpot, Gmail, Granola, Fireflies, LinkedIn, X) + an ontology pack +
an eval harness + two architecture decisions is **not one epic**. Comparables ship ~60 connectors with
dedicated teams (Onyx). X's API is paid-tiered and LinkedIn's profile/post API is heavily restricted; neither
has a system-of-record to mirror from.

### 1.3 Two findings that cut the OTHER way (the epic gets smaller, not bigger)

**Attio already models exactly what the owner described.** Attio exposes first-class objects
**`Notes`** (rich-text, one parent record), **`Meetings`**, and **`Call recordings`** — the last carrying
*video, audio, **transcript and speaker data**, linked to meetings* — alongside `People`, `Companies`, and
webhooks on data changes. The owner's own sentence — *"Attio is the system of record for putting the raw
data of the meeting recordings"* — is **already supported by Attio's object model**. That has two
consequences:

1. **Granola does not have to be a Tortoise connector.** A Granola→Attio→Tortoise path and a
   Granola→Tortoise-direct path are **both supported by the object model** — but ⚠️ **neither is wired, and
   A7 covers the unmeasured half**: §4.4 established that Attio *has* the objects, not that the owner's flow
   populates them. The claim is "both paths are expressible", **not** "both are live" (an earlier draft said
   *live*, which asserted an integration that was never measured).
2. **"Who owns the truth when they diverge" has a clean answer available**: Attio owns the recording and the
   transcript as the raw artefact; Tortoise owns the derived claims and their confidence. That is a
   *per-object-class* rule, and it dissolves most of the mirror-vs-index question (see §4.1).

**Both recorders expose verbatim transcripts, not just summaries.** The epic's largest stated unknown —
*"we have not tested extraction from meeting recorder notes"* — is smaller than feared on input shape:
Granola has a dedicated **paginated Get Transcript** endpoint; Fireflies returns speaker-attributed sentences
with `[start - end]` ranges. So the extractor's required `list[{role, content}]` **can** be fed. The real
risks are elsewhere (§4.3).

### 1.4 Eisenhower placement

| | Urgent | Not Urgent |
|---|---|---|
| **Important** | **Do now** — Option A's learning-and-truth core: **steps 1–6** (connectedness instrument · one real measurement · extractor door fix · one CRM path · pack modelling · profit test) | **Schedule** — the **four remaining non-social connectors** (HubSpot, Gmail, Fireflies, Granola direct) · the ontology pack *build* · the licensing rollout |
| **Not Important** | — | *(outside the matrix)* — LinkedIn, X and WhatsApp: **out of this epic's scope on the researched ground** (no system of record to mirror), **deferred with a named path** — agent-side capture → the ingest door, **D8, which is OPEN**, not decided. The matrix ranks work **inside** the epic; forcing a deferred item into a quadrant is how earlier drafts kept contradicting themselves (*Delegate* requires urgency; *Eliminate* would deny the path). |

**Justification:** the *input surface* is important — it decides which buyer can get value at all. It is not
urgent in the "ship seven connectors" sense; what is urgent is **the answer to "does this class of data
integrate or merely ingest?"**, because that answer changes what gets built. So urgency attaches to the
**experiment + instrument**, not to the connector fleet.

> **Matrix rule, stated once:** every item sits in exactly **one** quadrant by the definitions quoted above
> (`Delegate` is *Not Important / **Urgent***, so the social pair — which has no urgency — is not Delegate on
> urgency grounds either), and **every step the recommended option ships is routed**. Where an item is *deferred
> with a named path* rather than dropped, the path is named in **D8** — which is an **open** owner question about the
> epic's shape, not a decision already taken.

### 1.5 Profit-growth alignment — the band, with its inputs named

Causal chain: connector surface → the graph holds what the customer's business actually said → an agent
answers a question nobody typed into a repo → a **non-developer** buyer (founder, GTM lead) can get value on
day one → the product is addressable to the "agent memory for the business" market rather than the
"dev-tool memory" market → price point.

**Revenue order of magnitude: `$19–25/month` for one account; `$190–$250/month` at 10 accounts; `$1,250/month`
at 50 pro accounts.** One input is recorded; the other is an **assumption, labelled as one**:

| input | value | source |
|---|---|---|
| price point | free $0 · **solo $19/mo** · **pro $25/mo** · **team $149/mo** | `product/pricing.json` → `tiers.<t>.price_usd_monthly` (**primary**; solo raised to $19 in `a3d20763ab`, *"… and solo at $19 (#11981)"*). ⚠️ The `docs/evidence/2026-10-21-shared-coordination-memory/README.md:80` quote of "solo $9" is **STALE**, and an earlier draft reproduced it while labelling it `pricing.json` — corrected at review |
| realistic tier for a founder with an Attio workspace | **solo ($19) → pro ($25)** — re-anchored on **storage**, not node counts: `pricing.json` records that *"nodes were retired as the customer-facing pricing unit (#4495/#5331)"*, so `max_graph_nodes` is legacy. Included graph storage: solo **77 MB**, pro **102 MB**, team **615 MB**; overage is purchasable on every paid tier (`overage: true`) | `pricing.json` → `tiers.<t>.max_graph_storage_mb` (**recorded**); ⚠️ `billing.storage._included_amounts_status` says the included amounts are *"DERIVED, NOT OWNER-CONFIRMED"*, so the 77/102 MB boundary is approximate. ⛔ **And `tiers.solo` carries `"loss_leader": true`** — the one marker in the primary file that speaks directly to revenue-vs-margin, and the band's floor is that tier. The flag has **no definition and no reader anywhere in the repo** (grepped), so it is recorded here as *observed but undefined*: if it means "priced below cost", the *"storage is billed, so not margin-negative"* reasoning below holds for **pro** but not for **solo**, and that is an owner statement, not an inference this lane can make |
| **billing period** | the band is quoted on the **monthly** rate. `pricing.json` also sets `display.annual_discount_pct: 20` with `display.annual_default: true` (and `tests/test_website_static.py` pins that the pricing page **opens on the annual toggle**), so the default-*presented* rate is **$15.20–$20/account/month** — ~20% below the quoted band. ⚠️ Which mix we actually bill is **not measured**; stated on the monthly rate and labelled as such | `pricing.json` → `display` (**recorded**); the billing mix is **declared unmeasured** |
| **account count** | **10–50 design-partner accounts** | ⚠️ **ASSUMPTION — no source.** This is what lifts the band from tens to hundreds of dollars, and it is the one number only the owner can supply |

So: **1 account = $19–25/month**; **10 accounts = $190–250/month**; **50 accounts at pro = $1,250/month**.
⚠️ **Corrected at review, and the correction had it backwards:** an earlier draft wrote "$10s / $100s" and then
"corrected" those figures — but at the real solo price of **$19** they were **right**, and the "correction"
understated the band's floor by ~2×. The error came from trusting the stale README over `pricing.json`.
**Plan price only — and the revenue lines it omits are listed below.**

**The cost side — and a retraction, because the first version of this paragraph was wrong about it.**

- **inference ≈ 0.2–0.3M prompt tokens per meeting** (§4.3, derived from G10). This scales with **meetings per
  account**, not with seats — the one cost line a connector feed moves directly. It is *unmodelled* against the
  plan price: nobody has costed a meeting yet (A5, `⚠️ hypothesis`).
- **storage is a billed line, not a margin loss.** `billing.storage.dimensions.graph_storage` is a
  **customer-billed overage** (`overage_price_usd_per_gb_month` against a stated `cost_basis_usd_per_gb_month`),
  and `overage: true` on solo/pro/team. So a paid account over its included storage is **billed, not
  margin-negative** — the earlier draft's *"can make a single account margin-negative"* was **wrong** and is
  retracted.

  ⛔ **But there is a live inconsistency between the billing model and the runtime, which this epic records
  rather than diagnoses:** `pricing.json` says paid tiers *buy* storage overage, yet this account — on **pro**
  (102 MB included) — is over its allowance at **both** readings taken minutes apart: **354 MB** at the health
  probe and **391 MB** observed *at the refused write itself*. `tortoise_health` reports writes **refused** at a
  *"153 MB measured"* hard stop with `QuotaExceededError`. Either the hard stop ignores `overage: true`, or the health
  error describes the free/anon rule while the account behaves as though it were that class. **B2 blocks this
  epic's write-back because of it.** Named so nobody re-derives it, and owned outside this epic.

- **Write-op overage — checked, and it contributes nothing at the volume this document itself names.**
  `billing.overage_price_per_10k = 5.0` looks like the most connector-sensitive revenue line, and an earlier
  draft called it that. ⛔ **But the same file sets `tiers.<t>.included_write_ops_per_month` at 10,000 (solo) /
  50,000 (pro) / 200,000 (team)** — so "a connector fleet producing thousands of Points a month" is **inside
  the included allowance and generates $0 of overage**. Above the allowance the rate is $5 per 10,000 writes
  (≈$0.0005/write), which is **immaterial against a $19–25 plan**. So this line is **allowance-gated and
  negligible**, not "unbounded", and the band correctly excludes it. **Corrected at review** — the earlier
  framing inflated the epic's most direct revenue mechanism from ~$0 to *"unbounded"* when it is neither.

⛔ **Read the gate line as:** *"$190–$250/month plan revenue at 10 accounts, **plus** negligible allowance-gated write-op
overage, **minus** unmodelled per-meeting inference cost, against a storage allowance this account has
already exceeded and that currently refuses writes."* That is a revenue-and-risk statement, **not** a profit
figure. The two numbers that would close it are **per-meeting token cost** (measured in Option A step 2) and
**per-account meeting volume** (measured by the step-4 connector's own ingest — *not* by step 6, which is a
usefulness test and measures no volume). **What would move the band a decade is not more connectors** — it is
whether the connector surface changes *who can buy*, which is exactly what the falsifiable proxy tests.

⚠️ **hypothesis:** a single founder-shaped account with an Attio workspace gets value from Tortoise with
**zero** repo input.

#### Required Evidence

| for | confirm | refute | where it is tested |
|---|---|---|---|
| the founder-account hypothesis | one design-partner account answers **five questions about its own business** through Tortoise with no repo connected, reviewed and judged useful by the person who asked them | the account can only answer questions about code/tickets, or the five questions need a human to assemble the answer from the CRM by hand anyway | **Option A step 6** — it is a named, droppable-by-nobody step in `SCOPE-PROPOSAL.md` §2, not just a sentence here |
| the per-meeting cost estimate (§4.3) | one real meeting measured end to end: prompt+completion tokens, chunk count, wall-clock, and the instrument's score | measured amplification **materially below** the estimated ≈20–30× (which would *weaken* the cost objection), or so far above it that a single meeting is uneconomic | Option A step 2; blocker **B5** |

### 1.6 Align decision

## Strategy Alignment Decision

**Feature:** Epic #14934 — connect meeting recorders, CRM, email and social into Tortoise
**Decision:** **PROCEED — narrowed.**

> **Routing note (corrected three times at review).** `epic-align` Step 5 routes
> `DEFER`/`ELIMINATE`/`REDIRECT` as *"the pipeline stops here — do not proceed to research"*; only `PROCEED`
> hands off. The verdict reached is **`PROCEED`**, argued directly rather than post hoc:
>
> 1. **The epic proceeds.** Nothing in the research says *don't connect the sources*; it says *narrow which,
>    and build the instrument first*. A narrowing is the Scope stage's own job — otherwise every Align that
>    reduces scope would terminate the pipeline.
> 2. **§2 restates the problem; it does not reject it.** ⚠️ An earlier draft of this note argued *"had the
>    verdict been a reframe, §2 would not be titled 'The reframed problem'"* — which **refuted itself**,
>    because §2 carried exactly that title. §2 is retitled **"The narrowed problem statement"** and states
>    explicitly that it tightens the success criterion of the same epic rather than proposing a different one.
>    **If you read the narrowing as a reframe, the honest verdict is `REDIRECT`, and Step 5 then says Align
>    stops here — say so and I will re-run this as a stop-only Align rather than defend the label.**
> 3. **No departure is claimed, and none is hidden.** Because the verdict is `PROCEED` and §2 restates within
>    the epic rather than rejecting it, no recorded rule is departed from, so there is nothing to file as an
>    `OVERRIDES:` line. An earlier draft said both *"no rule is departed from"* **and** *"treat this as a
>    declared departure, say if you want it filed"* — those cannot both be true, so the second sentence is
>    deleted rather than softened.

**Alternatives considered:**
1. **Ship the seven connectors as listed** — rejected: it scales a connectedness step measured failing
   (§1.2a), and requires a connector contract that does not exist (§1.2b). **Six of the seven are not needed to
   learn the answer** — the recommended Option A needs only Attio, because it reaches meeting transcripts
   through the CRM (§4.4). An earlier draft said "five", which contradicted the recommendation's own premise.
2. **Defer the epic; fix the extractor first — a genuine rival, treated as one.** An earlier draft rejected
   this twice, and **both rejections were wrong**; the second is recorded so the mistake is not repeated:
   - *Rejection 1 (strawman):* "the contradiction defect cannot be tested for real until real meeting-shaped
     input exists" — false; #14592's corpus **is** five meeting transcripts and G1 **was** measured on it.
   - *Rejection 2 (also false):* "the structural arm is a same-capture limitation that **only a second source
     exposes**, and a CRM roster needs a connector" — false on both halves. `REPORT.md` §1 records *"five
     documents, **one capture each**"*, and the lost NAND was **doc-05 → doc-01**, a cross-document,
     **cross-capture** edge. The structural arm was therefore already exposed by two ordinary documents in
     the existing corpus; a CRM record adds a *different kind* of second source, not the first exposure. And
     a person/company roster is obtainable from a **one-off Attio export** — no connector required (the plan
     hand-labels a gold set anyway).
   - **So what actually separates them?** Very little — which is the honest finding. **Option A's steps 1–3
     _are_ fix-first** (instrument, one real measurement, extractor door fix). The only difference is whether
     the same epic also connects a CRM. Surviving grounds: **volume and realism** (five synthetic documents,
     one capture each, is a toy — how the structural arm behaves across *many* captures is unmeasured), a
     **maintained** rather than ad-hoc roster, and the fact that **the connector contract is itself unbuilt and
     needs testing**. None is decisive against a pure fix-first pass.
   ⇒ **Fix-first is offered to the owner as a real alternative, not buried as a rejected one** — see
   `SCOPE-PROPOSAL.md` §2, *"Option A-minus (pure fix-first)"*. Presenting it as rejected was the
   post-rationalisation this criterion exists to catch.
3. **Attio-as-hub — build ONE CRM connector and let the CRM do the fan-in** — genuinely attractive, and it
   is a *candidate scope*, so it belongs in the Scope proposal rather than being pre-decided here (§2 of the
   proposal).
4. **Do NOT build social connectors; capture social with an AGENT instead** — ⛔ **revised on the owner's
   input (2026-12-01, relayed at the gate):** *"twitter and linkedin could be fed not by tortoise itself but by a
   scraper like DMeer that evolves to be able to fetch conversations from X, linkedin, and whatsapp."* That
   dissolves the ground an earlier draft rested on. The objection was **API access** (X paid-tiered, LinkedIn
   restricted) — and an agent-side capturer removes Tortoise from the API question entirely, exactly as
   Attio-as-hub removed Granola from it. So the social pair is **not eliminated: it is deferred with a named
   path** — an agent-captured ingest door — and **WhatsApp joins the same class**, which the epic never listed.
   ⚠️ What the owner's route does **not** remove is the *ingest* question: provenance, consent, erasure and
   ToS exposure on the captured content still land somewhere, and the research's tombstones/erasure findings
   (§4.1) apply to a scraped conversation exactly as they do to a mirrored record. **Legal exposure sits with
   the capturer; data-governance obligation does not leave with it.** This is now **D8**.
   ⛔ **The earlier draft said "no measured demand", and that claim does not survive checking:**
   `tortoise/demand.py::demand_tile_inventory()` accepts only `DEMAND_DECLARED_TILES`
   (`github_issues`, `github_documents`, `agent_sessions`) plus keys in `config/connector_manifest.yaml`.
   LinkedIn and X are in **neither**, so a click naming them is **rejected by construction** — the absence of
   a demand record is a property of the instrument, not a finding about the market. (The same "a tool that
   cannot answer its own question" pattern the house rules name.) The honest options are to register the
   tiles so the demand becomes recordable, or to defer on the grounds that *are* measured. **Deferred from this
   epic's scope with a named path (D8)** — not eliminated, and not built as Tortoise connectors.

**Profit impact:** market-access argument, no fabricated figure; falsifiable proxy in §1.5.

**Eisenhower placement:** *Important / Not Urgent* for the fleet; *Important / Urgent* for the narrow
slice — see §1.4.

**Key assumptions:**
- **A1a** meeting **transcripts** are retrievable via API, with timestamps — confidence **low** ⚠️ single-source — *verify when a second independent category is read*
  (**one category: vendor documentation** — two vendors is still one category; the ladder's *Medium* row needs
  two **different** categories). ⚠️ **Corrected twice at review:** the first draft said `high`; the second said
  `medium`. Neither is earned by one category. The claim is nonetheless well-founded — two vendors documenting
  an endpoint that exists is about as good as single-category evidence gets — which is why the *substance* is
  relied on and the *tier* is reported honestly.
- **A1b** the **speaker identity** in that transcript resolves to a *person* — confidence **low**. What both
  vendors document is that a **label** exists; Granola returns `"Me"/"Them"` or `"Speaker A"` for phone/watch
  (⚠️ single-source), which is not a person. The decision's "who committed to what" thesis and the
  instrument's entity-resolution reference set both rest on **A1b**, not A1a — so **A1b is a live risk**.
- **A2** the existing extractor runs on a transcript without a new pipeline — **medium** (input shape
  matches; but timestamps are dropped, no title/uri field, and provenance reconstruction is measured
  failing).
- **A3** mirroring is the right architecture — **low**: the field converges on *hybrid*, and the owner asked
  for re-examination rather than assumption (§4.1).
- **A4** `packs/marketing` extended suffices — **low**: 89 lines vs `dev`'s 286, **zero `eventKinds`** and no
  `extraction` block; a conversations/CRM domain is event-shaped (call held, stage changed, email sent).
- **A5** per-meeting cost is acceptable — ⚠️ **hypothesis**, matching §8: the figure is **derived** from our own single measured run's per-chunk S2/S4 costs, so no amount of *reading* resolves it. **The remedy is a measurement** (B5; Option A step 2), not a second source category — an earlier draft tagged it `low ⚠️ single-source`, which sends the reader to the wrong remedy. The figure itself is **≈20–30× amplification, not 128×**.
  128× is the *small-corpus* figure (a 1,160-token corpus measured against a fixed per-chunk overhead); this
  document's own §4.3 arithmetic yields 0.2–0.3M prompt tokens for a ~10–13k-token meeting, i.e. ≈20–30×.
  The earlier draft used 128× as though it were a per-meeting ratio, which **overstated the cost side of D1
  by ~4–6×** (128/30 = 4.3; 128/20 = 6.4) and biased the analysis toward "don't mirror". A first
  correction said "5–8×", which was itself wrong; corrected here. See §4.1 item 3.
- **A6** the connectedness step works — **low, and measured against it** (G1/G3/G4/G9; and G1 has a
  **structural** arm, §1.2a).
- **A8** ⛔ **a design-partner account exists, will answer five questions about its own business, and a person
  will judge the answers — confidence: UNVERIFIED.** Step 6 (the epic's only profit falsification) has no other
  input and no fallback named in an earlier draft. **Fallback:** the **owner's own founder-shaped Attio
  workspace** — which is precisely the shape §1.5's hypothesis names, so the test can run at n=1 on this box.
  ⚠️ Same class as A7 and it was missing for the same reason.
- **A7** ⛔ **the owner's existing Granola→Attio flow actually writes meeting transcripts and speaker data
  into Attio's `Call recordings` / `Meetings`, and keeps running — confidence: UNVERIFIED.** What §4.4
  established is that Attio *has the object types*; nothing was measured about whether the flow populates
  them. **This assumption is load-bearing for Option A steps 2 and 4, for D1b, and for all of Option C**,
  and it was missing from an earlier draft. If the flow does not populate transcripts, step 2 (the hard gate)
  has no input and the recommendation has no data path. ⚠️ **Verify before step 2** — a single Attio API read,
  not a research question.

**Recommendation:** keep the epic and run the workflow, but at **one-vertical-slice scale with the eval
instrument built first**, and **defer** LinkedIn/X/WhatsApp with a named ingest path (D8) — not eliminate. The owner's own research asked for
re-examination; that re-examination (§4.1) does **not** support "mirror everything", it supports "mirror
claims, read through for authority" — and that difference is the scope question.

**The earlier research this rebuts — cited, so both sides are checkable.** The position is quoted verbatim in
Epic #14934's own body, in the owner's words: *"I saw some research of how mirroring stuff to the graph was
better than agents querying independently the different systems of record and databases (slack, CRM, meeting
notes, etc.) but i'd like some research on that."* That body quote is the artefact. ⚠️ **The underlying
research itself is not in the repo and not in the graph** (the graph read was degraded — see PREFLIGHT), so
§4.1 rebuts the *paraphrase as the owner recorded it*, not the original study. If the original argued
something narrower, §4.1's rebuttal may be attacking a position nobody holds — **and D1 turns on it**, so the
owner should say if that is the case.

---

## 2. The narrowed problem statement

**This restates the problem inside the same epic. It does not reject the epic** (see the routing note in §1.6).

> **Premise Labs is trying to let an agent answer questions about a business from that business's own
> conversations and records, but the graph can only be fed from developer surfaces today and the step that
> would make conversation-derived claims trustworthy across sources is not yet measured working — which
> results in a memory of code and tickets, sold to developers, for a product whose value depends on what
> was said in a meeting.**

The reframing matters because it moves the success criterion from *"did the connector import"* to
*"did the imported claims cohere"*, and that is the criterion the epic itself names.

---

## 3. Internal findings — the measured starting position, corrected

The epic body's table is accurate. These are the facts it did not have.

| # | finding | evidence |
|---|---|---|
| I1 | **No connector contract exists** — three duck-typed classes, no base class / Protocol / record type | `tortoise/connectors/` has 4 files; no `ConnectorResult`; only `class GitHubConnector:` etc. |
| I2 | **No cursor, retry, rate-limit, or tombstone** in any connector | Slack `except (ConnectionError, TimeoutError, OSError): pass`; GitHub `if result.returncode != 0: return []`; lookback `days: 7 / 30` |
| I3 | **No ACL / permission model** in the contract | single org token per connector; nothing per-user |
| I4 | **The loader has no gate** — `active` is a truthy skip, then `importlib.import_module(cfg["module"])` on an arbitrary dotted path; no licence/entitlement/signature/tenancy check | `tortoise/connector_loader.py` (**74** lines) |
| I5 | **The loader is called only from tests** | no SDK / MCP / hosted-API caller in-tree |
| I6 | **The shipped manifest raises on load** — `supabase_org` `active: true`, module `connectors.supabase_org` resolves to nothing; `github` is constructed first, then the whole load is discarded | `config/connector_manifest.yaml:57-61`; no top-level `connectors/` dir. Corroborated by graph point `pt_6eb9dbbe09aa834cac032e91e9d1dddff6958ccebe8757fa64483276f123fe` (the tiles themselves are inert by design) |
| I7 | **The extractor's only door is a chat log**: `conversation: list[dict]` + optional `session_date`. No title, no source URI, no per-turn timestamp; non-list input is not type-checked (a `str` would raise `AttributeError`) | `extractor_v2.py:15168` |
| I8 | **Chunking is `chunk_size=50` turns**, each chunk its own S1 call; per-chunk failure is non-fatal | `chunk_transcript(edus, target=50)`; framing is literally `"{index}: {role}: {text}"` |
| I9 | **Turn caps disagree**: `SessionRequest.conversation` `max_length=1000` (Pydantic) vs the handler's `MAX_SESSION_TURNS` → a payload the model accepts can still `400` | `hosted_api.py:22959`; `session_import/parsers.py:75` |
| I10 | **Nothing measures connectedness.** `battery/` probes measure deliberation; `tools/pack_relation_census.py` grades **manifests**; every `orphan` grep hit is process residue; `edge density` exists only as an EP down-weighting term | see §4.5 |
| I11 | **`packs/marketing` has zero `eventKinds`** and no `extraction:` block; `dev` has 6 eventKinds, **12** relations, and an `extraction` block | `packs/marketing/manifest.yaml` (89) vs `packs/dev/manifest.yaml` (286) |
| I12 | **A pack's `extends` is fixed to `core`** — packs cannot extend other packs; the only cross-pack mechanism is references + a diagnostic-only `depends_on` | `pack_registry._validate`: `ontology.extends must be 'core'` |
| I13 | **Pack connectors are declarative and unvalidated** — `packs/project-management` declares `entrypoint: connector.py::GitHubConnector` and its directory holds only `manifest.yaml` | `pack_registry.list_connectors()` reads a key; nothing imports it |
| I14 | **Zero residue for Attio/HubSpot/Gmail/Granola/Fireflies/LinkedIn/X.** The only substantive hit is a prior **decision against** Gmail polling: *"polling a personal Gmail inbox (Gmail API + OAuth) is fragile (auth scope, personal-inbox noise)"*; *"Email v1 = dedicated address the founder forwards unknowns to"* | **two artefacts, and they differ:** the *decision* line is `docs/scoping/2026-09-06-2409-inbound-channel-scoping.md:61` → *"Gmail-API polling of the personal inbox fragile"* + *"Email v1 = dedicated address the founder forwards unknowns to"*; the fuller sentence *"polling a personal Gmail inbox (Gmail API + OAuth) is fragile (auth scope, personal-inbox noise)"* is the **research finding** at `docs/research/2026-09-06-2409-inbound-channel-sota.md:117`. Corrected at review — an earlier draft cited the parenthetical to the scoping file, where it does not appear |

**I14 is load-bearing for scope**: an earlier recorded position already argues *against* Gmail IMAP/OAuth
polling of a personal inbox. Any Gmail connector in this epic must engage with that position — not quietly
overturn it.

---

## 4. External findings

### 4.1 Mirror vs index — what the field actually does, and where the earlier research does not apply

**Field convergence (2025–26): HYBRID, not "mirror everything".** AI memory products ingest and normalise
selected SaaS content into a searchable index / vector store / temporal knowledge graph **for the retrieval
path**, while treating CRM, email, ticketing, identity and permissions as **authoritative for sensitive or
mutable facts** at answer time. Zep's Graphiti is explicitly a *synchronised memory layer* over conversational
**and** structured business data; Microsoft's architecture post separates memory / retrieval / validation /
retention from authoritative systems and recommends **read-time validation for high-risk facts**; the IETF
Agent Memory Architecture draft specifies scope, provenance, lifecycle, authorization and **immutable
deletion tombstones**; enterprise write-ups insist memory must *inherit* source-system security and that
erasure must propagate into **derived embeddings**. Confidence: **high** (multiple independent categories).

**Where the earlier research ("mirroring is better than agents querying independently") does not apply to
our case** — this is the part the owner asked for:

1. **It is an argument about the retrieval path, not the authority path.** It compares *fan-out latency,
   entity re-resolution per query, and cross-source context* against *a pre-resolved graph*. It says nothing
   about **authority**, **deletion**, or **ACLs** — which is where the real cost of being wrong lives for
   customer data. So it is **correct about how to answer** and **silent about what to trust**.
2. **Its regime was append-mostly documents.** A code file or a doc, mirrored stale, is harmless. Meeting
   recordings and CRM records are **mutable, deletable and access-controlled**, and the dominant published
   failure mode in that regime is *"a deleted or revoked document remains retrievable through its embedding"*
   — a compliance and permission-leak defect, not a quality one.
3. **It predates our measured economics.** Mirroring a *conversation corpus* is a different cost regime from
   mirroring a repo: a real meeting works out at **≈20–30× token amplification** (derived in §4.3), not the
   **128×** that gets quoted. 128× is the *small-corpus* figure — a fixed per-chunk overhead measured against
   a 1,160-token corpus. ⚠️ **Corrected at review:** an earlier draft used 128× as if it were a per-meeting
   ratio, which **overstated the cost side of this argument by ~4–6×** (128/30 = 4.3, 128/20 = 6.4 — a first
   correction said "5–8×", which was itself wrong) and pushed the analysis toward "don't
   mirror". The cost asymmetry between mirroring claims and mirroring a repo is real; it is ~20×, not 128×.
4. **It assumes the mirror resolves disagreement.** Our own measurement says ours currently does **not**
   (G1: `supersessions: 0`; G3: refuted claim returned first). The pro-mirror argument is *exactly the
   capability that is measured missing* — which is why this is the epic's central risk, not a settled input.

**What the four decision-relevant scenarios each look like:**

| scenario | mirror into graph | fan-out at read time |
|---|---|---|
| **sources disagree** | disagreement is *visible and resolvable* — two claims, one NAND, one supersession. **Only shape that can carry the product thesis.** Costs: the NAND path must actually work (measured broken today). | disagreement is *invisible* — the agent reports whichever source it called last or scored highest, with no trace that another source said otherwise |
| **record deleted upstream** | must propagate into **derived** artefacts incl. embeddings; needs tombstones. **Our contract has no delete path at all.** Dominant published failure: resurrected documents / erasure violations | deletion is free — the record simply is not there. **This is fan-out's one decisive win** and it is a compliance win, not a quality one |
| **mirror stale** | needs validity intervals + verification time + freshness-triggered revalidation. **Tortoise is genuinely ahead here**: `validFrom/validTo`, CORRECTS chains, `tortoise_get_historical_knowledge` | always current; pays latency and gets a different picture on every call (non-reproducible answers) |
| **permissions** | must mirror the ACL too, or leak across users. **No ACL in our contract.** | inherits the caller's permissions for free |

**Adversarial angle (sought deliberately):** the published failure taxonomy for a second copy is dual-write
divergence, CDC lag, retry-induced version skew, backfill cost, tenant-by-tenant schema drift when the SaaS
API changes, soft-deleted rows still active in the derived store, and stale-ACL leakage. Confidence: **high**
(independent categories). **These are all costs the connector contract must carry, and today it carries none
of them.**

**Adoption gate — finding 4.1:** `owner question`. No recorded decision is contradicted (the owner's research
is *inspiration he asked to re-examine*, not a ruling), so this is not an adopt-on-convergence case either:
the convergence is about *architecture*, and what Tortoise should do is a product decision with a cost on each
side. **This is decision D1 in the scope proposal.**

### 4.2 Connector licensing — verified, and the real question is "which layer is the moat"

**The owner's recollection is confirmed.** Supermemory: **SDKs, MCP server, plugins and integrations are
MIT/Apache-2.0 public; the memory engine, the hosted connector infrastructure, the OAuth flows and the hosted
control plane are proprietary.** Self-hosted deployments reportedly do not get connector parity, and the
downloadable server binary is built from a separate non-public codebase.

**Confidence, split by what the evidence can actually carry** (corrected at review — the two halves were
previously bundled under one tag):

- **"Supermemory's SDKs / MCP server / plugins are MIT-licensed, and its connector runtime, OAuth flows and
  hosted control plane are not open source"** — **low** ⚠️ single-source — *verify when a second independent category is read* on the ladder's **count** axis (the repo
  `LICENSE` + the vendor's own about page are **one** category, and the three secondary analyses are readers
  of the same artefacts, not a second). **Authority caveat, recorded separately:** those artefacts are
  *primary for what the vendor ships and open-sources*, so the substance is strong even though the count is
  one. ⚠️ Verify with a second, artefact-independent category (an independent integrator's self-host report).
- **"self-hosted deployments lack connector parity"** — **low** ⚠️ single-source — *verify when a second independent category is read* — secondary analyses only, none of
  which self-hosts the runtime to check. That is the part of the owner's recollection this pass **confirms
  least**.

**Field rationale converges on a thin/thick split:** open the **thin** layer (SDK, MCP, plugin manifest,
schemas) to remove integration friction and drive adoption; keep the **thick** layer (OAuth broker, sync
engine, retry/backfill, rate-limit handling, per-tenant credentials, API-change maintenance) proprietary —
because that is simultaneously where the **operational cost** and the **commercial moat** live. BUSL is
described as a middle path: public source, production restrictions for a period, automatic conversion.
Confidence: **medium** ⚠️ emerging for the thin/thick **split** (vendor-practice analyses + a licence reference
= two categories). The specific claim that **"BUSL is the middle path"** is **low ⚠️ single-source — verify
when a second licence-practice source is read**: one licence-specific source, and the licence text itself is
authoritative only for *what the licence says*, not for whether the practice works.

**Where this meets OUR recorded position.** `LICENSE` is **BUSL-1.1** covering *"Tortoise — the Tortoise
epistemic graph engine (all versions)"*, with:

- **Additional Use Grant:** production use for your own organisation's internal purposes **iff** annual
  revenue ≤ **US$5,000,000**; explicitly **does not permit** (a) *"offering the Licensed Work, or a
  substantially similar product, to third parties as a hosted or managed service"*, or (b) use of the hosted
  service under these terms.
- **Change Date:** four years from publication. **Change License:** **MPL-2.0.**
- Stated plainly in the licence: *"not an Open Source license"*.

The position is recorded, and it is protective in a specific way: **it already forbids the hosted-competitor
case.** That matters for the connector question, because it means opening connectors *under the same BSL*
gains adoption without giving away the thing the BSL protects.

**Cost in each direction:**

| option | what it costs | what it protects | risk |
|---|---|---|---|
| **A. Connectors stay inside the same BSL** | ~0 — one licence file already covers the repo; contributors can add connectors | the engine; and the licence's protective intent applies to connectors too | none material. **Consistency is the whole argument** |
| **B. Connectors proprietary / out of the repo** | a **second** licence artefact for the repo, a CI check to enforce the boundary, a contributor answer nobody owns, and a split-brain `config/connector_manifest.yaml` whose entries point at code that is not there | the connector fleet as a moat (supermemory's bet) | the repo becomes mixed-licence while `LICENSE` still says *"all versions"* — an inaccuracy nobody will notice until a contributor relies on it |
| **C. Connectors under a permissive licence (MIT/Apache) alongside the BSL engine** | same as B | adoption only | ⛔ **silently reverses the recorded BSL position for that layer.** The BSL grant forbids a substantially-similar hosted service *precisely so* a permissive re-use cannot undercut it; an MIT connector library next to a BSL engine hands a competitor the connectors with a clean licence. **This is not a candidate** — it is a reopen, argued in front of the owner |

**Adoption gate — finding 4.2:** `reopen` if anyone proposes C; `owner question` between A and B. The question
is not "open or closed" — it is **"which layer is the moat?"** If the moat is the graph + extractor (which the
BSL asserts), A is correct and cheapest. If the moat is the connector fleet, B. **This is decision D2.**

### 4.3 Meeting-recorder notes — what is actually in them (the largest unknown, now much smaller)

| product | saved artefact | raw transcript via API | speaker attribution |
|---|---|---|---|
| **Granola** | structured AI note — summary paragraphs + action items — with the underlying transcript retained | **yes** — dedicated paginated **Get Transcript** endpoint; note can optionally include it | **yes when available** — participant display names in supported meeting apps, otherwise `"Me"/"Them"`, and **anonymous diarization (`"Speaker A"`) for phone/watch** |
| **Fireflies** | AI summary/action items + transcript | **yes** — transcript tool returns detailed utterances | **yes** — speaker name per sentence, formatted `[00:05 - 00:08] Speaker: text` |

Confidence: **low** ⚠️ single-source — *verify when a second independent category is read* — two vendors, but a **single source category**
(vendor documentation); no independent category was obtained. (An earlier draft said `medium`, which the
ladder reserves for **two** categories — the same count error it claimed to have fixed elsewhere.) Two vendors
agreeing that an endpoint exists is good evidence that it exists; it is not corroboration across categories,
and it settles nothing about speaker **identity** (A1b).

⛔ **`"Speaker A"` is ⚠️ single-source.** The anonymous-diarization behaviour is documented **by Granola
alone** — for phone and watch recordings — and it is **unverified for Fireflies**. §1.2(c) and §4.3 item 2
lean on it, so it is tagged where it is used and carries the standing note: *verify when a second recorder's
docs are read.*

**So: neither recorder restricts us to a summary.** The extractor's `list[{role, content}]` door can be fed
from a real transcript. **`A1a`** is settled in our favour; **`A1b` is not** — speaker identity resolving to a *person* stays **low**, and that is the half the "who committed to what" thesis rests on (D5).

**What is now the real risk — three named items, none of them on the epic's list of six questions:**

1. **The extractor throws away the recorder's structure at the door.** Timestamps exist upstream and are
   **not read at all** by `extract_session_v2`; there is no title, no source URI, no per-turn speaker
   identity. Everything downstream is reconstructed from `session_id` + `session_date` + **quote matching
   against turn text** — and the measured run shows that reconstruction failing verbatim:
   *"point '…' has no resolvable source turn (no quote match)"* and *"resolved to turn 3 by the token-overlap
   band, not a verbatim anchor — it carries no source span"* (G11). **A meeting has the richest provenance of
   any source we will ever ingest and we are currently discarding all of it.**
2. **Anonymised diarization is an entity-resolution problem, not an ingestion one.** `"Speaker A"` cannot be
   attached to a `:Subject`. The claim lands with no owner, and *who committed to what* is the thing a
   CRM-adjacent memory exists to answer. When labels are participant names this is free; the API does not
   guarantee it. **This should be an explicit scope question, and it is not in the epic's six.**
3. **Cost, and this is an estimate, not a measurement.** Measured: **148,839 tokens for a 1,160-token,
   34-turn, 5-document corpus (128×)**, with 19 LLM calls, S2 at 50,119 prompt tokens and S4 at 68,544 for
   5 documents ≈ **23.7k prompt tokens per document per chunk**. A one-hour meeting is roughly 8k–10k words
   ≈ 10k–13k tokens and several hundred turns → at `chunk_size=50` that is **~8–12 chunks**, so the S2+S4
   legs scale to roughly **0.2–0.3M prompt tokens for a single meeting**. Extrapolated from the measured
   per-chunk costs; **it must be measured on one real meeting before any connector work is planned.**
   Also `I9`: a long meeting may exceed `MAX_SESSION_TURNS`, which breaks "one meeting = one session = one
   `:Source`" and would split a meeting into several Sources with no edge between them.

**Adoption gate — finding 4.3:** `adopt` the constraint that timestamps and speaker identity must be carried
through the door rather than reconstructed. This is not a change to a recorded decision; it is the evidence
that the current door is lossy. It **does** touch the extractor's entry signature, so it is a scope input.

### 4.4 Attio (and what is *not* verified about HubSpot)

**Attio, verified:**

- Objects exposed: **`Notes`** (rich-text, **exactly one parent record**), **`Meetings`** (`GET /v2/meetings`;
  synced from calendars, created manually, or added by integrations), **`Call recordings`** (*video, audio,
  **transcript, speaker data**, linked to meetings*), `People`, `Companies`, `Lists`, `Comments`, `Tasks`,
  `Files`, `Webhooks`.
- **Notes attach via their single parent record** — `POST`/`PATCH /v2/notes/{note_id}` with the person or
  company as parent — **not** via a HubSpot-style separate engagement-association object.
- **Webhooks** exist (`GET /v2/webhooks`) and can listen for record updates.
- Confidence: **low** ⚠️ single-source — *verify when a second independent category is read* · **authority caveat:** the vendor's own reference is primary for its own
  product, so the substance is strong at one category. (An earlier version printed `high` here while §8
  printed `low` for the same claim — the §4.4 copy was simply not updated when the authority axis was
  demoted to a caveat. Corrected.)

**Consequence for the epic:** the fan-in the owner described is already expressible in Attio. **A single
Attio connector reading `Meetings` + `Call recordings` + `Notes` + `People` + `Companies` reaches the same raw
material as a Granola connector plus a CRM connector** — with Attio as the system of record for the raw
artefact, which is the ownership rule the epic is looking for. That is option C in the scope proposal.

**HubSpot: not verified by this pass.** The Attio query did not return HubSpot documentation, so the shape of
HubSpot's notes/engagements/meetings objects and its separate webhooks API is **declared unverified**, not
asserted. It does not change any recommendation here (HubSpot is deferred in every option), but it must be
researched before a HubSpot connector is scoped.

### 4.5 What "properly integrated" is measured by — the eval answer

**Field answer, and it is a clean split.** Memory benchmarks — LoCoMo, LongMemEval, MemoryAgentBench,
AgentMemBench, AMA-Bench — measure **retrieval and answer quality** (Recall@k, MRR, nDCG, answer F1,
faithfulness, footprint, latency) and **selective forgetting / test-time learning** at most. **None of them
measures whether the constructed graph is well connected.** Knowledge-graph *integration* evaluation is a
**separate** literature with its own metrics: entity-resolution precision/recall/F-measure, duplicate and
merge-error rates, **orphan-node rate**, connected-component statistics, degree and **edge-density
distributions**, **cross-document linkage precision/recall**, and relation completeness — plus the warning
that *unresolved duplicates inflate graph size and reduce semantic quality*. Confidence: **low** ⚠️ single-source — *verify when a second independent category is read* — and the honest count is **one category, not two**: both sides are **academic
literature** (a KG-integration evaluation paper; the benchmark papers' own scope statements), which the ladder
treats as a single source type. ⚠️ **Corrected twice at review:** the first draft wrote `high`; the second wrote
`medium` while its own parenthetical counted "two categories" that were really one. The distinction it draws is
still correct and still the basis for Q6 — it is just not corroborated across categories yet.

**Internal answer: nothing we have measures connectedness.** Restated because it decides the scope:
`battery/` probes grade *deliberation* (and its judge explicitly **bans** graph vocabulary —
`\b(?:graph|edge|edges)\b` — because count-talk leaks arm identity, which is correct for its purpose and means
it cannot grade this); `tools/pack_relation_census.py` grades **manifests**, and its `UNMEASURED` convention
("a cell this tool cannot measure reads `UNMEASURED` with the issue that owns it — never `0`") is the
convention to copy; every `orphan` grep hit is process residue; `edge density` appears only as an EP
down-weighting term in `tortoise/weights.py`.

**So the instrument does not exist and its metrics are nameable today.** That is the answer to the epic's
question 6, and it is the reason the eval belongs **before** the connectors. Concrete rubric in
[`SCOPE-PROPOSAL.md` §4](./SCOPE-PROPOSAL.md).

**Adoption gate — finding 4.5:** `adopt` — no recorded decision is reached, the field converges, and the
`UNMEASURED`-never-`0` convention is already ours.

---

## 5. The epic's six questions — what research answers, and what it cannot

| # | question | status after research |
|---|---|---|
| 1 | **Mirror or index?** | **Answered as a *shape*, not a verdict** (§4.1): the field converges on hybrid — mirror *claims + provenance + dates* for the retrieval path, read through for authority until ACLs are mirrored. The owner's earlier research is correct about the retrieval path and silent about authority, deletion and ACLs. **Still the owner's decision** (D1), because it determines whether Tortoise may answer "what is the deal stage" without lying |
| 2 | **What is the unit of extraction from a meeting?** | **Partly answered, and a new unknown found** (§4.3): a verbatim transcript with speaker labels and timestamps is available from both recorders, so the unit *could* be the turn. But our door drops timestamps, has no title/URI, and reconstructs provenance by quote matching — measured failing. And anonymised diarization makes some turns unattributable. **Requires one real meeting measured** |
| 3 | **Who owns the truth when they diverge?** | **Answerable, and clean** (§4.4): Attio already has the objects — `Call recordings` carries transcript + speaker data, linked to `Meetings`. Attio owns the raw artefact; Tortoise owns derived claims and their confidence. This is a *per-object-class* rule and it is the substance of D1 |
| 4 | **Connectors: open or closed?** | **Answered as a decision shape, not a decision** (§4.2): confirmed supermemory keeps the connector runtime closed and the SDKs open; the field splits thin/thick. Our BSL already forbids the hosted-competitor case, so BSL-covered connectors gain adoption without giving away the moat. **Owner decision** (D2) — it is `which layer is the moat`, a business call |
| 5 | **Ontology: extend `packs/marketing`, or a new pack?** | **Not answered — and the epic's framing is probably wrong.** `marketing` is 89 lines with **zero `eventKinds`** and no `extraction` block; a conversations/CRM domain is *event-shaped* (call held, stage changed, email sent) and needs entity vocabulary the marketing pack has no slot for. Also: packs **cannot extend packs** (`extends` is pinned to `core`), so "extend marketing" is not mechanically available — only references + `depends_on`. **This needs one concrete modelling exercise against a real meeting before either option is chosen** |
| 6 | **How do we measure that the data is *properly integrated*?** | **Answered as a method — on one category of evidence** (§4.5): not with a recall number. A **connectedness rubric** — linkage rate across sources, orphan rate, entity-resolution rate, contradiction-surfaced rate, provenance-anchor rate, answer-integrity — drawing on the KG-integration literature, using our own `UNMEASURED`-never-`0` convention. **This instrument does not exist and must be built first** |

---

## 6. Contradiction test and adoption gate — results

Run **before** the scope proposal, on the four items the brief named.

| ref | what it is | does it bite? | outcome |
|---|---|---|---|
| **#4282** | MCP/SDK surface changes are owner-approved | **yes, hard** | `load_connectors()` is called **only from tests** (`I5`). Making connectors *usable* therefore implies a **surface decision** — a new MCP tool, a hosted route, a config-only path, or an SDK method. **None may be presented as settled.** This is **D3**, and this lane does not choose it |
| **BSL** | extractor + engine are BUSL-1.1, `≥` no hosted-competitor grant, MPL-2.0 in 4 years | **yes** | A permissively-licensed connector library beside a BSL engine is a **reopen, not a candidate** (§4.2 option C). Options A and B both stay inside the recorded position. **D2** |
| **#5013 / §4.4** | a document is a `:Source`; `documentKind` is a genre on the **KIND** axis | **yes** | A meeting transcript is a **`:Source`** — exactly as `agentSession` already is — **not** a new kind declared on both axes. Any Granola/Attio connector must reuse the existing `:Source` path, not invent a parallel "Meeting" object kind. **Adopted as a constraint on every option** |
| **#329 / #2335** | `MAX_SESSION_TURNS` is a **recorded security control** (*"Turn cap ≤ MAX_SESSION_TURNS per request → 400 (checked FIRST)"*, `docs/plans/2026-08-07-329-security-hardening.md`) and its refusal path is a **#2335 demand indicator** | **yes** — and the correction test had not been run on it | **Do not raise the cap.** The fix is to **stitch** N chunk-captures into one `:Source` at the ingest door, so the security bound and the demand signal are untouched. If raising it is ever wanted, that is a **product/abuse decision** = owner question, not a step in this epic |
| **#7813** | confidence propagates across Point/Subject/Object/Event | **yes, and it inverts a default** | A connector feed's claims move EP weights on the **entities they mention** — so "just mirror the data" is not neutral: one bad extraction depresses (or inflates) confidence on a company or a person. **Argument for writing connector-sourced points as `draft` with a review/quarantine step, not auto-promote.** **D4** |

**Adoption-gate summary line:** `reopen (option C only, vs the BSL position) · adopt (#5013 §4.4 :Source shape; §4.5 connectedness rubric) · owner question (D1 mirror/read-through, D2 licensing layer, D3 surface, D4 draft-vs-live ingest)`.

**One further position the epic must engage rather than overturn** (`I14`): Gmail polling of a personal inbox
was already argued **against** — *"fragile (auth scope, personal-inbox noise)"* — with email v1 scoped as *"a
dedicated address the founder forwards unknowns to"*. A Gmail connector here must either satisfy that position
or reopen it explicitly. It is not a free addition.

---

## 7. Blockers this lane could not clear (declared, not skipped)

| id | blocker | effect |
|---|---|---|
| **B1** | **Sequence-enforcer gated `bash` at the `align` step** (verifier gate; allowed tools were `task/subagent/read/loop_enforcer`). Worked around legitimately by reading the sub-skill and dispatching the internal-research sub-agent, which satisfied the gate | cost one round-trip; no work lost |
| **B2** | **The hosted graph refuses writes** — `quota.state: "closed"`, `graph_storage` **354 MB** (health probe) rising to **391 MB** (observed at the refused write) against a **153 MB** hard stop; health probe clamped at 2.1 s | **§4's findings could not be written back as points with edges.** The research skill's write-back step is **unmet for a quota reason, not a decision**. The findings live in this document and on the issue until the quota is raised. This is a **process/instrument defect to fix**, not a scope item |
| **B3** | `graph_size` unmeasured; `full_text` search returns the entire 67k population; one query hit the server wait budget | the graph could not be used as a hit source for five of six questions (§PREFLIGHT) |
| **B4** | HubSpot API shape **unverified** (the Attio query returned no HubSpot docs) | declared; does not change any recommendation (HubSpot is deferred in every option) |
| **B5** | Per-meeting token cost is an **extrapolation** from measured per-chunk costs, not a measurement | must be measured on one real meeting before connector work is planned |

---

## 8. Source confidence summary

| claim | tier | sources |
|---|---|---|
| Field converges on hybrid (mirror for retrieval, read-through for authority) | **high** | Zep/Graphiti paper · Microsoft Azure AI Foundry · Infosys · IETF Agent Memory draft · icorer · coworker.ai — **3 categories** (vendor architecture, standards draft, practitioner) |
| Published failure modes of a mirrored copy (dual-write, CDC lag, tombstones, stale ACL, erasure) | **high** | seeitflow · algoroq · HackerNoon · StevenACoffman · ClickHouse · truto · estuary — **3 categories** (practitioner engineering, vendor reference, systems-design reference) |
| Supermemory's SDKs/MCP/plugins are MIT; its connector runtime, OAuth flows and control plane are not open source | **low** ⚠️ single-source — *verify when a second independent category is read* · **authority caveat:** the vendor's own `LICENSE` + about page are primary for what it open-sources | repo `LICENSE` · vendor about page. Three secondary analyses agree but are readers of the same artefacts, so they are **not** a second category |
| Self-hosted supermemory deployments lack connector parity | **low** ⚠️ single-source — *verify when a second independent category is read* | secondary analyses only; none self-hosts to check |
| Granola & Fireflies expose verbatim **transcripts** with **timestamps** via API | **low** ⚠️ single-source — *verify when a second independent category is read* | both vendors' own API docs — **1 category** (vendor documentation) |
| Speaker **labels** exist (participant names, `"Me"/"Them"`) | **low** ⚠️ single-source — *verify when a second independent category is read* | both vendors' docs — 1 category |
| Anonymised diarization (`"Speaker A"`) for phone/watch recordings | **low** ⚠️ single-source — verify when a second recorder's docs are read | **Granola only** (API reference + help centre); unverified for Fireflies |
| Attio has `Notes` (one parent), `Meetings`, `Call recordings` (transcript + speaker), webhooks | **low** ⚠️ single-source — *verify when a second independent category is read* · **authority caveat:** the vendor's own reference is primary for its own product, so the substance is strong at one category | Attio API reference |
| KG-integration quality ≠ memory-benchmark scores; orphan rate / linkage P&R / edge density are the right family | **low** ⚠️ single-source — *verify when a second independent category is read* | arXiv 2605.22304 + MemoryAgentBench/LongMemEval/LoCoMo scope statements — **1 category** (both are academic literature; the ladder treats that as one source type) |
| Thin/thick licensing **split** is the field's practice | **medium** ⚠️ emerging | vendor-practice analyses + a licence reference — **2 categories** |
| BUSL is a "middle path" preserving a moat while publishing source | **low** ⚠️ single-source — *verify when a second licence-practice source is read* | one licence-specific source (the licence text is authoritative only for what the licence **says**, not for whether the practice works) |
| HubSpot object/webhook shape | **unverified — declared** | not returned by q4 |
| Per-meeting cost ~0.2–0.3M prompt tokens (≈20–30×, **not** 128×) | **⚠️ hypothesis** | derived from the measured per-chunk S2/S4 costs; see §4.3 and `## Required Evidence` in §1.5 |
| One founder-shaped Attio account gets value with zero repo input | **⚠️ hypothesis** | no evidence; falsifiable and cheap to test — see `## Required Evidence` in §1.5 |

**Two rules applied to this table, so the tiers are auditable:**

1. **Categories, not items.** The ladder scores *independent source categories*, not pages. Two vendors'
docs are one category; three analyses of the same vendor artefact are one category. It is why five rows above sit at `low`
despite resting on sources that are authoritative for their own subject.
2. **Authority is a CAVEAT printed beside the tier, never a substitute for it.** Two rows (**Attio**, and the
   supermemory licence split) rest on a vendor's own artefact, which is *primary for what that vendor ships*.
   That strengthens the **substance** but does not add a source **category**, so the ladder's tier is still
   `low ⚠️ single-source` and the authority note sits next to it.
   ⚠️ **Corrected at review:** an earlier version promoted those rows to `high` on an "authority axis" the
   skill's ladder does not contain, and recorded no decision authorising it — which made the tiers
   unauditable against the one ladder this gate applies. **The authority axis is not adopted; it is a
   caveat.** If it should ever become a real tier, it needs a recorded decision, not a local convention.

---

## 9. Review cycles — the log the gate requires

Both gates ran fresh-context reviewers per cycle (`epic-align`'s review gate; the `research` skill's Step 5.5
`[VGATE]`). Every cycle's findings were fixed in the documents rather than argued with, and several of the
findings were **errors of fact in this lane's own work** — which is the point of the gate.

| cycle | Align reviewer | Research verifier | of note |
|---|---|---|---|
| 1 | 12 issues (3 P1) | 10 issues | `connector_loader.py` was **83** lines (74); G1's **second, structural arm** was missing from the counter-argument |
| 2 | 10 issues (1 P0) | 3 issues | the rejection of fix-first rested on a premise `REPORT.md` contradicts; a `REDIRECT`/`PROCEED` routing muddle |
| 3 | 8 issues (4 P1) | 3 issues | ⛔ **solo is `$19`, not `$9`** — the cited evidence README is stale; the profit band had been built on it. `#14904` is an *onboarding bug*; the propagation lane is **#14404** |
| 4 | 8 issues (3 P1) | 3 issues | the step-2 hard stop demanded metrics that cannot exist before steps 3–4; the instrument was anchored to a **single** LLM run |
| 5 | 10 issues (4 P1) | 3 issues | write-op overage is **allowance-gated** (10k/50k/200k included), so "unbounded revenue" was ~$0; Option C is really *Option A minus steps 2, 5 and 6* |
| 6 | 8 issues (1 P1) | 1 issue | the repair had no **owner** to collect at the gate (→ **D9**); `MAX_SESSION_TURNS` splitting a meeting would **manufacture** the cross-source edges the rubric measures |
| 7 | 9 issues (2 P1) | — *(no verifier this round)* | the owner's DMeer input had been applied in **two** places and contradicted in **five** (the social trio was still "eliminated"); D8 recommended a shape the plan had no path for |
| 8 | 6 issues (1 P1) | — *(no verifier this round)* | step 3 still said "fix the turn cap" while §6 said "**stitch**, do not raise" — the correction was applied to one document and not the other; the matrix cell called an open question (D8) a decision |

**Fixed-by-finding, called out because they changed conclusions and not merely wording:**

- **solo $9 → $19** moved the revenue band's floor ~2× and *reversed* an earlier self-congratulation about
  "correcting" the band. It came from trusting a secondary quote over `product/pricing.json`.
- **G1's second arm is structural.** The first draft softened it to "a named, specific defect", which is true of
  the hold store and **false** of the same-capture resolution limit — and that softening was doing the work of
  justifying "proceed". Restored, and it is the reason **D9** exists.
- **The step-2 hard stop could not measure its own criterion.** Cross-source linkage and contradiction need a
  second source; the full provenance anchor needs step 3's timestamps and speaker. The gate now measures the
  span-only anchor, within-source orphans, entity-extraction precision and cost — and the cross-source gate moved
  **after step 4**.
- **The instrument's calibration anchor is one run** (`extractor_v2 @ 51f444fd088`, `deepseek-v4-flash`), so it is
  now a tolerance band plus a recorded run identity, not a single expected count.
- **The owner's DMeer input** (2026-12-01) moved LinkedIn/X/WhatsApp from *eliminate* to *defer with a named path*
  and produced **D8**, which may replace most of the connector surface.

**Cycle-7 lesson, applied by deletion rather than rewording:** three rounds of review found defects in this
document's **prose about its own corrections** ("Fixed: …", "the matrix now routes every step"). A claim about
process has no artifact to check it against, so it can only re-stale — those passages are **deleted**, per the
house rule, and the remaining notes state only what a reader can verify against the text.

**Residuals, declared rather than closed:** HubSpot's API shape is unverified (q4 returned no HubSpot docs);
`"Speaker A"` is single-source (Granola only); the per-meeting cost is a derivation, not a measurement (B5); and
the graph write-back is **refused by a plan quota** (B2) so §4 lives in this document and on the issue rather
than in the graph — a process defect to fix, not a decision.
