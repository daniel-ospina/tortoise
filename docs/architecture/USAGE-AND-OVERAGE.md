---
title: "Usage and overage — what we count, what we charge, and what the customer sees"
type: engineering
domain: platform
doc_status: design
created: 2026-11-24
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: usage metering, plan allowances, overage, prepaid credits, cost basis
---

# Usage and overage

**Status: canonical design.** This document states what we count, what we charge for, what the customer
sees, and how a price is derived. It records no history and prescribes no code. Where a number is not
yet decided it says so, and says who decides it.

**In one sentence:** a customer pays for **how much data they put in** and **how much they keep**, and — if they
choose to buy more of it — for **the resident size of their graph**. Speed is a plan size, not a per-use meter:
included with the plan, and buyable as an add-on at `$85`/GB-month (§2.3, §5.1). Reads are free.

---

## 1 · The model

Three quantities. Only reads are free.

```text
                    what the customer gives us
                                │
                                ▼
              ┌──────────────────────────────────┐
              │   ingest: extract → embed → write │
              └──────────────────────────────────┘
                    │                    │
        counts as   │                    │   counts as
   PROCESSING       │                    │   STORAGE
   (tokens in)      ▼                    ▼   (bytes kept)
              their bill line        their bill line
                    │
                    └── also sizes the FAST LAYER (resident set, MB)
                        which is never metered — its capacity is a purchase (§2.3)

   reads, retrieval, compute, egress  ──  measured internally, free to them, never shown
```

| quantity | the customer's question | unit | charged? | can it stop their work? |
|---|---|---|---|---|
| **Processing** | *how much can I put in?* | **our extractor's tokens** — 2.5× the data for long items, ~12.4× for average documents, ~24× for typical sessions (§6.1) | **yes** — allowance, then a per-unit rate | only at a ceiling **they** set — at the allowance on an account with no way to bill it, or when the balance and its credit line are both spent (§5.2 E) |
| **Storage** | *how much can I keep?* | bytes retained | **yes** — allowance, then a per-unit rate | the same three cases |
| **Fast layer** | *how fast does it come back?* | MB of resident data | **as a purchase only** — a plan size, buyable as an add-on at `$85`/GB-month (§2.3) | **never** (design target) — capacity is capped; on `main` the cap is armed at 1.5×, §2.3 |
| **Reads and serving** | *what does using it cost?* | — | **no** — free by decision | never |

Everything the customer pays for is one of the first two rows, **plus the speed add-on when they buy one**.
Everything else is our cost of serving them, and it is measured so we know whether the price is sane.

---

## 2 · What we count

### 2.1 Processing — the data they send, and the work we do on it

Three steps, and only the last one is billed:

| step | what it is | whose unit |
|---|---|---|
| **data in** | tokens of the text they hand us — a session's content, a document, a batch item | theirs |
| **extraction** | our extractor reads that data and produces claims; it consumes provider tokens doing it | ours |
| **processed tokens** | what the extractor consumed, input + output across its passes — **the billed quantity** | ours, priced, published |

**The bridge between step 1 and step 3 is a multiplier, not an identity: `processed = a multiple of data`** —
**2.5×** for long items, **~12.4×** at the median document, **~24×** at the typical session (§6.1 has the measured
curve). We charge the multiplier's output because it is the quantity that is actually variable, it is the same
shape as the model bill a token-native team already reads, and it lets us state one rate that survives a change of
extraction depth.

⛔ **What this is not: it is not "how much we remembered".** Storage is a different measurement, with a different
meter, on a different line — see §2.2. Deduplication and extraction move the stored bytes in both directions
relative to the data that produced them, so using one as a proxy for the other is wrong in both directions.

**Two rules that keep the unit honest:**

- *A duplicate is not a new item.* If we can prove we already hold the same content, it is neither extracted nor
  charged again. (We detect this by content hash.)
- *The customer's number never moves because our provider moved.* We count tokens, and the rate is ours; a change
  of model or provider changes our cost, never their bill.

**Measured sizes of the data itself** (our own corpus, 2026-11-21 — 867 documents, 489 captured sessions):

| item | median | p75 | mean | largest |
|---|---|---|---|---|
| document | 5,162 tokens | 9,094 | 8,233 | 122,125 |
| captured session | 1,461 tokens | 1,982 | 1,501 | 12,282 |

### 2.2 Storage — what they keep

**Definition.** Bytes of their data retained in the durable store, measured per account, recorded across the period
as a **high-water mark** (the most that was held at any point), not as a flow (what was written) and not as a closing
balance — §5 charges the peak, because a period that spikes and then cleans up is billed for the spike.

- This is the **only** storage we bill. It is one number per account, regardless of how many graphs or
  representations an item has.
- ⛔ **It is not "the data they sent us", and it is not the extraction count.** Extraction produces fewer, denser
  items than it read; deduplication removes more; merging removes some and grows others. Storage answers *"what do
  you still hold"*, processing answers *"what did our extractor spend"* — two meters, two lines, never derived from
  one another.
- It is cheap by design, and it is expected to bind rarely. Its purpose is to make the promise
  *"nothing is ever deleted for space"* payable, not to be a revenue line.
- The period is the subscription's own billing window, not a calendar month.
- **The rate is decided: `$0.30` per GB-month** (`product/pricing.json` →
  `billing.storage.dimensions.postgres_storage.overage_price_usd_per_gb_month`). The *included* amount per tier is
  not (§9 decision 2), so the meter and the rate are settled while the free allowance is not.

### 2.3 The fast layer — what we do **not** meter

The fast layer is the resident, searchable slice that makes queries quick. It is a **performance tier**,
not a storage product. Its rate is **`$85` per GB-month** (`product/pricing.json` →
`billing.storage.dimensions.graph_storage.overage_price_usd_per_gb_month`), roughly 283× the durable store's
`$0.30` — which is why it is a plan size first and a purchase second:

- Its size comes with the plan — at the **published default**, which `product/pricing.json` records as
  `DERIVED, NOT OWNER-CONFIRMED`; it is the RAM notice's denominator (§5.3 rule 1), so it carries the same open
  status as §9 decision 2. A bigger one is an **add-on** the customer can buy, priced like extra
  capacity, effective immediately.
- Exceeding it **never refuses a write and never deletes anything**: the excess moves out of the fast
  layer and stays fully available in the durable store. What changes is how quickly it comes back.
- It is **not metered post hoc** — there is no per-megabyte line on an invoice for megabytes served, and no
  charge for eviction, because the instance is shared and a per-tenant megabyte bill would charge for a share of an
  allocator nobody can read. It **is** priced per megabyte for one purpose only: so that a capacity the customer
  chooses to buy can be translated into money and back (§5.1). A price that lets a customer buy a bigger fast layer
  is not the same thing as a meter that bills them for the caching decision.

⚠️ **The first sentence above is this design's target, not what `main` does today, and the difference is load-bearing.**
The graph dimension is **armed**: `tortoise/allowance_gate.py` declares it with a
`CapBand(warn_at=1.0, refuse_at=1.5)`, and `tortoise/quota.py` records that `resolve_org_limits` emits
`max_graph_storage_mb` for every **paid** tier (solo 77 / pro 102 / team 615 MB) so `enforce_allowances` compares
the tenant's measured graph residency against it and **raises `QuotaExceededError` past the 1.5× hard stop**
(115.5 / 153 / 922.5 MB) on the `points` and `documents` doors. So a paid tenant between the cap and 1.5× is
warned and a tenant past it is **refused a write** — which is the opposite of "never refuses a write", and means a
sentence promising "everything still works" is false for that tenant today. The no-refusal behaviour retires with
the residency work that makes room instead of refusing; until it ships, §5.3's RAM alert and the prototype's `[35]`
copy state the target, and this paragraph is where the divergence is disclosed rather than hidden.

**The cadence, stated once.** The add-on is charged **per period, for each period the capacity is held**, at
`$85`/GB-month, debited from the balance like any other consumption; **lowering the speed cap ends it**. That makes
the speed cap the one control that creates a standing commitment, which is why it is drawn as a purchase, labelled
as one on its own surface, and never inferred from a top-up (§5.1).

> **OVERRIDES:** `#14245`'s consolidated capacity spec (2026-12-01, §1–§2) — *"cap … rolls over? **no** — a limit,
> not a purchase"* and *"raising a cap costs nothing by itself"* — **the speed cap is the one exception.** Raising it
> buys resident capacity at `$85`/GB-month, held per period and ended by lowering it, because a resident slice is
> capacity we hold for the customer every period rather than a permission to spend. Reason the alternative loses:
> metering megabytes served is the model §2.3 rejects, and it would bill a share of an allocator nobody can read.
> The overlay is the owner's to correct; it is relayed on `#14245`.

| at | what happens | what they are told |
|---|---|---|
| **80 %** of the fast layer | nothing yet | one notice: what a full layer means, that nothing is lost, and how to add capacity |
| **100 %** | the excess moves out on the next eviction pass | one notice: same facts, stated as current |
| **150 %** | same — the layer stays at its size | nothing more; there is nothing to act on |

---

## 3 · What is internal only

Measured, never shown, never capped, never a bill line:

| measured | why we keep it |
|---|---|
| reads / retrieval — queries, legs, wall time | reads are free by decision; we still need to know what they cost us |
| embeddings — texts, characters, CPU time | our cost of serving a read or a write already counted |
| hosted compute — request and CPU seconds | capacity planning and margin |
| egress — response bytes | capacity planning and margin |
| per-tenant miss rate | decides whether an allowance is sized correctly |

Three legitimate internal uses, and they are the only ones: **margin and cohort analysis** (is the price
sane for this customer shape?), **capacity planning** (what do we need to run?), and **account
management** (abuse detection, support, and knowing which accounts need a conversation).

**The rule:** a number that is not on the bill may still be shown as context in an account view, but it
must never be presented as a limit, and it must never be the reason something is refused.

---

## 4 · How overage works

**One meter, one rate, two ways to settle.** Overage is always *paying for what is beyond the
allowance without changing plan* — never a plan upgrade, and never a surprise.

| settlement path | when it applies | how it works |
|---|---|---|
| **Recurring** (default) | normal month-to-month consumption | the allowance is included; anything beyond it is debited from the funded balance at the per-unit rate (§6.6; storage §2.2), and whatever the period does not use carries forward. The work is never interrupted while balance or credit line remains. |
| **Bulk** (opt-in) | a large one-off ingest, typically at onboarding | we estimate the job, **reserve** the cost against purchased credits before it starts, and settle against actuals after. The job cannot exceed the balance. |

**At the boundary:**

| situation | behaviour | what the customer sees |
|---|---|---|
| under the allowance | normal | nothing |
| over the allowance, recurring | work continues, billed at the rate | the usage figure, the overage line, and the rate |
| over the allowance, no payment method (free / anonymous) | **refused at the allowance** — there is nothing to bill and `product/pricing.json` gives both tiers `overage: false`, so there is no purchase path to offer | the quantity and the number, and **the plan/tier decision** — not the two capacity actions, which cannot work for an account with no balance (`#14245`, 2026-12-02 §4). ⛔ Do not append "the reset": it is false for storage and the graph, which do not free on a schedule (§5.2) |
| over a **ceiling they set themselves** | stopped at the ceiling where the dimension can stop work (processing, storage); the graph only slows | exactly which ceiling, the number, and how to raise it |
| over a reserved bulk balance | the job pauses or refuses | what remains, what it would cost to finish, and how to buy more |
| an abnormal rate (safety throttle, not billing) | delayed with a retry hint, self-heals in under a minute | "slow down", never "you are out of allowance" |

**A ceiling is the customer's own safety measure, and it defaults to off.** With no ceiling, a paying customer
is never stopped **on the meter** — that is the recorded position: we do not refuse a paying customer's data on a
consumption meter. The one case that stops them is not a meter decision at all: once the funded balance **and** its
credit line are both spent, the money is gone and the work stops (§5.2 **E** — the state that covers a paying
account with no ceiling, whose `cap` *is* the remaining balance). A ceiling exists because some customers
want one, not because we require it.

**Overage never changes the plan.** If a customer wants a bigger allowance *and* fewer features than the
next tier, that is a reason for a small add-on, not a reason to sell them a tier. Plan changes are for
feature needs.

---

## 5 · The customer journey — every touchpoint

| # | moment | what they see | what we never do |
|---|---|---|---|
| 1 | **choosing a plan** | the allowance in their unit *and* in theirs (*"1 M processed tokens — about 15 documents"*), the rate beyond it, and the fast-layer size | quote a number we cannot compute from a real meter |
| 2 | **before a large ingest** | the calculator: documents × average length, or agent tokens consumed → **processed tokens** → money, as a **range** with the tolerance stated | start a job whose cost they have not seen |
| 3 | **while work runs** | progress and running consumption for a bulk job; silence otherwise | nag, count down, or upsell mid-work |
| 4 | **spending, with no budget set** | nothing, unless the trajectory breaks sharply — then one notice in **money** (*"on track for $X this month"*) | send a percentage of an allowance a real account exceeds 30-fold |
| 5 | **a budget they set, at 80 %** | one notice: spent so far, where the trajectory ends (the ceiling and the date it is reached — §6.7), the two ways to change it | offer a plan upgrade |
| 6 | **a budget reached** | the work stops at *their* ceiling (or, for the graph, only slows — nothing is lost): the exact figure, what finishing would cost, how to raise it | spend past it silently |
| 7 | **the fast layer at 80 % / 100 %** | one notice each: nothing is lost, what a full layer means, how to add capacity | imply search has stopped working |
| 8 | **at any time** | one usage view, **money first**: tokens processed this period, the charge so far, the projection, then the fast-layer gauge and the storage figure | show a percentage without the unit; show two numbers that can disagree |
| 9 | **a refusal** | the quantity and the number, **plus only what applies**: the reset where the dimension has one (processing — *never* storage or the graph, §5.2), and the two capacity actions where a balance exists (free / anonymous get the plan decision instead, §4) | "upgrade your plan" |
| 10 | **the invoice** | the funding charge for the period — plus any outstanding debt, invoiced on cancellation (§9) — with the per-unit debits carried as a statement reconciling exactly to the usage view | an invoice line the usage view cannot explain |

**Vocabulary, everywhere.** *Nothing is lost.* *Add capacity.* *Data processed.* *Stored.* Never:
*allowance reached*, *upgrade*, *may miss*, *exact match*, or a bare percentage.

**Frequency.** A notice fires at most once per threshold per period, and a later notice never arrives
before an earlier one it depends on. Notices are for information, not for pressure: there are no
reminders, no countdowns, and no "your usage is unusual" emails unless the usage is genuinely abnormal.

**One asymmetry worth stating, because it explains why the two notices have different shapes.** When the
*fast layer* fills, the remedy is free — the data is safe and it self-heals — so that notice is a
**capacity** message that only informs. When *processing* is consumed, nothing moves out of the way and
the only remedy is more money, so that surface is a **spend** conversation rather than a threshold. One
principle, two shapes: a free remedy gets a gauge, a paid remedy gets a bill.

### 5.1 The capacity panel — where the money is set

**Four words, and they must not be conflated.** Every confusion in this area has come from using one of them for
another.

| term | what it is | rolls over? |
|---|---|---|
| **Tier allowance** | the capacity included in the plan, in each dimension | **no** — forfeited each period |
| **Balance** | **money the customer has put in**, spendable only on capacity, in **USD** | **yes** — never expires, never refunded |
| **Cap** | a **per-dimension, per-period ceiling on spend** — except **speed**, whose cap is a *capacity purchase* at `$85`/GB-month (§2.3) | **ingest / storage:** no — a permission, not a purchase; unused permission lapses. **speed:** yes — the capacity *is* the charge |
| **Consumption** | what is used in a period, **debited from the balance** | n/a |

**Two controls, and only two.** *Fund the balance* — a one-off top-up, a recurring monthly amount, or both; this is
the only thing charged, and the only thing the customer approves. *Set three caps* — raising one costs nothing by
itself; it lets the balance be spent there. **The exception is the speed cap**: it buys capacity at `$85`/GB-month
(§2.3), so raising it *is* the purchase and it is funded from the balance like any other charge. **The funding
surface defaults to a one-off top-up; a recurring monthly amount is a deliberate second selection**, because
**a single confirmation must never create a recurring charge** (`#14245`, 2026-12-02). Auto top-up is opt-in only,
never inferred from a top-up. The
modal states which one you are in, and the monthly path **sets a total**, never an increment.

```text
what a dimension may consume this period = min( cap , remaining balance + credit line )
consumption                              = what is actually used, debited from the balance
tier allowance                           = free, consumed first, forfeited at period end
```

**One formula governs every stop:**

```text
hard stop = min( cap , remaining balance + credit line )
            credit line = 0.20 × (tier allowance + cap)   [spendable only inside the cap]
```

**With no ceiling set, `cap` is the remaining balance and the credit line is zero.** The credit line is drawn against
the **authorisation in force**, and the only authorisation in force without a ceiling is the money the customer put
in — so there is nothing to overdraw against and the stop is the balance itself. This is written out because the
general formula does not cover the default state: `0.20 × (allowance + ∞)` has no value, and a formula that yields
"no stop" over the state most paying customers are in is not governing anything.

```text
cap set   ->  hard stop = min( cap , balance + 0.20 × (allowance + cap) )
no cap    ->  hard stop = max( 0 , balance )          [credit line = 0]
```

**Customer-facing copy is not *owned* by this document.** Where a string is quoted it fixes a **fact** — which
denominator, which number; the wording always lives in the prototype — `docs/plans/2026-12-01-capacity-panel-prototype.md`, one numbered string per line — and the owner approves
or redlines by number. This document states only the **facts** a screen must carry: which number, which denominator,
and what happens at the cap.

**The panel.** Balance and its funding sit at the top; the aggregate bar shows **consumption against the sum of the
caps** (the balance is a different fact and is not in that bar); three vertical gauges carry a `$` slider each, with
zero as the floor reading *"included in your plan"* — except extraction, which **ships read-only**: consumption
only, no cap slider and no dollar translation, until decision 1 below lands (`#14275`, 2026-12-02 §5) — and each gauge grounds the money in the customer's own
quantity — RAM in MB plus the RAM-eligible memory they hold, storage in GB held / peak / authorised, extraction in
tokens and ≈ documents. A cap larger than the balance **plus its credit line** is not enforceable, so the panel shows
**effective cap = `min(cap, balance + credit line)`** and warns when the caps sum above the balance, offering to fund the gap with
the amount pre-filled.

⚠️ **Internal term vs customer term.** This document says **fast layer**; the customer-facing noun is **graph**, and
the sentence that earns it is *"We mirror some of your data to a graph for faster search."* A word that explains
itself in the same breath beats both "fast layer" (cryptic) and "search cache" (assumes the reader knows what a cache
is). Internal documents keep the internal term. ⚠️ **No shipped string uses it, but the changed copy has not
shipped:** `tortoise/capacity_notice.py:195` still renders *"If you want everything in the fast layer, you can add
capacity at any time."* and `:223` / `:229` — *"Items outside the fast layer will be fetched when you search…"* at the
80 % threshold and *"…are fetched when you search…"* at 100 %, the tense being the approved difference between what
*will* change and what *has* — owner-approved **verbatim** (2026-11-20) and guarded by a vocabulary test, so
retiring the term is an approved-copy change plus a golden-file regeneration, not a refactor. That is **`#15033`**,
and it must land with this model.

### 5.2 The five states a customer can be in, per dimension, per cycle

The stops are not one event. Every message has to name which of these it is describing, or it will ask for the wrong
action.

| state | condition | behaviour | what it asks for |
|---|---|---|---|
| **A · included** | within the tier allowance | free | nothing |
| **B · balance** | past included, inside the cap, balance covers it | debited from the balance | nothing |
| **C · overdraft** | past included, **inside the cap**, balance spent | up to `20 % × (included + cap)` as **debt**, settled next cycle | *add credits*, or reduce the caps |
| **D · cap** | a **ceiling the customer set** is reached | stops where the dimension *can* stop work — processing and storage; the **graph** only slows, and reads never fail (§5.3) | *raise the cap* |
| **E · the money is gone** | the balance and any overdraft are both spent — with a ceiling set, the ceiling was not reached; **with no ceiling set `cap` *is* the balance**, so this is the stop §4 means | stops, on the same two dimensions as D | *add credits* |

**And not everything resets by waiting**, which is why D and E need per-dimension copy rather than one line:
**extraction** renews at the start of the next billing cycle; **storage** and **graph** do not — storage is held data
whose charge is the period's peak, and nothing about the graph frees on a schedule. For storage, raising the cap
re-opens the permission to keep writing but cannot lower the charge; deleting lowers a later cycle's peak. A message that says "wait for
the next cycle" over a storage or graph cap is wrong.

### 5.3 The three alerts, and what maxing each dimension actually does

| alert | fires at | does maxing it stop the product? |
|---|---|---|
| **RAM** | 80 % / 100 % of the fast-search capacity (**tier + cap**) | **no** — the excess serves from the record; reads never fail, they stop being resident |
| **Storage** | 80 % / 100 % of the storage capacity (**tier + cap**) | **only at a cap they set** — on an account with no way to bill it, at the allowance; or when the balance and its credit line are both spent (§5.2 E); otherwise the overage rate applies and writes continue (§1) |
| **Extraction** | 80 % / 100 % of **the cap the customer set** — never of a tier allowance (`#14245`, 2026-12-02 §6), so it does not exist on an account with no cap | **no, but work is deferred** — data is still stored and processed later |

Three rules that keep this coherent with everything else in this document:

1. **The denominator is `tier + cap` for RAM and storage, and the cap alone for extraction — never the tier alone.**
   The two shipped capacity notices read the tier number and say *"included in your plan"*; both change, because
   part of the allowance is bought.
2. **RAM and storage fire on the *contracted capacity* — the allowance plus any cap — because that is the customer's
   own number; extraction fires on the cap the customer set and never on a tier allowance** (`#14245`, 2026-12-02
   §6: *"80 % / 100 % of a cap the customer set — never of a tier allowance"*, and rule 1 there: *"it must never be
   measured against a tier allowance"*). What differs is the denominator's *meaning*: for RAM and storage it is a
   quantity held, so the percentage is always meaningful; for extraction it is a flow, and a percentage of a tier
   allowance is meaningless because the allowance is not yet a number (§9 decision 1).
3. **The RAM alert must never imply that anything stopped.** It is the only one of the three where maxing out is a
   speed event, not a work event — the design target, with the shipped 1.5× refusal disclosed in §2.3.

**The +20 % is a credit line against the balance, not relief from the cap.** It exists for one situation: the
customer is **inside their cap but the balance cannot pay**. Its base is the **authorisation** (`tier + cap`) in
money — never the balance, because 20 % of a zero balance is zero — and what is drawn on it becomes **debt**,
settled from the next period's balance before anything else is spendable. It never lifts the cap.

**Storage is the one dimension billed on a stock.** It is charged on the period's **peak** (high-water mark), not on
its closing balance, because the capacity was genuinely held. A period that spikes and cleans up is billed for the
spike.

---

## 6 · What the extractor spends, and what it costs

### 6.1 The multiplier — the number this section exists to produce

The customer knows one thing: **how much data they hand us**, in tokens. The question the calculator answers is the
one a token-native team actually asks:

> *"I give you 1 M tokens of agent sessions — how many tokens does your extractor spend, and what does that cost?"*

**The answer is a multiplier, and it depends on how the data is chunked into items — not on the total alone.** Most
of an item's spend is **per-item overhead, not per-token work**: the pipeline makes roughly four calls per document
across **three** model-calling stages (S1, S2, S4), and two of the three barely scale with the document at all
(S2 and S4, R² = 0.000 / 0.009), so a large item
amortises the overhead and a small one is almost entirely overhead. `docs/evidence/14277-extractor-cost/report.md`
is the measurement (`#14295`/`#14277`) and the derivation of record for the **cost and multiplier** figures in this
section. The context-versus-transcript ratio further down is a separate measurement over a 1,297-session cohort and
is **not** part of that bundle, which measured 50 documents and 10 sessions.

The multipliers below are taken **from that measurement**, on the same 5.2 k / 1.5 k item sizes §2.1 measures:

| you hand us | as | extractor spends | multiplier |
|---|---|---|---|
| 1 M tokens | ≈7.8 long documents (128 k each — the largest shape measured) | 2.53 M | **2.5×** |
| 1 M tokens | 192 documents at the median length (5.2 k each) | 12.44 M | **12.4×** |
| 1 M tokens | 652 sessions of typical size (1.5 k each) | 23.74 M | **23.7×** |
| 1 M tokens | 940 short articles (1 k each) | — | **unmeasured** |
| 1 M tokens | ≈15,000 notes (66 each — §6.2's note) | — | **unmeasured** |

So the planning numbers are: **≈2.5× for large items, ≈12.4× for average documents, ≈24× for typical sessions,
and higher the smaller the items get.** A calculator that quotes one number for all five is wrong by an order of
magnitude; a calculator that shows the range — and narrows it from the length the customer picks — is useful.

⛔ **The two smallest shapes are marked unmeasured on purpose.** The measured set runs from a 128 k document (2.5×)
up to a 1.5 k session (23.7×), and the finding is that the multiplier keeps rising as items shrink; interpolating
below the measured range would be a guess, and §7 rule 3 forbids publishing one. Where the calculator has to
estimate there, it prints the assumption it used rather than a figure it cannot source.

⛔ **It is an average, published as an average.** We do not need it exact — a customer needs an idea, and an act of
transparency about which assumption produced the number. The calculator shows the multiplier it used, the range it
could be, and the phrase *"this is an estimate"* — never a quote.

⛔ **"A session that fills a 1 M-token context" is NOT 1 M tokens of text, and reading it as one overstates the
spend by at least ~66× and the amount of text read by three orders of magnitude.** A session *consumes* context by
re-sending the same material every turn; what we extract
is the **transcript**, which is a small fraction of it. Measured over **a separate cohort of 1,297 real sessions —
longer on average than §2.1's 489-session capture sample** — as a **mean per session**: **11.8 M tokens consumed,
2.9 k tokens of transcript** — about **0.025 %**. So a session that burned a full 1 M of context hands us roughly
**250 tokens of text** — a twentieth of the median document — so it spends far less than its context suggests, and
**not in proportion to its size**: the measured median session (1,534 tokens of transcript) already spends **36,415
extractor tokens**, ≈**1.2 %** of a solo plan's recommended 3 M allowance, because per-item overhead dominates every
small shape. The reading this replaces, which treats the 1 M of consumed context as 1 M of extraction input, would
be **about 80 %** of it — 2.20 M in plus 0.20 M out = 2.41 M.

⛔ **And the 36,415 is the measured figure; a 250-token session is not in the measured set (§6.1).** The report's
document fits (`45,503 + 2.159 × T` in, `22,802 + 0.180 × T` out, fitted on 50 documents) put a 250-token item near
**69 k** — but they already put the *measured* median session at ~72 k against its measured 36,415, because their
constant and output terms are document terms and the output fit's R² is 0.020. Those fits are not a source for a
session figure, so this document does not use them for one; where a small session's spend is needed before it is
measured, it is stated as unmeasured.

The cost driver is **the number of items, not the size of the context**: per-item overhead dominates every small
item, so *how many sessions a customer sends* is the quantity that moves the bill, and *how long each agent's context
grew* barely registers. That is why the customer-facing unit is items (sessions and documents), and why "1 M-token
session" must never appear as a row in a table a human reads.

⚠️ **Chunking is the one unmeasured part.** A single item larger than the extractor's window is split, and each
chunk re-pays the per-item overhead, so a 1 M-token session sent in 100 chunks of ~10 k lands nearer **11×** than
the **2.5×** of one large item — the measured 9.1 k p75 document already spends 11.1× on the same basis. The range
above is stated as a range for exactly this reason.

### 6.2 The translator — four ways to say the same thing

Most people do not know how many tokens their corpus is. They know documents, words, or megabytes. All of them are
the same quantity, and this is the only translator in the product:

> **1,000,000 data tokens ≈ 750,000 words ≈ 3–4 MB of text ≈ 190 documents of average length.**

| what they have | words | ≈ tokens | ≈ size |
|---|---|---|---|
| a social post / a note | 50 | 66 | 0.3 KB |
| a page of notes | 500 | 665 | 3 KB |
| a short article | 800 | 1,064 | 4 KB |
| a long article | 3,000 | 3,990 | 16 KB |
| a book chapter | 5,000 | 6,650 | 27 KB |
| a book | 80,000 | 106,400 | 430 KB |

Read the table sideways to answer *"how far does a million tokens go?"* — about 940 short articles, 250 long
articles, 150 chapters, or 9 books.

### 6.3 The calculator

Two inputs, one output. The output is always the same two numbers: **extractor tokens spent** and **the charge in
money**, plus the multiplier that produced them.

**A — by documents.** How many documents, plus one slider for average length with the six stops above. **The
slider drives the multiplier as well as the size** — a median document is ~12.4× because most of an item's spend is
overhead, a long document (128 k) 2.5×, and a 1 k-token item is *higher* than 12.4× (below the measured range, so
the calculator extrapolates there and says so). Output: data tokens → × that multiplier → extractor tokens → money.

> 1,000 average documents (5.21 M tokens) → ≈64.8 M extractor tokens → **≈$97.20** at $1.50 per million.
> 1,000 short articles (1.06 M tokens) → **unmeasured**: the extrapolation puts them above the median document's
> 12.4×, and the calculator prints that assumption rather than a figure it cannot source.

**B — by agent sessions.** **One input: how many tokens of agent sessions they would hand us.** Not a session
count — a session can be one message or a million tokens, so a count says nothing about the work — and not their
provider bill, because a bill counts the same file reads over and over while we see the content once. The label
says it plainly: *"the size of the sessions you would hand us"*.

> 300 M tokens of sessions → ≈23.7× at typical session length, 2.5× if they arrive as 128 k items → 0.76 B – 7.12 B
> extractor tokens → **$1,140 – $10,680** at $1.50 per million.

The range is the honest output. It narrows when the shape is known — items arriving as 128 k sessions take the 2.5×
multiplier above — and that is the path most teams will take.

**C — by knowledge-base size.** **Offered, in bytes — with the range that makes it honest.** The old refusal here
said a byte is not a token, and that was true; what retires it is a MEASUREMENT, not a better guess. Bytes per token
is a *ratio* and the ratio differs by format and by content density within a format, so the input is a size in MB
and the output is a **range**, never one figure.

| format | bytes per token (measured) |
|---|---|
| PDF, text-only, nothing embedded | **1.79** |
| PDF, carrying a full-page figure | **7.51** |
| DOCX | **1.91** |
| HTML | **4.34** |
| markdown | **4.00** |

> 500 MB of PDFs → 70 M – 290 M tokens → at the median document's 12.4× multiplier, **0.87 B – 3.6 B extractor
> tokens** → **≈$1,300 – $5,400** at $1.50 per million. The width IS the answer: which end you are near depends on
> whether your PDFs are dense text or mostly figures.

The corpus, the format builders and the verb that reproduces every number above are committed
(`tools/measure_doc_corpus.py`; `uv run python tools/measure_doc_corpus.py`). Nothing is downloaded, every document
is assembled in memory, and the byte counts are identical on every run — so a reader can re-derive the table rather
than trust it. The token side is the estimator this product budgets with (1 token ≈ 4 UTF-8 bytes of the extracted
text, `tortoise/recall_neighborhood.py`), not a BPE tokenizer: a tokenizer table is a network fetch, and a count that
sometimes cannot be produced is worse than a stated estimate that always can. `extracted_chars` ships in the tool's
`--json` output, so anyone with a real tokenizer can recompute the ratios themselves.

⛔ **TWO THINGS THIS TABLE DOES NOT SAY, and both would understate a quote if they were dropped.**

1. **The corpus PDFs embed no font.** A Word/LibreOffice/InDesign export embeds font subsets that are typically
tens to hundreds of KB of *pure overhead per document*, with no tokens behind them. So the PDF row is a **floor**,
not a typical value — real PDFs sit above it, sometimes far above. The calculator adds that as a per-DOCUMENT
constant rather than folding it into a per-token ratio, because that is what it is.
2. **A scanned PDF is not a density at all — it is a refusal.** A scan is an image per page: it yields **zero**
tokens, and OCR is not enabled (`scanned_pdf_no_text`, #14718). It is therefore absent from this table on purpose.
A quote built on "we accept your bytes" must never silently price OCR it cannot do.

⚠️ **And a named refusal is what makes the table safe to quote.** A PDF that parses to nothing is refused with a
reason, never filed as an empty document — an empty document looks like a successful ingest from every surface the
customer can see, so it would corrupt both the bill and the graph without anyone noticing.

⚠️ **A byte total is a BATCH total, not a per-file licence.** No single file may exceed **25 MB**
(`doc_parser.MAX_PARSE_BYTES`) — deliberately BELOW the ingest door's own 50 MB guard, because the parser is also
called directly from the tool surface, which has no such guard in front of it. A 30 MB PDF passes the door, is read
in full, and is then refused `payload_too_large`; nothing is silently dropped, but the ceiling belongs in the quote
rather than in a support ticket.

⛔ **What the calculator never asks:** how much of their traffic is "conversation", what percentage they want
remembered, what their provider charges, or how many sessions they run. Those are either ours to state or
irrelevant to the answer.

### 6.4 What it costs us — private, and pointed at

⛔ **This repository is not a clean home for this analysis, and this section does not pretend otherwise.**
`CONTRIBUTING.md` classifies *"what a unit of the service costs us, the multiple we sell it at, the comparables we
anchored a price to, and where that leaves us relative to the market"* as **private** (owner decision, `#15536`,
2026-12-07), and **a figure restated is a figure published**. The derivation lives in `premise-labs`,
`finance-accounting/model/pricing-cost-basis.md`.

⚠️ **And the artifact this section derives from carries the dollar cost itself.**
`docs/evidence/14277-extractor-cost/report.md` publishes the per-item provider cost (cold and cached), the blended
per-million figure and the perfect-replay price — the same class the rule above marks private. It predates the
`#15536` decision and is **not** in that sweep's list; the residue is recorded on **`#15605`**, which owns the
publication and its re-home. Do not add to it from this section.

What this document may state is the **behaviour**: what the extractor *spends*, which is the quantity the customer is
billed on. §6.1 gives it per shape and the shape is the finding:

| shape | data tokens | extractor tokens |
|---|---|---|
| median document | 5,211 | 64,799 |
| mean document | 8,610 | 88,440 |
| long document | 127,914 | 323,194 |
| median session | 1,534 | 36,415 |

Two properties of that quantity are load-bearing, and both are statements about the meter rather than about a margin:

- **it is dominated by per-item overhead, not by the item's size.** Two of the pipeline's three model-calling
  stages do not scale with the document at all (S2 and S4, R² = 0.000 / 0.009), so a 1.5 k session spends 36,415
  tokens where a 128 k document spends 323,194. A small item is not *relatively* expensive — it is *entirely*
  overhead;
- **it tracks the work, where the data count does not.** The same 1 M tokens of data is 2.5× as long documents and
  23.7× as typical sessions (§6.1), a spread of an order of magnitude. Charging the extractor's own count makes one
  published rate apply to every shape, instead of a rate that has to be re-justified per input length.

**What a unit costs us, and the multiple we sell it at, are not in this file.** The derivation is in the private
bundle named above.

⚠️ **The two lanes do not spend the same today.** The **capture** lane runs the extractor, so the table above
applies. The **document / bulk** lane embeds and files **without running the extractor** — its per-item token spend
is zero today — so a document spends almost nothing now and would spend a median document's 64,799 tokens the day
extraction is wired to it, a step change per item rather than a rounding difference. Every figure here prices the
**extracted** path; say which path a number is about.

### 6.5 Making extraction cheaper — the levers, ranked

The multiplier in §6.1 is not a law of nature; it is the cost of how we extract today. Four levers reduce it, and
one of them we already have without knowing it.

**1. The prompt cache is already free money, and we already measure it.** Our provider caches prompt prefixes
automatically, with no configuration, no write fee, and a cache-read price of **$0.006/M against $0.30/M input —
2 %**, the rate `#14277` measured with and the provider's published schedule. The extractor sends a **stable prefix
per item**, so from the second item onward it should be served from cache — and the provider reports the split,
which we already read (`prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`). Measured hit share: **51.2 % cold
arm, 64.6 % warm.**

⇒ **caching helps, and it does not change the ordering.** It discounts the input side only; the output side is not
discounted at all, and the measurement is explicit that the cache lever is **second-order** for exactly that reason.
So "small items are disproportionately expensive" is a property of the pipeline, not a cache-miss artefact, and no
cache configuration makes it go away. The cheapest thing to verify is still the hit rate we already write. Two
structural requirements, both free: the static prefix must come **first** (system prompt, kinds, rules — never a
timestamp or a tenant id before it), and the per-item content must come **last**.

**2. Fewer passes.** A session today spends tokens in several calls — a per-chunk summary, a map step, a review
pass — and the chunked one multiplies that overhead by the chunk count. Collapsing passes is a quality trade, not a free
win, and it is the one lever that changes the *customer's* bill rather than a margin, because we bill the tokens the
extractor spends.

**3. A non-generative extractor for the mechanical part.** Entity and relation spotting does not need a language
model. One competitor ships a local NER model (GLiNER) for exactly that stage and reports *"roughly 30× faster per
chunk"* and *"≈$570 in avoided API charges per GB of text"* against their own default LLM stack — while keeping an
LLM for the judgement parts. This is the largest available reduction and the only one that changes the shape of the
product's cost, not just its level.

**4. Don't extract what we already hold.** Content-hash dedup is in place; near-duplicate detection at the embedding
level would refuse paraphrases before they reach the model. Several competitors dedupe at write time for this
reason; the ones that do it with embeddings rather than an LLM call do it for free.

**Order of work, given the above:** measure the cache hit rate (a read, not a build) → fix prefix ordering if it is
wrong (free) → collapse one pass if quality allows → and only then consider replacing the mechanical stage, which is
a product change with a quality risk that must be measured, not assumed.

⚠️ **And note which direction the discount runs.** A cheaper extractor lowers what the work costs to serve; billed in
extractor tokens, it also lowers the *customer's* bill for the same data. That is a deliberate choice and it should
be stated: efficiency gains pass to the customer on this unit. Pricing on the data instead would keep them, and would
make the difference invisible to the customer.

### 6.6 The rate

One rate serves every shape — **$1.50 per million extractor tokens** — for the reason that matters to a customer:
**one published unit, one published rate**, whatever shape their data is. What that rate earns us is a private
calculation (`CONTRIBUTING.md`, `#15536`) and is not stated here. What it costs the customer is:

| what they hand us | extractor tokens | their charge at $1.50/M |
|---|---|---|
| ≈7.8 long documents (1 M tokens of data) | 2.53 M | $3.79 |
| 1,000 median documents | 64.8 M | $97.20 |
| 300 M tokens of median sessions | 7.12 B | $10,680 |

⚠️ **A shipped surface charges a different rate today, and this section must say so.** `tortoise/batch_ingest.py:152`
is `OVERAGE_USD_PER_MILLION_TOKENS = 1.00`, documented as *"the overage rate the owner confirmed (`#14275` comment,
2026-11-23)"*, and `estimate_batch()` returns `overage_usd` from it into a customer-facing batch estimate. The rate
recorded here is **$1.50/M**. That figure is stated in `#14245`'s consolidated capacity spec (2026-12-01) and is
recorded on `#14275` as **recommended, awaiting the owner's word** (its 2026-12-02 status comment), so it is this
design's rate rather than a completed ruling. Until the two are reconciled, a batch estimate
quotes **$1.00/M** while this document — the design of record — states **$1.50/M**. That constant is owed the re-cut
alongside `product/pricing.json` and the two capacity emails (**#15033**).

⚠️ **This rate is recorded here, not in `product/pricing.json`.** That artifact is still to be re-cut: it publishes
the retired `write_ops` unit as its `overage_unit` at `$5` per 10 k and carries no extraction rate at all (§8), so
the two files must not be read as agreeing until that re-cut lands. Where they differ, this document is the design
of record and `pricing.json` is the live billing artifact.

**The working allowances, re-stated in the measured unit** — `#14275`'s own recommendation, which is still **OPEN**
and is not an owner ruling: the included allowance per tier is undecided (§9 decision 1), so this table states what
the *recommended* figure buys, not a committed plan number.

| plan | allowance | ≈ documents a month | ≈ sessions a month |
|---|---|---|---|
| solo $19 | 3,000,000 | 46 | 82 |
| pro $25 | 4,000,000 | 61 | 109 |
| team $149 | 24,000,000 | 370 | 659 |

### 6.7 ⛔ At real volumes the allowance is not the product — and that inverts the notifications

A team handing us **300 M tokens of sessions a month** spends **0.76 B – 7.12 B extractor tokens**, against the
team allowance of **24 M** (§6.6). Their month is **32×–297×** that allowance: the allowance is
a trial unit, the rate is the product. No allowance tuning changes that.

So the three billed quantities need **three notification shapes** — two metered, one bought:

| quantity | what the allowance means | what a notice must be |
|---|---|---|
| **storage** | a quantity they hold, billed on the period's peak | **percentage of capacity** (80 % / 100 %): it can stop new data where a cap exists, and deleting cannot undo the peak already accrued |
| **processing** | a trial unit they pass in week one | **money against a budget they set**: spend so far, projection, and the ceiling they chose |
| **fast layer** | a plan size they bought, never a meter | **percentage of capacity** (80 % / 100 %): a real event, and the remedy is free |

*"You are at 30,000 % of your allowance"* describes a state we designed and would fire on every normal account in
month one. The percentage pattern belongs where the allowance is the whole quantity.

⚠️ **And there is no capture dial to fall back on.** What a customer asks us to remember is set by *which harnesses
they connect and what those harnesses capture* — an integration setting, not a pricing control. Do not build a
"remember this much" percentage as a way to manage a bill; the honest levers are the budget they set and the
ingestion scope of their integration.

---

## 7 · Rules the design obeys

1. **Silence is the default.** A healthy account hears nothing.
2. **One meter per quantity, moved by every door.** A door that does not move a meter makes the number
   the customer sees false.
3. **Never show a number we did not measure.** If a quantity cannot be read, say nothing and log it; a
   guessed figure in a customer's inbox is worse than no message.
4. **Capacity before plan.** A capacity need is answered with capacity. A plan change is for features.
5. **No limit the customer did not cause.** A cap may reflect what they did; never what we did to
   their data — a representation choice, a cache size, or a migration.
6. **Nothing is lost, ever, for space.** Moving data out of the fast layer is a speed change, and the
   notice says so in those words.
7. **Never refuse a paying customer's data on a consumption meter.** Unless they set a ceiling or a
   prepaid balance runs out — both of which are their decisions, visible to them.
8. **Every unit on a customer surface has a translator.** Tokens, words, megabytes and documents are one
   quantity; show the one they asked in, and never a bare number.
9. **Percentages of capacity, money for consumption.** A quantity a customer routinely exceeds gets a
   spend view; a quantity they hold gets a capacity gauge. Never the other way round. A percentage of a **cap the
   customer set** is a third, legitimate case: it is their own number and hitting it is the outcome they asked to be
   told about (§5.2).
10. **The customer's cap is never exceeded; our balance is where a bounded overdraft lives.** The 20 % credit line is
   a debt against the balance, never relief from the cap.
11. **A cap is a permission, not a purchase — except the speed cap, which buys capacity.** Unused permission does not roll over — only money does. The `$85`/GB-month speed add-on is the one cap whose raising *is* the charge (§5.1, §2.3).

---

## 8 · What this design replaces

| retired | why |
|---|---|
| **Write ops** (one API call, $5 per 10k) | it counted calls, not work; a capture is one call and ~441 database operations. Superseded by **processed tokens**. No external customer is on the old unit today, so it is retired at launch rather than migrated. |
| **Nodes** (`max_graph_nodes`) as a customer-facing quantity | it is a cap on what we hold, not on what they may do; superseded by **storage bytes** and by the fast layer's size. ⚠️ **That is the design's intent, not what `main` does today:** `max_graph_nodes` is still an **enforced** per-tier cap (`product/pricing.json` → `tortoise/billing.py:702`'s `max_points` → a `402` before the capture write on every tier), which §5's vocabulary bans ("upgrade your plan") and `CONSUMPTION-MODEL-CHANGELOG.md` records as the model defect `#4495`. It retires when that refusal does. |
| **The fast layer as a billed dimension** | it is a cache size, not a product; by design it never refuses, so there is nothing to bill for exceeding it. ⚠️ `main` still refuses at 1.5× (§2.3), and **that refusal is what retires with this design**, not the billing. |

---

## 9 · Decisions this document does not make

These are the owner's. The design is complete without them; each is a number or a small policy choice.

| # | decision | recommendation |
|---|---|---|
| 1 | **The extraction rate and the included extraction allowance** | the rate **this design carries is $1.50 per million extractor tokens** (§6.6; stated in `#14245`'s consolidated capacity spec, and still **awaiting the owner's word** on `#14275`); the *included allowance* per tier is undecided. ⛔ **Until both exist the extraction gauge ships READ-ONLY — consumption only, no cap slider and no dollar translation** (`#14275`, 2026-12-02 §5: *"the capacity panel ships with the extraction gauge showing consumption only … because the measurement exists but the two numbers do not"*). The rate-derived cap, the tokens-and-documents translation and the percentage of the **extraction cap** are the **target once decision 1 lands** — not the ship state, and not to be rendered meanwhile. The ingest alert's percentage is gated with it. **So is the credit line**, whose base is `0.20 × (tier allowance + cap)` (§5.1): with the allowance undecided, the credit line and the **cap-set** hard stop are unevaluable, so the extraction cap slider, its C/threshold notices and the cap-set half of its hard stop ship gated — or on a `0.20 × cap` fallback if the owner prefers that. ⛔ **The no-ceiling branch is NOT gated:** §5.1 fixes it at `hard stop = max(0, balance)` with the credit line at zero, and the allowance never enters, so the state most paying accounts are in — and **state E**, which §5.2 defines *as* that stop — are computable today and must not be withheld. Inventing a tier allowance would be the one number we would have to walk back |
| 2 | **The per-tier included amounts — the storage allowance in money, and the resident graph size in MB** | the rates are decided; neither included amount is confirmed. `product/pricing.json` records both as `DERIVED, NOT OWNER-CONFIRMED`. The storage figure is needed because the credit line's base is `tier + cap` **in money**; the graph figure is the RAM notice's denominator (§5.3 rule 1) |
| 3 | **Whether the free tier gets a one-off processing bundle** | yes, small and non-renewing — it is how a trial user finds out what the product does |
| 4 | **Whose inbox the alerts reach** | the account owner; admin copied where an admin role exists (team). Solo and pro have no admin role, so the owner is the only recipient |
| 5 | ~~Whether items carry a minimum billable size~~ | **not needed** — billing extractor tokens makes a tiny item carry its real fixed cost, so there is no loss-making tail to correct (§6.4) |

**Decided elsewhere and not this document's to reopen:** storage bills the **peak** (owner, 2026-11-25); the balance
is **USD only**; cancellation forfeits the balance and invoices outstanding debt immediately; caps may be set by
**owner and admin**, funding is **owner only**; the overage category is one subscription, with rollover, and the tier
does not roll over.

---

**Related:** this document's **structure** — the census of what exists by symbol, the dimension argument, the door
inventory, the boundary ruling and the instrument seams — is drawn from the working analysis in
`CONSUMPTION-MODEL-CHANGELOG.md`; its **numbers** are not, because that file carries no rate for either metered
dimension (its only rate is the retired `write_ops` one) and no measured token
size (§6.4 states what the extractor *spends* per shape, and points at the private `premise-labs` pricing-cost-basis
bundle for the cost derivation, which `CONTRIBUTING.md` does not allow in this repository; `product/pricing.json`
supplies only the customer-facing storage and graph rates). The physical storage design is
`STORAGE-ARCHITECTURE.md`; the search
leg placement and its measured quality cost are `SEARCH-ARCHITECTURE.md`; the extraction rate's record is §6.6 above
(entered here pending that file's re-cut), and `product/pricing.json` is the live billing artifact for the rates it
publishes.
