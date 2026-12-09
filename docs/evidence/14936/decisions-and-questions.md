# Open questions and decisions — #14936 (resume here)

**How to use this file.** One numbered entry per thing that needs a decision. Read one, answer it, move on. Nothing here
requires reading the rest. **Status** is one of `OPEN` (needs you), `DECIDED` (with your words), `BLOCKED` (can't proceed
for an external reason), or `DONE`.

**Why it exists:** the session that produced it is long and will be compacted. This file is the durable copy. If a fresh
session picks it up, it should read only this file first.

**Plain-language glossary — the six terms that keep appearing:**

| term | what it actually means |
|---|---|
| **point** | one remembered item. "Approvals above $10k need the Finance Director" is a point. |
| **kind** | the label on a point or document: `rule`, `decision`, `bug`, `architecture`. There are 48 to choose from. |
| **pack** | a downloadable bundle of kinds for one line of work (engineering, product strategy, marketing, …). |
| **document kind** | a kind that labels a whole *document* (a Source), not a single remembered item. |
| **the ladder** | our hand-built answer key: 150 sentences from three real documents, each marked keep/drop and given a "likely kind". |
| **gold** | the answer key. When I say "gold said X", I mean the human's label in the ladder. |

---

## A. Decisions that change the taxonomy (these are yours, not mine)

### A1. Is `architecture` one thing or two? — `OPEN`

The model labelled *"The bridge is split three ways: SlackRouter, HealthMonitor, Coordinator"* as **architecture**. Your
answer key says **rule**. You agreed with the model.
But we have **two** architecture kinds: one is *"the design and structural decisions for how a solution is built"* (a
**claim**), the other is *"documentation of architecture decisions"* (a **document**). So the same word labels a thing and
a claim about that thing.
**Options:** (a) keep both, and never offer the document one when assigning labels to remembered items; (b) keep only the
claim one and treat documents as a separate axis entirely; (c) merge into one.
**My recommendation: (a)**, then re-measure.

### A2. Should the catch-all `statement` stay on the menu? — `OPEN`

`statement` means *"a durable belief, claim, or proposition"*. **Every remembered item is one**, by definition. So one of the
48 options is always correct and the other 47 are only sometimes correct. That is the single biggest reason we see
`statement` everywhere.
**Options:** (a) remove it; (b) keep it but mark it as the last resort, and count how often it fires as an abstention signal;
(c) leave it.
**Warning from the test:** removing it scored **0/17** — everything then collapsed onto `architecture`. So removing is not
enough; the specific kinds have to be usable.
**My recommendation: (b)** — keep it as a declared fallback and publish its firing rate.

### A3. `dev:issue` and `pm:issue` are the same thing — `OPEN`

Two packs each declare their own `issue`, and each description calls the other equivalent — but they are worded
differently. Your ruling: cross-pack duplication is fine and stays; harmonise the descriptions so they can be declared
synonyms.
**But the research says harmonising is not enough:** two equivalent kinds in a single-answer menu is *unresolvable by
construction*. The model cannot be right.
**Options:** (a) harmonise the wording and drop one from the menu (packs keep their own declaration internally);
(b) harmonise and accept the occasional wrong pick; (c) collapse into one shared kind.
**My recommendation: (a).**

### A4. `bug` vs `incident` vs `risk` — `OPEN`

Your instinct: a bug is a type of incident. The manifest says otherwise — `bug` and `incident` are **separate kinds that
both inherit from a parent called "Problem"**, and `risk` is not their sibling at all; it is a *claim that a problem might
happen*.
The words `(problem family)` printed on all three are what makes them look like a triple — and that parenthetical is
itself a defect (see B1).
**Options:** (a) keep bug and incident separate under the declared parent, and re-file `risk` as a claim (the research's
view); (b) merge bug and incident into one "Problem" kind with a stage field; (c) leave as is.
**My recommendation: (a).**

### A5. Do we want "a kind can have a parent kind"? — `OPEN`

Today a kind can declare which of nine coarse entity types it belongs to (project, work item, document, subject, object,
action, event, point, source) — but **not** which other kind it is a type of. So "bug is a kind of problem" cannot be said.
You asked whether to add it: I have **not priced it**.
**What I'd do before answering:** find where kinds are validated and offered, and estimate whether adding a parent link is
a small schema addition or touches the menu-generation path. **Then decide.**
**Status: needs a cost estimate first.**

### A6. Do we prune from 48 kinds? — `OPEN`

The research's warning: **the dominant error is not sibling confusion.** It is *thing versus claim-about-a-thing* — a
remembered claim labelled as a document kind. Pruning 48 → 30 would not touch that.
**Options:** (a) prune now; (b) fix the thing/claim confusion first, then re-measure and prune only if it still shows;
(c) don't prune.
**My recommendation: (b).**

---

## B. Mechanical fixes — no decision needed, just do them

### B1. Strip the editorial brackets out of the definitions — `OPEN (do it)`

Eight of the 47 definitions contain brackets or pointers that a definition is not allowed to contain — `(problem family)`,
`(≡ pm:issue)`, `(link: the architecture artifact kind is …)`. A definition must say *what genus the thing belongs to and
what distinguishes it*. Pointers and parentheticals are noise, and `(problem family)` is the only place the parent is
actually stated.
**Two rules that must be applied together:** move the bracket text into the proper fields (confusable-with / examples /
equivalent-to), **and** state the parent explicitly. Doing only the first makes `bug` and `incident` *more* alike.

### B2. Rebuild the misfile list on a sound basis — `OPEN (do it)`

The 25-block list at `kind-miss-decisions.md` currently orders the "confusable kinds" by description similarity. **The
research says that is the wrong signal**: two correctly-separated sibling kinds *share* their genus, so they are
*legitimately* similar. Order by (i) which kinds the model actually confuses, (ii) definitions that point at each other,
(iii) kinds with no stated parent.

---

## C. Things that are blocked, and on what

### C1. Writing anything to the memory graph — `BLOCKED`

Every write is refused: the hosted graph's storage allowance is full (388 MB used against a 102 MB allowance, summed across
all graphs on the account). Filed and being diagnosed — see `#13849` and the lane now running on it. Your framing is that
**this should be impossible**, because the record of truth is Postgres and the graph is only a projection: a full projection
should shed old entries, not refuse a write.

### C2. Testing whether skipping the summariser is better — `BLOCKED`

Two blockers, both recorded: the chunking helper counts *units of conversation*, and a document is a single unit — so it
never splits a document (an 81,145-character piece blew the mapping stage's output limit). After fixing that to split by
length, the fallback model provider returned **402 Payment Required**.

### C3. A credible answer key — `BLOCKED (needs work, no external blocker)`

The ladder's kind column is literally headed **"likely kind"** — one person's estimate. You have already overruled three of
its labels, and you were right each time. **We cannot measure kind accuracy against it.** Minimum fix: a second independent
labeller on a subset, plus an agreement number.

---

## D. Questions worth researching (not yet researched)

| # | question | why it matters |
|---|---|---|
| D1 | When is it correct to split one kind into two, versus keep one and add a property? | This is A4 and A1's real question, and it recurs for every future kind |
| D2 | How do real ontology projects handle "the same concept declared by two teams"? | It is exactly A3, and it must have a standard answer |
| D3 | How do you measure whether a taxonomy is good, without an answer key? | C3 says our key is weak; there must be a key-free check |
| D4 | Does labelling quality actually matter for how the memory is *used*, or only for tidiness? | If a mislabelled item is retrieved just as well, B2's whole line of work is cosmetic |
| D5 | What does a good "extraction then classify" split look like in practice? | We measured that bundling tasks in one call costs accuracy; we have not measured what to split *into* |

---

## E. Where the durable copies are

| what | where |
|---|---|
| this ledger | `docs/evidence/14936/decisions-and-questions.md` |
| the learnings (measured findings) | `docs/evidence/14936/learnings.md` |
| one block per misfiled label | `docs/evidence/14936/kind-miss-decisions.md` |
| the taxonomy inventory | `docs/evidence/14936/kind-ontology-audit.md` |
| the prompt audited, and its size breakdown | `docs/evidence/14936/s2-prompt.md`, `…audit.md` |
| every run's raw numbers | `docs/evidence/14936/runs/` (19 files, indexed in its README) |
| the ontology research (1,352 lines, cited) | `/tmp/research-14936-ontology-granularity.md` — **temporary, will be lost** |

⚠️ **None of these are committed to git yet.** They exist on one disk in one worktree. That is the single biggest
resumption risk right now.
