# Open questions and decisions — #14936 (resume here)

## ⚡ STATE AS OF 2026-12-09 — READ THIS BEFORE THE QUESTIONS BELOW

*(outcomes updated 2026-12-10: the two stale imperatives in this section were replaced by what happened.)*

**Landed and MERGED:** PR **#15666** (`fix/14936-episode-not-process`, commits `6061c3e434` + `1c40e48794`), merged
2026-12-09T23:04:00Z. It carries the
evaluation instruments, the measurements, and three fixes: document kinds out of the claim menu (#14964), the mitigation
modulator (#15638), and the relation vocabulary 13 → 16 plus `outcome` (#15642). Two review lanes were running against it
when context ran out.

**OUTCOME:** both lanes were collected and their findings fixed — the items the early merge left behind are restored by
PR **#15737** (P1-C, the `rationale` ruling, the om-probe artifacts). The MCP-surface gate that held the merge is
satisfied: the owner's approval is recorded in `docs/product/canonical-mcp-tools.md` (`approval_status: approved`,
2026-09-18), and the manifest matches it (`tools/surface_manifest.py check` → 29 tool rows, 82 retired, all properties
hold).

**Filed, not yet dispatched (all `P1-severe`):**

| issue | what | state |
|---|---|---|
| **#15642** | relations `realises`/`serves`/`access`, narrow `dependsOn`, `outcome` | **landed in #15666** |
| **#15643** | replace `architecture` with `component` + `interface` | filed, **not started** — the biggest remaining change; it breaks the `productDelivery` chain terminator, a declared `requirement —addresses→ architecture` relation, its kindDef and existing writes |
| **#15638** | the mitigation modulator | **landed in #15666** |
| **#15664** | the kind-identity RULE (same definition collapses, different stays) + its two instruments | filed, **not started** |

**Still owed, in priority order:**

1. ~~Collect the two review lanes and fix what they find.~~ **DONE** — findings fixed in #15737.
2. The `capability`/`feature` synonym fix in `packs/product-strategy/manifest.yaml` (drop `synonyms: [capability,
   function]`, add `feature —realises→ capability`) — two lines, and it needs #15642's `realises`, which has landed.
3. ~~The surface re-cut, with Daniel's approval.~~ **DONE** — `tools/surface-guard.py` reports OK (the declaration
   matches the FROZEN baseline and the recorded approval) and `tools/surface-target-check.py` reports OK (29 MCP tools /
   40 SDK methods = the owner-approved target). The manifest records the cut at `b18c80e0cd` (2026-12-09T23:09Z, after
   #15666's merge).
4. **Re-measure** — the whole point. `operating_model_probe` at ≥3 repeats, so the fixes have a baseline to differ from.
   Every number in this lane is n=1 against a measured noise band of 0.08–0.24.
5. A Track A subset baseline (`longmem_eval --limit N`) — never run, so "did we regress" has nothing to compare against.
6. S2/S4 attribution — the instrument only covers S1.
7. The stale cites left in `capstone_measure.py` (deliberately, per that module's own CITE CONVENTION).

**One recorded residue outside this repo:** a lane wrote to the agent-infra checkout through the `skills/` symlink
(`skills/how-to-use-tortoise/SKILL.md`, the modulator band). It could not be reverted — hub writes are frozen and the
escape marker belongs to another session — so **the patch is saved at
`/tmp/14936-modulator-band-skill-upstream.patch`** and the band edit belongs upstream in
`tortoise-skills-and-integrations` followed by `served_skills_parity.py --sync`. agent-infra is currently DIRTY on that
one file.

---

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

### A3. `dev:issue` and `pm:issue` are the same thing — `CLOSED (keep both)`

Two packs each declare their own `issue`. **Closed by the owner's existing rule**, which was already stated and which I
wrongly re-opened as a three-way choice:

> **Same definition → collapse into one. Different definitions → keep both, even with the same name.**

`dev:issue` (*"A tracked unit of work"*) and `pm:issue` (*"A tracked work item (GitHub Issue, Linear issue, Asana
task)"*) have **different definitions → keep both. Nothing to change in the packs.**

The rule is now recorded as **#15664** (`P1-severe`), because it existed only in conversation and the ledger held a weaker
version ("harmonise so they can be declared synonyms" — which would have forced a collapse across a real difference; that
advice is **withdrawn**). #15664 also carries the two instruments it needs: a JEV-labelled pair inventory, and a test that
fails on two same-menu kinds with identical definitions.

**My error, recorded:** I treated a decision-free research finding ("two equivalent kinds in one menu is unresolvable by
construction") as if it outranked a ruling. It was only true *if* the two were one concept — and the rule decides that
from the definitions, which say they are not.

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

---

## CELLS — measured 2026-12-09, for the next session

**All 5 cells are RUNNING** (`cmux vm ls`): `pi-cell-1..5`, provider freestyle. The earlier conclusion that "no cell is up"
was **wrong** — `cloud-cell-doctor.sh` reporting `STOPPED` / `NEVER RAN` is about the *orchestrator roles*, not the VM.
The dispatch refusal I hit (`load=173 >= max_load=100`) was **local to this Mac**, not a cell problem.

`cmux vm exec` needs the **id**, not the label — `pi-cell-1` 404s; use `vm-efa6cc8fdb974e61b5c054acf41d8846`.

Measured on **pi-cell-1** (id `vm-efa6cc8fdb974e61b5c054acf41d8846`):

| | value |
|---|---|
| load | **4.79** (vs **173** on the local box) |
| RAM | 31 GB total, **28 GB available** |
| disk | ⛔ **239G used of 252G — 3.0 GB free (99 %)** |
| tortoise checkout | **EXISTS** — `/home/cmux/prev14161/tortoise` and `/home/cmux/rv14161mut/tortoise` |

⛔ **A CLONE IS NOT NEEDED.** My first reading ("only agent-infra exists") came from testing two guessed paths, not from a
search — the owner was right to ask me to confirm. Two tortoise checkouts exist; they are stale lane checkouts (14161-era),
so the correct move is `git fetch` + `git worktree add` from one, not a fresh clone.

### The disk is the only blocker, and it is NOT yet diagnosed

What is measured: `/home/cmux/orchestrator-ai` = **28 G** across **343 `wt-*` directories** (note: `git worktree list` in
that path returns **0**, so they are not worktrees of one repo); `agent-infra` 4.3 G; `.pi` 6.3 G. That accounts for ~39 G of
239 G — **≈200 G is unlocated**, and three attempts to find it (`du -sh /home/cmux/*`, `du -sh /` by directory, and
`find / -xdev -type f -size +2G`) each **timed out** on this cell (filesystem scanning over 239 G is very slow there).

**Do NOT hand-`rm` the 343 directories.** They belong to the orchestrator's own drainer lanes, and the pass that owns the
cleanup is the harness's — `wt_sweep_idle_workspaces` (bounded by `WT_IDLE_SWEEP_MAX`, sparing `live` / `empty` /
unreadable census), which exists precisely so this is code with mutation tests rather than an agent's hand-kill. The
recorded precedent on this fleet is the workspace registry reaching **981 workspaces / 0 bytes free**, at which point the
cleanup call itself can no longer write — so clean **before** dispatching, and verify with `df` afterwards.

**Next session, in order:** (a) locate the ~200 G with a bounded measure (e.g. `du -x -d1` on each of `/home`,
`/var`, `/tmp`, `/root` separately, with a generous timeout); (b) run the harness's own idle sweep on the cell; (c) confirm
`df`; (d) `git fetch` + `git worktree add` in one of the two existing tortoise checkouts; (e) only then dispatch there.
Until then the **local** `task` path still works despite the load gate (three lanes ran on it at load 170+), so work is not
blocked on the cell.
