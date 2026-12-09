---
title: "Capacity panel — wireframe prototype for owner approval"
type: planning
domain: capability
doc_status: draft
created: 2026-12-01
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutObjects: "#14245, capacity panel, caps, balance, alerts"
aboutSubjects: tortoise-billing
governingAgreement: "#14245"
---

# Capacity panel — wireframe prototype

**Purpose: approve or redline the copy.** Every string a customer would read carries a number, and **numbers are
per screen** — a reply is `S3-25 yes`, `S2-17 change to …`. The approval list at the end indexes every screen.

**Vocabulary in force:** the panel labels the dimensions *Ingest · Store · Speed*; the alerts name them
*processing · storage · graph*, because an alert is a sentence and the panel is a label. Either way: never "upgrade",
never "allowance reached", never "limit exceeded". Capacity before tier. Numbers in USD.

⚠️ **The two metered dimensions on these screens — ingest and store — assume the tier allowance is `$0`.** That is
the only assumption under which their `used` values are derivable from the stated rates alone (the **recommended** `$1.50`/M extractor
tokens, `$0.30`/GB-month). Those **included allowances are undecided** (`USAGE-AND-OVERAGE.md` §9 decisions 1–2), and
when they land the arithmetic moves: `used` is net of them, so storage at a 13.3 GB peak with a 1.3 GB included
amount reads `$3.60`, not `$4.00`, and the aggregate moves with it. The **copy, the numbering and the layout do not**
— those are what this document exists to settle.

⛔ **And the ingest gauge in S1 is drawn in its *target* state.** Until decisions 1–2 land, the extraction gauge ships
**read-only** — consumption only, no cap slider and no dollar translation (`#14275`, 2026-12-02 §5) — so `[7]`'s
`cap $10.00` and `≈103 documents` are the shape to approve now and render later, not what a customer sees on day one.

`[15]`'s 102 MB is the plan's own included graph size — the **published** `max_graph_storage_mb`, which
`product/pricing.json` records as **`DERIVED, NOT OWNER-CONFIRMED`**: a default of record, pending. It is not a `$0`
allowance, and it is not owner-confirmed either — which is why `[77]` keeps the same quantity open.

---

## S1 · The capacity page (normal state)

```text
┌─────────────────────────────────────────────────────────────────────────────────────┐
│  Capacity                                                        [1] Balance $20.00 │
│                                                                  [2]  Add capacity  │
│                                                     [3] Auto top-up  $10.00 / month │
│                                                                     ⌷ on / ⌷ off    │
├─────────────────────────────────────────────────────────────────────────────────────┤
│  [4] This period:  $8.60 used  of  $15.00 caps                                      │
│      ███████████████████░░░░░░░░░░░░░░  [5] Ingest  ▓▓▓  Store ▓▓  Speed ░          │
├─────────────────────────────────────────────────────────────────────────────────────┤
│  [6] Last 12 periods                                                                │
│      ▁▂▃▅▆▄▃▂ ▁▂▃▄                                                                  │
├──────────────────┬──────────────────┬───────────────────────────────────────────────┤
│  INGEST          │  STORE           │  SPEED                                        │
│                  │                  │                                               │
│   ▓▓▓▓▓░░░░░     │   ▓▓▓▓▓▓▓▓░░     │   ▓▓▓▓▓▓▓▓▓▓                                  │
│                  │                  │                                               │
│  [7] cap  $10.00 │  [10] cap $5.00  │  [13] cap  $0.00                              │
│      +6.67 M tok │      +16.7 GB    │      0 MB                                     │
│      ≈103 docs   │                  │                                               │
│  [8] used $4.60  │  [11] used $4.00 │  [14] used $0.00                              │
│                  │  [12] holding    │  [15] graph capacity 102 MB                   │
│                  │      13.1 GB     │       memory that could use it  321 MB        │
│                  │      peak 13.3 GB│                                               │
└──────────────────┴──────────────────┴───────────────────────────────────────────────┘
```

### Copy under test

| # | string |
|---|---|
| 1 | `Balance $20.00` |
| 2 | `Add capacity` |
| 3 | `Auto top-up $10.00 / month` |
| 4 | `This period: $8.60 used of $15.00 caps` |
| 5 | `Ingest · Store · Speed` (legend, by colour) |
| 6 | `Last 12 periods` |
| 7 | `cap $10.00` + `+6.67 M tokens` + `≈103 documents` |
| 8 | `used $4.60` |
| 9 | `included in your plan` — the floor label a gauge shows at zero (`USAGE-AND-OVERAGE.md` §5.1). In S1 that is the **Speed** gauge, whose `[13]` cap is `$0.00` — the sketch draws the value, not the floor label |
| 10 | `cap $5.00` + `+16.7 GB` |
| 11 | `used $4.00` |
| 12 | `holding 13.1 GB · peak 13.3 GB` |
| 13 | `cap $0.00` + `0 MB` |
| 14 | `used $0.00` |
| 15 | `graph capacity 102 MB · memory that could use it 321 MB` |

---

## S2 · Caps commit more than the balance

The box appears after a cap change (or a balance change) when `caps > balance`.

```text
┌─────────────────────────────────────────────────────────────────────────────────────┐
│  [!] [16] Your caps allow $34.00 this period. Your balance covers $20.00 — with the │
│      overdraft, $26.80 is spendable.                                                │
│      [17] Your balance is missing $14.00 to cover your cap allowance.               │
│      [18] Unused balance carries forward.                                           │
│                                                                                     │
│      [19] Continue without            [20] Add $14.00                               │
└─────────────────────────────────────────────────────────────────────────────────────┘
```

| # | string |
|---|---|
| 16 | `Your caps allow $34.00 this period. Your balance covers $20.00 — with the overdraft, $26.80 is spendable.` |
| 17 | `Your balance is missing $14.00 to cover your cap allowance.` |
| 18 | `Unused balance carries forward.` |
| 19 | `Continue without` |
| 20 | `Add $14.00` |

---

## S3 · The funding modal — the amount is the hero, the current is the fine print

**Research basis.** Recurring-quantity editors are modelled as **a new total**, not a delta — *"current quantity, New
total"* (AppDirect), *"quantity as the new total, not a delta"* (Dodo), *"new quantity + preview"* (Orb, Flexprice) —
with an immediate change prorated and **previewed before confirming**. Prepaid top-ups are the opposite shape:
incremental, with a suggested amount and a low-balance trigger. Mixing the two is what produced *"add $10 more per
month"*. So: one amount field, defaulting to **what the caps need**, with the current value as subordinate fine print.

**Mode A — One-off top-up (default).** A single confirmation must never create a recurring charge (`#14245`,
2026-12-02), so the modal opens here and the monthly path is the deliberate second selection.

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│  [34] Add capacity                                                       [x] │
│                                                                              │
│  [36] A one-off amount adds to your balance. Unused money carries forward.   │
│                                                                              │
│      [30b] Amount      $ 15.00                                               │
│      [31] covers this cycle's shortfall — $14.00 exact                       │
│                                                                              │
│  [32] Your balance would become $35.00.                                      │
│                                                                              │
│  [30] Set up a monthly amount instead                                        │
│                                                                              │
│                              [28] Cancel      [33] Add $15.00 once           │
└──────────────────────────────────────────────────────────────────────────────┘
```

**Mode B — Every month, reached from `[30]`.**

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│  [35] Add capacity                                          [x]              │
│                                                                              │
│  [26] Your caps need $34.00 a month. Anything unused carries forward         │
│       and never expires.                                                     │
│                                                                              │
│      [25] New amount      $ 34.00   / month                                  │
│      [23] currently $10.00                                                   │
│                                                                              │
│  [27] Charged today: ${prorated} — prorated for the rest of this cycle       │
│                                                                              │
│  [30] Use a one-off amount instead                                           │
│                                                                              │
│                              [28] Cancel      [29] Set to $34.00 / month     │
└──────────────────────────────────────────────────────────────────────────────┘
```

| # | string |
|---|---|
| 23 | `currently $10.00` — subordinate, below the field |
| 25 | `New amount` — a **total**, prefilled with the combined caps; `/ month` suffix |
| 26 | `Your caps need $34.00 a month. Anything unused carries forward and never expires.` |
| 27 | `Charged today: ${prorated} — prorated for the rest of this cycle` |
| 28 | `Cancel` |
| 29 | `Set to $34.00 / month` |
| 30 | `Set up a monthly amount instead` (secondary link — the recurring charge is never inferred from a top-up) in Mode A; `Use a one-off amount instead` in Mode B |
| 30b | `Amount` — pre-filled with the gap **rounded up to the nearest $5** ($14 → $15), with `[31]` carrying the exact figure beside it (`#14245`, 2026-12-02) |
| 31 | `covers this cycle's shortfall` |
| 32 | `Your balance would become $35.00.` |
| 33 | `Add $15.00 once` |
| 34 | `Add capacity` (one-off mode title — the default) |
| 35 | `Add capacity` (monthly mode title) |
| 36 | `A one-off amount adds to your balance. Unused money carries forward.` |

---

## S4 · A cap that has been reached (Store)

```text
┌──────────────────────────────────────────────────────────┐
│  STORE    AT CAP                                         │
│                                                          │
│  [30] cap $5.00                                          │
│  [31] used $5.00                                         │
│       +16.7 GB                                           │
│                                                          │
│  [32] New data is not being accepted. Raise the cap.     │
│                                                          │
│  [33] Change cap                                         │
└──────────────────────────────────────────────────────────┘
```

| # | string |
|---|---|
| 30 | `cap $5.00` |
| 31 | `used $5.00` |
| 32 | `New data is not being accepted. Raise the cap.` — **rendered in red with a warning icon**; the only red state in the panel, reserved for "work has stopped" |
| 33 | `Change cap` |
| 34 | `Processing is paused at your cap. Your data is still being stored, and processing resumes when the cap resets or you add capacity.` |
| 35 | `The graph is full. Everything still works — items outside it are fetched when you search, so they can take a moment longer. Nothing is lost.` |

**Ingest at cap reads:** `[34] Processing is paused at your cap. Your data is still being stored, and processing
resumes when the cap resets or you add capacity.`

**Speed at cap reads:** `[35] The graph is full. Everything still works — items outside it are fetched when you
search, so they can take a moment longer. Nothing is lost.`

---

## S5 · The balance is spent

```text
┌─────────────────────────────────────────────────────────────────────────────────────┐
│  [36] Your balance is spent. We've given you a small, temporary overdraft so the    │
│       service doesn't stop — your caps stay in force while it lasts.                │
│  [37] Add credits, or reduce your overage caps.                                     │
└─────────────────────────────────────────────────────────────────────────────────────┘
```

| # | string |
|---|---|
| 36 | `Your balance is spent. We've given you a small, temporary overdraft so the service doesn't stop — your caps stay in force while it lasts.` |
| 37 | `Add credits, or reduce your overage caps.` |
| 37b | **when no cap is set** — `Your balance is spent. Nothing new is processed or stored until you add credits.` The overdraft is drawn against a cap, so with no ceiling set there is none (`USAGE-AND-OVERAGE.md` §5): `[36]`/`[37]` would be false for that account, and it is the default state. |

---

## S6 · The states, and what each one says

**The earlier version of this section was wrong.** It implied "credits used up ⇒ everything stops", which ignores the
20 % overdraft. There are **five** states per dimension per cycle, and the copy must name the right one.

| state | condition | behaviour | what the customer is told |
|---|---|---|---|
| **A · included** | within the tier's allowance | free | nothing |
| **B · balance** | past included, inside the cap, balance covers it | debited from balance | nothing (the gauges show it) |
| **C · overdraft** | past included, **inside the cap**, balance spent | up to `20 % × (included + cap)` allowed as **debt**, settled next cycle | **[60]** |
| **D · cap** | the cap is reached | stops per dimension | **[61]** |
| **E · overdraft spent** | balance spent **and** any overdraft used — with a ceiling set the ceiling was not reached; **with no ceiling set `cap` *is* the balance**, so this is where that account stops | stops | **[62]** + the consequence line from the matrix below |

### The three state messages

**`[60]` · overdraft (C)** — the service has *not* stopped, and saying so is the point:

> *Your balance is spent. We've given you a small, temporary overdraft so the service doesn't stop. Add more
> credits, or reduce your overage caps.* **`→ Add credits`**

**`[61]` · cap reached (D)** — **not everything resets next cycle**, so the escape hatch is per dimension:

| dimension | does it come back by waiting? |
|---|---|
| **storage** | **no** — the data is held, and the charge is the period's peak. Raising the cap only re-opens the *permission* to keep writing; it cannot lower the charge, and deleting lowers a later cycle's peak |
| **processing** | **yes** — the allowance renews at the start of the next billing cycle |
| **graph** | **no** — nothing frees on a schedule; it stays slower until you buy capacity or the working set changes |

| caps reached | message |
|---|---|
| **storage** | `You've reached the overage cap you set for storage. No more data can be added to memory. Raise the storage cap to continue — deleting data cannot lower this cycle's charge, because storage is billed on its peak.` **`→ Raise the storage cap`** |
| **processing** | `You've reached the overage cap you set for processing. Nothing new is extracted from your data sources. It resumes at the start of the next billing cycle, or you can raise your spending cap and add credits to resume now.` **`→ Add credits and raise the cap`** |
| **graph** | `You've reached the overage cap you set for the graph. Search keeps working, but your least-used data will be slower to come back. Purchase more credits and raise the graph cap for faster search now.` **`→ Raise the graph cap`** |
| **storage + processing** | `You've reached the overage caps you set for storage and processing. No more data can be added to memory, and nothing new is extracted from your data sources. Processing resumes at the start of the next billing cycle; storage does not reset, and deleting data cannot lower this cycle's charge — raise the storage cap to keep the headroom you have paid for.` |
| **storage + graph** | `You've reached the overage caps you set for storage and the graph. No more data can be added to memory, and search will be slower for your least-used data. Neither resets on its own — raise the storage cap and buy graph capacity to continue.` |
| **processing + graph** | `You've reached the overage caps you set for processing and the graph. Nothing new is extracted from your data sources until the next billing cycle (or raise the cap and add credits to resume now), and search will be slower for your least-used data.` |
| **storage + processing + graph** | `You've reached the overage caps you set for storage, processing and the graph. No more data can be added to memory, nothing new is extracted from your data sources, and search will be slower for your least-used data. Only processing resumes at the start of the next billing cycle — storage and the graph do not reset, so both need more capacity to continue.` |

**`[62]` · overdraft spent (E)** — money gone while the caps are not reached, so every line ends in a buying route:

| caps in effect | message |
|---|---|
| **storage + processing** | `No more data can be added to memory, and nothing new is extracted from your data sources. Processing resumes at the start of the next billing cycle, or you can add credits to resume now. Storage does not reset, and deleting data cannot lower this cycle's charge — add credits to resume.` |
| **storage only** | `No more data can be added to memory. Add credits to resume now — nothing frees up by waiting, and deleting data does not free this cycle's capacity, because storage is billed on its peak.` |
| **processing only** | `Nothing new is extracted from your data sources. It resumes at the start of the next billing cycle, or you can add credits to resume now.` |
| **storage + graph** | `No more data can be added to memory, and search will be slower for your least-used data. Add credits and buy graph capacity to resume — deleting data cannot lower this cycle's charge, because storage is billed on its peak.` |
| **processing + graph** | `Nothing new is extracted from your data sources, and search will be slower for your least-used data. Processing resumes at the start of the next billing cycle, or you can add credits and buy graph capacity to resume now.` |
| **graph** | `Search will be slower for your least-used data, exactly as it is now — the graph only slows, and nothing is lost. Buying more graph capacity needs credits in the balance first.` |
| **storage + processing + graph** | `No more data can be added to memory, nothing new is extracted from your data sources, and search will be slower for your least-used data. Processing resumes at the start of the next billing cycle; storage and the graph do not reset, so both need credits or more capacity to continue.` |
| **any pair or all three** | **every subset above has its own row and its own `[62]`** — all seven are enumerated, so there is no composed variant to approve and none is rendered |

⚠️ **Three things corrected here, flagged rather than silently changed:** *"Storage does not rest"* → **"Storage does
not reset"**; *"Continue as is will lead"* → **"Continuing as things are will make search slightly slower"**; and the
*"Nothing recurs."* reassurance is deleted from `S4-32`, because a line that only exists to pre-empt a worry reads as
noise.

**"Fast layer" and "search cache" are both retired.** The working noun is **graph**, with the explanation the owner
supplied alongside it — *"We mirror some of your data to a graph for faster search."* It earns its jargon in the same
breath, which neither of the alternatives did.

### The 80 % / 100 % emails fire on **contracted capacity** (included + cap) — never on the tier number alone where a cap is set

**Extraction is the exception in the other direction:** its percentage needs a cap to exist at all, which is
why `[44]`/`[45]` are written against `{cap}` and ship with the allowance (§9 of `USAGE-AND-OVERAGE.md`).

**`{capacity}` is the contracted capacity** — the included amount plus any cap the customer has set. That is the
denominator `USAGE-AND-OVERAGE.md` §5.3 rule 1 requires (*"`tier + cap` for RAM and storage … never the tier
alone"*), so the Store and Speed subjects name it — `[42]`/`[43]` and `[40]`/`[41]` — while the Ingest subject names
`{cap}`, which is rule 1's extraction exception. §5 lists a bare percentage among the things we never show, so no
subject is left without a denominator.

#### Ingest

> **Subject:** `[44] Processing is at {n}% of your {cap} processing capacity`
> **Body:** `[45] You've used {spent} of your {cap} processing capacity this cycle — {n}%. At this rate you will
> reach your ceiling around {date}. Your data is still saved, and it stops being processed once the cap is reached;
> processing resumes at the start of the next billing cycle, on the {day} of the month. To keep processing now, add
> credits to your balance and raise your spending cap on processing.` **`[46] → Add credits and raise the cap`**

#### Store

> **Subject:** `[42] Your storage is at {n}% of your {capacity} storage capacity`
>
> **Body:** `[43] Your stored data is at {n}% of the {capacity} of storage your plan and your caps cover this cycle.
> Once it reaches a cap you have set, new data stops being accepted. If you have not set a cap, storage past your
> allowance is billed at your
> per-GB rate until your balance runs out — after that nothing new is stored until you add credits.`
> **`[47] → Raise the storage cap`**

#### Speed

> **Subject:** `[40] Your graph is at {n}% of your {capacity} graph capacity — nothing is lost`
>
> **Body:** `[41] The part of your memory kept in the graph for faster search is {n}% of your {capacity} graph
> capacity. Search keeps working across everything; items outside the graph are fetched when you search, so they can
> take a moment longer.` **`[48] → Add graph capacity`**

**State C, D and E each have a one-line notice of their own** (panel + email), because they ask for different
actions: *add credits* (C, E) versus *raise the cap* (D), and a customer who is at D with an empty balance needs both.

---

## S7 · The pricing page block

> **Ingest** — `[70] turns your documents and agent sessions into memory.` `[71] Included: {X} tokens a month.`
> `[72] Beyond that: $1.50 per million tokens.`
>
> **Store** — `[73] keeps everything you save.` `[74] Included: {X} GB.` `[75] Beyond that: $0.30 per GB-month,
> billed on the highest amount you held during the period.`
>
> **Speed** — `[76] your most-used memory answers instantly.` `[77] Included: {X} MB.` `[78] Add capacity for more;
> nothing is ever lost when it fills.`

---

## Approval index — reply per screen and number

| screen | numbers | what it covers |
|---|---|---|
| **S1** | 1–9, 10–15 | the capacity page: balance, funding, aggregate bar, three gauges and their grounding |
| **S2** | 16–20 | caps committing more than the balance |
| **S3** | 23, 25–29, 30b, 30–36 | the funding modal, both modes |
| **S4** | 30–35 | a cap reached: storage, ingest, graph |
| **S5** | 36–37, 37b | the balance spent, with and without a cap set |
| **S6** | 40–48 | the three alert emails and their buttons |
| **S6 (states)** | 60–62 | the three state messages and the per-subset consequences |
| **S7** | 70–78 | the pricing-page block |

Numbers are **per screen**, so `S4-32` and `S3-32` are different strings. Reply `S3-25 yes`, `S2-17 change to …`.

**`S3` carries no `24`.** The number is unused — no string in this document carries it, so a reply naming `S3-24`
resolves to nothing. The index above is the complete set of numbers that exist; a number absent from it has no
string to approve.

## What is decided vs what is still a placeholder

| item | state |
|---|---|
| the three names (Ingest · Store · Speed) | **decided** (owner, 2026-11-25) |
| rate — store $0.30/GB-month, speed $85/GB-month | **decided** |
| rate — ingest $1.50/M extractor tokens | **recommended** — stated in `#14245`'s consolidated capacity spec; `#14275` is still **OPEN** and records it as awaiting the owner's word |
| storage billed on period peak · USD only · balance never expires · tier does not roll over | **decided** |
| the `{X}` included amounts per tier | **open** — an owner decision, not an arithmetic one (`USAGE-AND-OVERAGE.md` §9 decisions 1 and 2; ingest also needs `#14275`) |
| the ingest allowance shown in tokens vs documents | **open** — my recommendation is documents/sessions as the headline, tokens as the fine print |
| every sentence above | **needs your approval or redline, by number** |
