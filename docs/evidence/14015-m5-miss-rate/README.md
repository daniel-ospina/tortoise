---
title: "#14015 M5 — the miss rate per tenant, and the curve that sizes the working-set allowance"
type: evidence
domain: platform
doc_status: live
created: 2026-11-21
re_cut: 2026-12-18
subjects.team: epistemic-team
aboutSubjects: cache window, residency, working-set allowance, miss rate, fault-in
aboutObjects: "#14015, #13989, #13103, #13082, SEARCH-ARCHITECTURE.md §7, SEARCH-ARCHITECTURE.md §8, SEARCH-ARCHITECTURE.md §9, STORAGE-ARCHITECTURE.md §17.4, #12186, #11758, #14196, #15448"
---

# M5 — the miss rate per tenant, and the curve that sizes the allowance (re-cut 2026-12-18)

**Verdict: the curve exists, it is measured, and it does NOT have a knee — so the allowance has to be
sized from an absolute miss bar, and at the bar this record declares (10 %) the shipped windows are
already at the flattening point for the tenant §8 describes.** At §8's own reference tenant (~150 MB of
graph) the shipped windows leave **9.1 %** miss on the entity dictionary and **5.4 %** on claims
(solo, 77 MB), falling to **5.2 % / 1.3 %** at pro and **0 % / 0 %** at team — where a 615 MB window
over a 150 MB tenant evicts nothing at all.

**The number `#13989` asked for, stated in tenant MB.** The largest tenant a window still holds at a
**10 %** miss bar:

| | solo (77 MB) | team (615 MB) |
|---|---|---|
| `:Object` | 160 MB | 1275 MB |
| `:Point` | 184 MB | 1468 MB |

⇒ **solo ≈160–185 MB of tenant graph, team ≈1.3–1.5 GB.** Past that the miss rate climbs steeply on
both labels (`:Object` 9.1 % → 19.1 % at 300 MB; `:Point` 5.4 % → 27.0 %), so that is where a customer
starts being nudged to pay more.

⛔ **There is no knee to find, and that is the finding rather than a gap in it.** Neither label's curve
flattens under "a doubling removes < 2 pp": `:Object` gives a slowly declining **9.4 – 14.0 pp per
doubling after the first** (its first step, `0.05→0.10`, removes 14.3 pp and is excluded for that
reason), and `:Point` decays faster — from its steepest doubling (**27.1 pp** at
`0.15→0.30`) down to **5.8 pp** at `0.50→1.00` — without ever reaching the bar. **So "good enough"
must be a declared bar, not a discovered knee** — which is why §5 publishes the answer at five bars
instead of one.

**And the larger lever is not a megabyte: it is the policy.** At the coverage the shipped windows
actually use (`F ≈ 0.5`), ordering residency by usage instead of at random removes **47.2 pp**
(`:Object`) and **37.2 pp** (`:Point`) — against **9.4 pp** (`:Object`) / **5.8 pp** (`:Point`)
from doubling the window. `#13989`
criterion 1 is the larger lever by a wide margin.

✅ **Both operands are now commensurable.** Since `#14196`'s re-cut the query sampler draws **with
replacement** ∝ mass, so an arm estimates the mass distribution it claims to: at `F = 0.5` the
`:Object` arm reads 8.8 % against the curve's 9.4 %, and `:Point` 8.4 % against 5.8 % — within
sampling noise at 250 draws. The policy deltas are arm readings (§7) and the doubling figures are
curve readings (§3), and the ratio between them is now a measurement rather than a sampler artefact.

**Two further answers this re-cut adds, both from the same artifact.** §11 states the **marginal value
of an extra MB** — and it is set by the WINDOW, not by the tenant: at solo's 77 MB the next MB removes
**0.174** pp of `:Object` fault-in at a 150 MB tenant and **0.239** pp at a 1200 MB one, while at
team's 615 MB it removes **0.022** pp. §12 states the **relationship between the miss rate and the tier
price** from measurement: **MB per USD is flat to within 2 % across the three tiers** (8.40 / 8.46 /
8.56 MB of `:Object` tenant held at the bar, per USD/month), so **a bigger tier buys a bigger tenant at
the same miss rate, never a lower miss rate per dollar.**

- **Artifact:** [`measurement.json`](./measurement.json)
- **Instrument:** `tools/miss_rate_m5.py` · **git head:** `244b23fa96fe` — the head these figures are
  ANCHORED to: the artifact's `git_head`, pinned against this line and against the instrument's bytes
  at that commit. The run side (`244b23fa96fe`) is recorded as `provenance.run_git_head`, and in this
  cut the two are the SAME commit: the run was taken at the commit carrying the corrected instrument,
  so the bytes that ran are the bytes at the anchor. `provenance.run_committed_at` is that
  commit's own `%ct` and must not postdate `generated_at`, so an anchor can never be substituted for
  a run head unnoticed.
- **Corpus:** `~/.tortoise/session-events/*.jsonl` — 50 files, 761 lines
- **Labels measured:** `:Point` (772 nodes, 250 queries per weighting) and `:Object` (1000 nodes,
  250 per weighting). **No aggregate across labels is published anywhere** (`#13989`'s rule).
- **Retrieval mode:** `keyword_only` — a figure about the **lexical** leg, which is precisely the leg
  §6.2 keeps in the graph and therefore the leg a window bounds. It is **not** a figure about the
  fused production read, and no such claim is made (§13 says why this box cannot measure the other leg).
- **This is M5 from `SEARCH-ARCHITECTURE.md` §9.** Not `STORAGE-ARCHITECTURE.md` §15's M5, which asked
  where the vector index lives and was answered 2026-11-07.

---

## 1. What was asked, and what a "miss" is

`SEARCH-ARCHITECTURE.md` §9 M5 asks for *"the miss rate per tenant"*, and says what it decides:
*"the compute/IOPS/egress tier"*. The owner's acceptance criterion for the window size (`#13989`,
2026-11-20, verbatim) is what made that a question about a **curve** rather than a number:

> *"it's basically an amount that's good enough the system works and they don't have to increase what
> they pay all the time (because postgres is cheap so we can offer a lot without breaking our margins
> and because falkorDB excess is evicted), so ideally we're not nudging them to pay more and more and
> more after only a week or two."*

`#13103` **specifies** the window **with fault-in**: a demoted region is evicted and restored on demand
(measured **0.03 s** index-dropped; 1.585 s with the fulltext index kept). So a query whose canonical
node is not resident is **not an error** — it is a **Postgres read**. That is the cost quantity, and it
is exactly what `STORAGE-ARCHITECTURE.md` §17.4.3 says is *"PRICED but conditional on a miss RATE no
tenant exists to provide"*. (§13 records the one gap: the fault-in window is `#13103`'s SPECIFICATION,
and its implementation — PR `#15448` — is not merged at this head.)

**Two quantities, and they are never added into one number:**

| quantity | definition | what it decides |
|---|---|---|
| **`fault_in_rate`** | share of queries whose canonical is **not resident** | **THE M5 NUMBER.** With fault-in armed this is a record read: network + IOPS + egress. It is what a bigger window buys down. |
| **`miss_resident`** | share of **resident** queries the lexical leg still cannot return at depth 50 | **A FLOOR NO WINDOW CAN BUY UNDER** — the leg's own unreachability (§6.2: no coordination factor, no length normalisation) |

`miss = fault_in_rate + miss_resident × resident_query_share`, and the instrument **refuses to
publish** if that identity does not hold (invariant 3).

---

## 2. The curve

The window keeps `F` of the tenant's graph resident. Residency is scored by **usage** (`#13989`
criterion 1), so the resident set is the highest-usage nodes and the fault-in rate is the complement
of that population's **Lorenz curve**:

```text
fault_in_rate(F) = 1 − (the share of QUERY MASS carried by the hottest F of nodes)
```

| coverage `F` | 0.02 | 0.05 | 0.10 | 0.20 | 0.30 | 0.40 | 0.50 | 0.60 | 0.70 | 0.80 | 0.90 | 1.00 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `:Object` fault-in | 71.6 % | 51.4 % | 37.1 % | 23.1 % | 16.7 % | 12.6 % | 9.4 % | 6.8 % | 4.8 % | 3.0 % | 1.4 % | 0 % |
| `:Point` fault-in | 86.9 % | 74.2 % | 59.9 % | 37.0 % | 20.7 % | 11.0 % | 5.8 % | 2.7 % | 1.0 % | 0.3 % | 0.1 % | 0 % |

Concentration, measured on the real corpus: the hottest **1 %** of `:Object` names carry **16.6 %** of
all recurrences and the hottest **10 %** carry **62.9 %**; for `:Point` the same figures are **8.3 %**
and **40.1 %**. Fitted Zipf exponents: **0.95** (`:Object`), **0.65** (`:Point`).

⚠️ **The two labels behave differently, and the difference is not noise — it is the leg.** `:Object` is
near-log-linear (a roughly constant pp per doubling, §3); `:Point` decays faster and steeply. Any
sentence that says "the window costs X %" without naming the label is averaging two different laws,
which the epic's own rule forbids.

---

## 3. The marginal value — pp removed per **doubling** of the window

pp/MB is **tenant-size dependent by construction** (`W = F × S`: a bigger tenant spends more MB per
unit coverage), so it is not a property of the curve. A **doubling** is dimensionless — the same number
for a 150 MB tenant and a 1200 MB one — and it is what *"pay more and more and more"* is actually a
question about. §11 publishes the pp/MB reading as well, because the question "*how much is the next
megabyte worth*" is asked in MB and not in doublings.

| doubling | 0.05→0.10 | 0.10→0.20 | 0.15→0.30 | 0.20→0.40 | 0.30→0.60 | 0.40→0.80 | 0.50→1.00 |
|---|---|---|---|---|---|---|---|
| `:Object` pp removed | 14.3 | 14.0 | 12.3 | 10.5 | 9.8 | 9.6 | 9.4 |
| `:Point` pp removed | 14.3 | 22.9 | 27.1 | 26.0 | 18.1 | 10.6 | 5.8 |

⚠️ **Seven columns, not six — the grid is the artifact's own `doubling_grid`** (`0.05 / 0.10 / 0.15 /
0.20 / 0.30 / 0.40 / 0.50`), so every value sits under the interval it was computed over. A six-column
table tempted a reader (and this record, once) to carry the **27.1 pp** peak — computed over
`0.15→0.30` — into the `0.20→0.40` column, where the artifact holds **26.0 pp**.

⛔ **`:Object` has no knee, and reporting one would invent it.** **After the first doubling** its curve
removes **9.4 – 14.0 pp per doubling** all the way to full residency — the first step,
`0.05→0.10`, is the one that removes 14.3 pp, and it is excluded from the range for that reason. A curve
with a constant pp-per-doubling never flattens: **for the entity dictionary "good enough" must be an
absolute miss bar, because there is no flattening point to find.**

`:Point` decays faster — **27.1 pp** at its peak doubling (`0.15→0.30`), **26.0 pp** at `0.20→0.40`,
down to **5.8 pp** at `0.50→1.00` — **but it does not reach the declared 2 pp-per-doubling bar
either**, so under that criterion it has no knee. Its
flattening is real in the sense that matters for sizing (a doubling past `F = 0.5` buys little) and
absent in the strict sense. Both statements are published rather than one of them.

---

## 4. The shipped windows — what a tier actually buys

Windows in this committed run were **read from `product/pricing.json` at measurement time**
(`max_graph_storage_mb`: solo **77**, pro **102**, team **615** — the pre-Option-B derived defaults;
Option B on 2026-12-18 later confirmed **75 / 100 / 600** MB in `product/pricing.json`, which
`tools/miss_rate_m5.py` reads directly on any future run). ⛔ This measurement changes no window
and no price; `#11758` is the owner's.

Fault-in rate, per label, per tenant size (`S` is the tenant's graph in MB; `F = min(1, W/S)`):

### `:Object` — the entity dictionary

| tenant graph `S` | **solo** (77 MB) | **pro** (102 MB) | **team** (615 MB) |
|---|---|---|---|
| 75 MB | 0 % (fully resident) | 0 % (fully resident) | 0 % (fully resident) |
| 150 MB (§8's reference) | 9.1 % (F = 0.51) | 5.2 % (F = 0.68) | 0 % (fully resident) |
| 300 MB | 19.1 % (F = 0.26) | 15.0 % (F = 0.34) | 0 % (fully resident) |
| 600 MB | 32.5 % (F = 0.13) | 26.6 % (F = 0.17) | 0 % (fully resident) |
| 1200 MB | 47.4 % (F = 0.06) | 41.4 % (F = 0.09) | 9.1 % (F = 0.51) |

### `:Point` — the claim population

| tenant graph `S` | **solo** (77 MB) | **pro** (102 MB) | **team** (615 MB) |
|---|---|---|---|
| 75 MB | 0 % (fully resident) | 0 % (fully resident) | 0 % (fully resident) |
| 150 MB (§8's reference) | 5.4 % (F = 0.51) | 1.3 % (F = 0.68) | 0 % (fully resident) |
| 300 MB | 27.0 % (F = 0.26) | 16.8 % (F = 0.34) | 0 % (fully resident) |
| 600 MB | 53.1 % (F = 0.13) | 43.5 % (F = 0.17) | 0 % (fully resident) |
| 1200 MB | 70.1 % (F = 0.06) | 64.2 % (F = 0.09) | 5.4 % (F = 0.51) |

⚠️ **Read the cells, not the row shapes.** Every `0 %` above is a **fully-resident** graph, which is
the absence of a window rather than a good miss rate — a team tenant below 615 MB evicts nothing, so
its cell says nothing about the window's quality. The informative cells are the ones where `W < S`.

⚠️ **`S` is not measured here and cannot be.** §8's "complete graph ≈150 MB" is an **estimate** from a
sampling instrument with known omissions that bias it **low** (blind to the HNSW `vectorset`, excludes
per-graph overhead), so the 150 MB row is the reference and the rest bracket a real spread.

---

## 5. Where it flattens — the number `#13989` needs

Inverting §4: **the largest tenant a tier's window still holds at or below a given miss bar.** This is
the "not nudged in week two" number, because it is a tenant **size**, not a rate.

| miss bar | `:Object` — solo | `:Object` — team | `:Point` — solo | `:Point` — team |
|---|---|---|---|---|
| ≤ 20 % | 318 MB | 2540 MB | 250 MB | 2000 MB |
| ≤ 10 % | 160 MB | 1275 MB | 184 MB | 1468 MB |
| ≤ 5 % | 112 MB | 893 MB | 146 MB | 1169 MB |
| ≤ 2 % | 90 MB | 715 MB | 120 MB | 960 MB |
| ≤ 1 % | 83 MB | 664 MB | 110 MB | 876 MB |

**⇒ The flattening point, stated plainly:**

- **solo (77 MB): ≈160–185 MB of tenant graph** — `:Object` 160 MB, `:Point` 184 MB at the 10 % bar,
  i.e. within 15 % of each other. Above it the miss rate climbs steeply on both labels
  (`:Object` 9.1 % → 19.1 % at 300 MB; `:Point` 5.4 % → 27.0 %), so a solo tenant past ~160 MB of
  graph is the shape that gets nudged.
- **team (615 MB): ≈1.3–1.5 GB of tenant graph** — `:Object` 1275 MB, `:Point` 1468 MB. Team's window
  is **7.99×** solo's and the covered tenant size scales with it (615/77 = 7.99; 1275/160 = 7.97;
  1468/184 = 7.98).
- **The bar is the assumption, not the curve.** Under a stricter bar the same two labels give
  ≈83 MB / ≈110 MB (1 %) and at 20 % ≈318 MB / ≈250 MB. Because no label has a knee (§3), the bar
  **is** the decision, which is why every bar is published rather than one.

⚠️ **Every figure in this section is a fault-in rate read off a curve measured on a recurrence-weighted
query set.** It is not an observed tenant reading (§13), and it is not a promise about a specific
customer's traffic.

---

## 6. What the measurement assumes, and how far that moves the answer

The curve's input is **query mass**, and no read ledger exists on this box (`§17.4.6` forbids the
tenant-wide `read_ledger` as a product input in any case). So:

**THE ASSUMPTION: a tenant's query mass is proportional to how often a node's identity RECURS across
that tenant's real captured work.** The recurrence unit is the session RECORD for `:Object` (the
`#11901` harvest's own `records` count — one owner of that definition) and the turn for `:Point` (a
majority-of-terms match over the same turns the population is built from). The mass is a **relative**
weight within a label and is never compared across labels.

**How far it moves the answer is measured, not asserted.** Re-running the curve over a Zipf family —
the shape family the observed distributions sit in, and the generator is label-independent:

| exponent | mass at top 10 % — `:Point` | mass at top 10 % — `:Object` | flattening @150 MB — `:Point` | flattening @150 MB — `:Object` |
|---|---|---|---|---|
| 0.6 (flatter than `:Point`'s fit) | 36.4 % | 36.8 % | never | never |
| 0.8 | 51.8 % | 52.6 % | never | never |
| 1.0 | 68.2 % | 69.3 % | 142.5 MB | 142.5 MB |
| 1.2 (steeper than either) | 81.9 % | 83.1 % | 90.0 MB | 90.0 MB |
| observed | 40.1 % (fit 0.65) | 62.9 % (fit 0.95) | see §5 | see §5 |

⚠️ **One table, TWO mass columns and TWO flattening columns.** The generator is label-independent, but
`zipf_masses` normalises by population size, so the same exponent over 772 `:Point` nodes and 1000
`:Object` nodes is **not the same curve** — quoting one label's column for both is how this record once
published `:Point`'s masses under a sentence claiming they covered `:Object`. The flattening columns
can differ for the same reason, so each label's value is printed under its own header rather than
borrowed for the other (in this cut both read 142.5 MB at exponent 1.0, which is a coincidence of the
criterion at this grid and not an identity).

**Direction:** a flatter usage distribution makes the window **less** valuable (the curve moves toward
the uniform line and flattens *later or never*); a steeper one makes it **more** valuable and moves the
answer down. Both observations sit on the flat side of this table, which is why the declared bar does
most of the work in §5.

⚠️ **The control that keeps this honest.** Every arm is also measured under **uniform** query
weighting, where `fault_in_rate == 1 − F` **by arithmetic** and nothing ever flattens. That is not a
defect — it is exactly what M2's sampler could see, because M2 drew its queries uniformly at random.
**M2's finding that no eviction order beats any other is therefore a property of its SAMPLER and
cannot be evidence about a usage-ordered window.** The two readings side by side, at the same graph
state:

| coverage | `:Object` mass reads | `:Object` uniform reads | `:Point` mass reads | `:Point` uniform reads |
|---|---|---|---|---|
| 0.75 | 3.6 % | 26.8 % | 0.4 % | 28.4 % |
| 0.50 | 8.8 % | 49.6 % | 8.4 % | 52.4 % |
| 0.25 | 16.0 % | 77.6 % | 30.4 % | 75.2 % |

---

## 7. The policy is worth more than the megabyte

Same query set, same coverage, two residency orders — mass-ordered (usage, `#13989` criterion 1) vs a
seeded random order (the shape a creation-recency window approximates when age is unrelated to use):

| coverage | `:Object` usage | `:Object` random | Δ | `:Point` usage | `:Point` random | Δ |
|---|---|---|---|---|---|---|
| 0.75 | 3.6 % | 29.6 % | 26.0 pp | 0.4 % | 23.2 % | 22.8 pp |
| 0.50 | 8.8 % | 56.0 % | 47.2 pp | 8.4 % | 45.6 % | 37.2 pp |
| 0.25 | 16.0 % | 77.2 % | 61.2 pp | 30.4 % | 74.0 % | 43.6 pp |

**At `F ≈ 0.5` — the coverage the shipped windows use on a 150 MB tenant — the ordering is worth
37.2 – 47.2 pp against 9.4 pp (`:Object`) / 5.8 pp (`:Point`) from a doubling of the window.**
The policy is the lever; the
allowance is the dial. This is the measurement that says `#13989` criterion 1 is load-bearing rather
than a refinement — and it is also the reason the shipped windows look adequate in §4: they are
adequate *because* residency is usage-ordered, not regardless of it.

✅ **The two surfaces are commensurable, and this is measured rather than argued.** *Within* the
table above the comparison is like-for-like — every cell is an **arm** reading over the same query
set, so the Δ column is sound. The arm and the curve in §3 also agree: since `#14196`'s re-cut
`weighted_sample` draws its 250 queries **with replacement** ∝ mass, so a node carrying more mass can
occupy several queries instead of being capped at one. Measured directly against the sampler, on a
Zipf(0.95) / n = 1000 population at `F = 0.5` where the true cold-half share is 0.109, the sampler now
returns the true mass share at both n = 250 and a census n = 1000 instead of the without-replacement
0.237 / 0.500. Across the grid the arm reads sit within sampling noise of the curve at n = 250 (e.g.
at `F = 0.50` `:Object` 8.8 % arm vs 9.4 % curve; `:Point` 8.4 % vs 5.8 %), so §3's curve-derived
doubling gain and this section's arm-derived Δ are two readings of the same distribution.

---

## 8. The floor, and the caveat that makes it a side finding

`miss_resident` — the share of **resident** queries the lexical leg still cannot return at depth 50:

| label | complete graph, mass reads | complete graph, uniform reads | M2's reading (uniform, complete) |
|---|---|---|---|
| `:Object` | 0.0 % | 0.0 % | ceiling 1.0 |
| `:Point` | 34.4 % | 26.4 % | 28.7 % |

⚠️ **This floor MOVED with the corpus, and the movement is worth reading rather than smoothing.** The
first cut of this record measured the same cell on a smaller harvest; on this corpus the `:Point` floor
is 34.4 % under mass reads and 26.4 % under uniform. 34.4 % sits above M2's 28.7 % and 26.4 % below it,
so the two readings bracket it in the same order — a useful cross-check between two instruments on two
corpora — and the spread is the depth-50
reachability of a population whose size and composition both changed.

⛔ **But the floor is NOT a production number, and this is the one figure in the bundle that must not
be carried out of its context.** `found@deep` is a rate at a fixed depth 50, so it depends on **how
many documents compete for those 50 ranks**. At production scale (tens of thousands of nodes) *far
more* documents compete for the same 50, so **34.4 % is a LOWER bound on the production ceiling, not
an estimate of it.** Read its direction and order of magnitude, never its decimal.

The `fault_in_rate` — the M5 number, and the whole of §2–§5 — is a **residency** question and is not
affected this way. That asymmetry is why the curve is the deliverable and the floor is a side finding.

⚠️ **A second-order effect worth naming, because it is visible in the arms and would otherwise look
like an error.** On `:Point` the TOTAL miss rate is **non-monotone** in window size: complete graph
34.4 %, `F = 0.75` 29.6 %, `F = 0.50` 27.6 %, `F = 0.25` 43.6 %. It dips and then rises, because (a)
the unreachable claims are concentrated in the cold tail a usage window evicts first and (b) fewer
documents compete for the depth-50 ranks. **This is not an argument for a smaller window** — the
fault-in rate, which is the cost, rises monotonically as the window shrinks — it is the reason the two
quantities are published separately.

---

## 9. What this does **NOT** say

- ⛔ **No price.** `product/pricing.json` is the owner's (`#11758`). §12 states what a dollar buys; it
  does not set a rate, and nothing here is a recommendation to change one.
- ⛔ **No window change.** The shipped values are read from the price artifact and asserted equal to it
  in `tests/test_miss_rate_m5.py`.
- ⛔ **No aggregate across labels** (`#13989`: *"per label, never aggregate"*). There is no row anywhere
  in this bundle that pools `:Point` and `:Object`.
- ⛔ **No capture caps, no retention change** (`#4010`).
- ⛔ **No claim about the fused read.** `retrieval.mode` is `keyword_only`; the vector leg did not run
  and is not bounded by a graph window once it moves to Postgres (§3).
- ⛔ **No claim about the `:Subject` / `:Source` / `:Event` legs.** `:Subject` shares `:Object`'s
  harvest class and leg and is not separately populated; `:Source`/`:Event` are anchored/key reads a
  window does not move the same way.
- ⚠️ **Not a read ledger.** The mass is a recurrence proxy (§6). The ledger
  (`tortoise/read_ledger.py`) is the instrument that would replace it, and `#14011` carries that wiring.
- ✅ **The arm/curve ratio is calibrated since `#14196`'s re-cut.** The arms draw 250 queries
  **with replacement** (§7), so their absolute rates agree with the modelled curve within sampling
  noise, and `tools/miss_rate_m5.py` labels `retrieval.mode` from the legs that ran (`legs_seen`)
  rather than from embedder availability — so a box with the embeddings extra installed cannot record
  `hybrid` for a lexical-only run. The bundle's `provenance.tool_sha256` is pinned to the fixed
  instrument.

---

## 10. Reproducing

```bash
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"
# ⛔ --out points somewhere OTHER than this bundle: re-running over it would
#    overwrite the artifact you are comparing against.
uv run python tools/miss_rate_m5.py --points 900 --objects 1000 --sample 250 \
    --out /tmp/m5-miss-rate.json
```

The run builds **18 graphs** (9 per label: 1 complete + 2 policies × 4 windowed coverages) and
**drops none**; `test_lane.py down` disposes of them, which is the intended path.

**What a re-run reproduces, measured across runs of this instrument.** The **curve** is arithmetic on
a mass distribution derived from the corpus with no sampling in it, so on a fixed corpus it is exact;
the **arms** contain seed-fixed sampling and the lexical leg breaks near-ties on engine-internal
document ids. The previous cut measured two full runs at one head on a fixed window and found them
byte-identical outside `generated_at` and `params.graph_prefix` (a per-run graph nonce). **Measured in
THIS cut on the live corpus:** the two runs at this head differed because `~/.tortoise/session-events/`
was appended to between them (`definite` names 230,041 → 230,123, the `:Object` curve cells move at the
4th decimal, and the arm-derived policy Δ at `F ≈ 0.5` moves 47.2 → 46.8 pp); no published conclusion
moves. The second run is a reproduction and is not committed; the committed artifact is the first.

⚠️ **And this corpus is LIVE.** `~/.tortoise/session-events/*.jsonl` is appended to by the sessions
working on this box, so the harvest's absolute counts move between cuts (`definite` names
233,173 → 257,328 → 230,041 across the previous published cut, the intermediate cut in this PR, and
this one) and the `:Object` curve with them. That is a real
reading of a live corpus rather than a reproducibility claim, and it is why the conclusions in
§3–§7 rest on gaps of tens of points and never on a decimal.

`tests/test_miss_rate_m5.py` pins the arithmetic, the four invariants the artifact can carry
(**2, 3, 4, 5** — the demoted-return guard, the decomposition, the delivered coverage, and the
curve sitting above the identity that `lorenz()` refuses to go below; the identity is
`covered_mass([1] * nodes, F)` — not `F`, because the retained node count is rounded — and the
bundle stores the coverage, the covered mass and the node count, so it IS checkable on it), the one it cannot (INVARIANT 1 has no subject in a
bundle that stores counts rather than per-query ids), the
tool's sha256 against `tools/miss_rate_m5.py`, and **every cell of every table above, recomputed from
`measurement.json` at the row and column it is printed under**. A figure that is merely true somewhere
in the artifact — the `:Point` peak quoted under the wrong doubling interval, or one label's mass
column printed for both — fails the pin. ⚠️ **What the pins do NOT cover, so this paragraph is not
read as more than it is:** the membership arms check `x.y %` and `x.y pp` figures against the set of values
the artifact renders, and the table arms recompute every cell of every FIGURE table. A prose **size**
(`≈1.3 GB`, `1275 MB`) is therefore **not** pinned — and the size sentence is exactly the form `#13989`
receives the answer in. Nor does membership catch a wrong prose `%` that coincides with another cell's
value; that class is caught by recomputing the cell, not by membership. It cannot re-derive a run —
only a re-run can — and nothing here claims otherwise.

---

## 11. The marginal value of each extra MB — and why the WINDOW sets it, not the tenant

§3 answered in doublings because a doubling is the dimensionless unit. The owner's question is asked in
megabytes, though ("*an amount that's good enough*"), so this section reads the same curve in pp per MB
— the artifact's `marginal` block, which reports each interval's slope at the interval's **midpoint** so
a mid-interval slope is never mistaken for a local derivative.

**pp of fault-in rate removed per MB, at the interval containing each shipped window** (the bracket in
parentheses is the coverage interval the slope was computed over, so the cell can be re-read at any `S`
through `W = F × S`):

| pp removed per MB — `:Object` | **solo** (77 MB) | **pro** (102 MB) | **team** (615 MB) |
|---|---|---|---|
| 150 MB | 0.174 (0.5→0.6) | 0.138 (0.6→0.7) | 0 (fully resident) |
| 300 MB | 0.184 (0.25→0.3) | 0.136 (0.3→0.4) | 0 (fully resident) |
| 600 MB | 0.272 (0.1→0.15) | 0.195 (0.15→0.2) | 0 (fully resident) |
| 1200 MB | 0.239 (0.05→0.1) | 0.239 (0.05→0.1) | 0.022 (0.5→0.6) |

| pp removed per MB — `:Point` | **solo** (77 MB) | **pro** (102 MB) | **team** (615 MB) |
|---|---|---|---|
| 150 MB | 0.209 (0.5→0.6) | 0.111 (0.6→0.7) | 0 (fully resident) |
| 300 MB | 0.479 (0.25→0.3) | 0.325 (0.3→0.4) | 0 (fully resident) |
| 600 MB | 0.399 (0.1→0.15) | 0.364 (0.15→0.2) | 0 (fully resident) |
| 1200 MB | 0.238 (0.05→0.1) | 0.238 (0.05→0.1) | 0.026 (0.5→0.6) |

**Three readings, and the first is the one that answers "where does it stop buying".**

1. **The marginal is set by the WINDOW, not by the tenant.** Read *down* a column: the same 77 MB buys
   0.174 pp/MB on a 150 MB tenant and 0.239 on a 1200 MB one — an **8×** change in tenant size moves
   the marginal by ~14–37 %, while the **8×** change in window (77 → 615 MB) moves it by **9.2×**
   (`:Point`: 0.238 → 0.026) to **10.9×** (`:Object`: 0.239 → 0.022). That is not a
   coincidence: with `F = W/S`, `d(fault_in)/dW = −(d(fault_in)/dF)/S`, and for a log-linear curve the
   `S` cancels — so **the marginal MB is worth less because the WINDOW is bigger, not because the
   tenant is**.
2. **At team's window the next MB is nearly free of value.** 0.022 pp (`:Object`) / 0.026 pp
   (`:Point`) per MB is ~**9–11×** below solo's. A team tenant is either fully resident (nothing is
   evicted, so the marginal is 0 by construction) or large enough that the window sits on the flat tail
   — there is almost no tenant size at which team's 615 MB is on the productive part of the curve.
3. **Where it stops, per tenant size, at the declared 0.10 pp/MB criterion** (the artifact's
   `flattening.per_tenant_size`, so this is a threshold someone declared and not a discovered knee):

| tenant graph `S` | 75 MB | 150 MB | 300 MB | 600 MB | 1200 MB |
|---|---|---|---|---|---|
| `:Point` flattens by | 60 MB | 120 MB | 210 MB | 300 MB | 480 MB |
| `:Object` flattens by | not reached | 143 MB | 180 MB | 180 MB | 240 MB |

   ⚠️ **This is the one table whose criterion is S-DEPENDENT by construction, and it is published with
   that caveat rather than instead of it.** A bigger tenant needs more MB to reach the same coverage, so
   the MB at which a *fixed* pp/MB threshold is crossed grows with `S` — while the corresponding
   COVERAGE (`w_mb / S`) falls. The scale-free statement stays §3's: no label reaches the 2 pp-per-
   doubling bar at all, so no knee exists in the shape.
   ⛔ **Team's 615 MB is above every cell of this table, at every tenant size** — which is the
   measured form of "*we're not nudging them to pay more*": a tenant big enough for team's window to
   bind is already past the point where more MB helps.

---

## 12. The miss rate and the tier price — stated from measurement, never estimated

⛔ **This section sets no price and recommends none.** It answers one question the issue asks for —
*what is the relationship between the miss rate and the tier's price* — and it answers it as a ratio
between two published quantities: the **measured** covered tenant (§5) and the **owner's** price
(`product/pricing.json`). Both are inputs; neither is a decision taken here.

| tier | price (USD/mo) | window (MB) | USD per MB | `:Object` tenant held at 10 % | MB per USD | `:Point` tenant held at 10 % | MB per USD |
|---|---|---|---|---|---|---|---|
| solo | 19 | 77 | 0.2468 | 160 MB | 8.40 | 184 MB | 9.67 |
| pro | 25 | 102 | 0.2451 | 211 MB | 8.46 | 244 MB | 9.74 |
| team | 149 | 615 | 0.2423 | 1275 MB | 8.56 | 1468 MB | 9.85 |

**pp of miss rate removed per USD of allowance, at the margin** (each tier read at the coverage its own
window actually uses — `F` = 0.51 for solo at a 150 MB tenant, 0.68 for pro at 150 MB, 0.51 for team
at 1200 MB, so `S` = 150 MB for solo and pro and 1200 MB for team, because 615 MB covers every
smaller tenant outright):

| pp removed per USD of allowance | **solo** (77 MB) | **pro** (102 MB) | **team** (615 MB) |
|---|---|---|---|
| `:Object` | 0.70 | 0.56 | 0.09 |
| `:Point` | 0.85 | 0.45 | 0.11 |

**The relationship, in one sentence each — and they point in opposite directions, which is the finding.**

1. **MB per dollar is flat, by design: the price is linear in the window.** USD per MB is 0.2468 /
   0.2451 / 0.2423 across the three tiers — a spread under 2 % — because every window is the same
   30 %-of-price rule against the same vendor rate (§8). So **no tier is a cheaper way to buy a
   megabyte.**
2. **The miss rate is concave in MB, so pp per dollar FALLS as the tier grows** — 0.70 → 0.56 → 0.09
   (`:Object`), 0.85 → 0.45 → 0.11 (`:Point`). **A dollar spent at team buys ~7.7–7.8× less miss-rate
   reduction than a dollar spent at solo**, for the reason §11 gives: the marginal MB is worth less
   because the window is bigger.
3. **But covered-tenant-per-dollar is flat to within 2 %** — 8.40 / 8.46 / 8.56 MB of `:Object` tenant
   held at the 10 % bar per USD/month (`:Point` 9.67 / 9.74 / 9.85). **So a bigger tier buys a bigger
   tenant at the same miss rate, never a lower miss rate for the same tenant.**

⇒ **That is the measured form of the owner's criterion.** "*not nudging them to pay more and more and
more*" is a statement about the last row: paying more does not buy a better-quality product, it buys the
same quality at a larger size. The two levers that DO buy quality are §7's **ordering policy** (worth
37.2 – 47.2 pp at no megabyte cost) and the **declared bar** itself (§5) — not the tariff.

⚠️ **What this section cannot say, and does not.** The flat MB-per-dollar is a property of the *current*
price artifact and the *current* vendor rate; a rate move or a re-pricing changes both columns at once,
which is why every cell is recomputed from `pricing.json` and the artifact by a pin rather than
transcribed. And the pp-per-dollar column is a MARGINAL reading — it describes the next dollar, not the
average of the ones already spent.

---

## 13. What could NOT be measured — named, with the reason

A silently partial curve is worse than a declared one. Every gap this cut knows about:

| what | why it could not be measured | what it would change |
|---|---|---|
| **The real tenant's own miss rate** | It is **0 % by construction, not by quality**: the dogfood graph holds 5,624 entities (4,010 `Point`, 652 `Object`, 760 `Event`, 3 `Subject`, 199 `Source`), which at §17.4.2's measured 1,672 B/resident node is **~9.4 MB** — and still under solo's 77 MB even at the 6,003 B capped-node reading (**~34 MB**). `F = 1` at every shipped tier, so nothing is ever demoted and the window is not exercised. ⛔ Seeding the graph by hand to force eviction would be manufacturing the measurement, not taking it. | Nothing today. It is the reason the curve is measured on projected corpus populations instead, and the reason no production tenant validates it yet. |
| **A tenant LARGER than its window** | No such tenant exists: the only live one is ~9 MB (§ above). | It is the one reading that would test §5's inversion against a real tenant instead of a projected `S`. |
| **A read ledger** | None exists on this box, and `§17.4.6` forbids the tenant-wide `read_ledger` as a product **input** in any case. `#14011` owns the wiring. | The mass would be observed rather than proxied (§6), and the sensitivity table would become a cross-check instead of the honesty mechanism. |
| **`S`, the tenant's graph size in MB** | No tenant census exists. §8's ~150 MB is a sampling **estimate** with omissions that bias it low. | Every §4/§5 row is published over a RANGE of `S` precisely because this one number is unknown. |
| **The fused (dense) read** | `retrieval.mode = keyword_only` — this box has **no embedder** (`has_embedder = false`). Since `#14196` the instrument labels `mode` from `legs_seen` rather than embedder availability, so a box with the embeddings extra installed would still record `keyword_only` for this lexical-only measurement; there is still no dense read here to measure. | The figure would cover the fused read. It does not, and no sentence here claims it does — the lexical leg is the leg a graph window bounds (§6.2). |
| **The production-scale floor** | `found@deep` is a rate at a fixed depth 50, so it depends on how many documents compete for those ranks. Measured on 772 `:Point` nodes, not tens of thousands. | The :Point floor would RISE, not fall (§8). Direction is safe; the decimal is not. |
| **The product's own observed fault-in** | **PR `#15448` (#13103's fault-in window) is OPEN at this head, not merged** — `mergeStateStatus: DIRTY` (conflicting), with `ai-review-gate` failing. So nothing in the shipped product evicts yet, and this curve is a projection of the SHIPPED WINDOW sizes onto measured usage concentration, not an observation of a running eviction path. | Once that lands, the same instrument re-run gives the same curve *and* the arms become a live-path check rather than a modelled one. |
| **`:Subject` / `:Source` / `:Event`** | `:Subject` shares `:Object`'s harvest class and leg and is not separately populated; `:Source`/`:Event` are anchored/key reads a window does not move the same way. | A per-label curve for each. No aggregate is published to paper over it (`#13989`). |

**Reproducibility, measured — not asserted.** On a fixed corpus the instrument's two runs were
byte-identical outside `generated_at` and `params.graph_prefix` (the previous cut). On THIS cut the
corpus was live and appended to between the two runs: `definite` names 230,041 → 230,123, curve cells
move at the 4th decimal, and arm-derived readings move by under half a point (the policy Δ at `F ≈ 0.5`:
47.2 → 46.8 pp) — a genuine run-to-run band rather than a frozen-corpus equality, and the record
quotes the first run. The second run is not committed: it is a reproduction, and the committed
artifact is the first.

---

## Provenance

| | |
|---|---|
| instrument | `tools/miss_rate_m5.py` (sha256 in the artifact's `provenance`) |
| corpus | `~/.tortoise/session-events/*.jsonl`, 50 files, 761 lines read by the turn harvester, 1 parse errors |
| populations | `:Point` 772 built (funnel recorded: 900 requested, 480 too short, 61 no span, 1 sanitised out, 66 duplicate span), `:Object` 1000 from the `#11901` harvest |
| harvest | `definite` 230,041 · `ident` 21,467 · `path` 8,496 names |
| windows | `product/pricing.json` → solo 77 · pro 102 · team 615 MB |
| generated | see the artifact's `generated_at`; the commit the run ran at is `provenance.run_git_head`, and `git_head` is the ANCHOR the digest is pinned to |
