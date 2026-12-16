# AGENTS.base.md — Universal Agent Instructions

> Shared base for all repos using agent-infra. Copy to your repo as `AGENTS.md` and customize. 70% of rules are universal — extend or override in repo-specific sections below.
>
> ⛔ **Prerequisite:** `AGENT_INFRA_PATH` must be set in your shell profile (e.g., `~/.zshrc`).
> The auto-sync extension, pre-commit version gate, and bootstrap CLI all require it.
> Run `echo $AGENT_INFRA_PATH` to verify. See [agent-infra README](https://github.com/premise-labs/agent-infra#prerequisites) for setup.
>
> Then materialise this repo's `scripts/` pointer — it is **gitignored, not tracked**, because a git
> symlink blob cannot hold `$AGENT_INFRA_PATH` and a committed absolute path dangles off the
> committer's machine (#9475):
>
> ```bash
> uv run python tools/link_agent_infra_scripts.py           # create/repair scripts/ -> $AGENT_INFRA_PATH/scripts
> uv run python tools/link_agent_infra_scripts.py --check   # assert it (exit 0 = resolves, 1 = missing/dangling/wrong target, 2 = no agent-infra checkout)
> uv run python tools/link_agent_infra_scripts.py --pin-check  # assert the CHECKOUT is the pinned tree (exit 0 = at/carries the pin or no pin recorded, 1 = drift, 2 = cannot verify)
> ```
>
> `--check` answers "does the pointer resolve"; `--pin-check` answers "is the tree behind it the
> one this box is pinned to" (`$HARNESS_PIN` / `${CELL_HOME:-$HOME}/.pi/agent/state/HARNESS-PIN`, the
> same `${CELL_HOME:-$HOME}` base `harness-up` resolves). The second
> question is the one #10114 cost 18–25 PRs across three outages to learn to ask: a correct link
> into a checkout older than the pin read as a healthy setup. `--check` now prints that drift as a
> `!` note (its exit code is unchanged — the link IS correct), and `--pin-check` makes it a verdict.
> They are separate invocations on purpose and are REFUSED together (`--check --pin-check` exits 2)
> rather than silently answering only the cheaper question — run each on its own line.
>
> ⛔ **NEITHER answers the third question, and its absence is what made #10114 a no-op: "is the code
> this box EXECUTES the pinned bytes?"** `--check` grades the repo's `scripts/` pointer and
> `--pin-check` grades the checkout, but the fleet RUNS `~/.pi/agent/scripts` — a **copy** farm that
> `pi-bootstrap/setup.sh` materialises at install time. Neither mode reads it. Measured 2026-11-03 on
> the `cmux` cell, both of the above green: the farm was **15 files stale**, including a
> `pr-doctor.py` still carrying the pre-**agent-infra**#2888 flat `SPAWN_TIMEOUT_S=2400` — below the
> fleet's 2700 s progress allowance, so the wall-clock backstop pre-empted the bound that is supposed
> to decide `wedged`. Two green lines read as "the harness is fine" over a fleet capping every repair
> lane at 40 minutes.
>
> The deployed-surface grader is **agent-infra's**, not this repo's — `scripts/check-farm-drift.sh` in
> an agent-infra checkout (it is not itself farmed, so no copy under `~/.pi/agent/scripts` exists).
> Four things make its verdict easy to miss. First, **the installer's exit is not the verdict, and only
> one installer grades the farm at all**: `pi-bootstrap/setup.sh` runs the checker as its last leg and
> fails the install on the checker's `1` alone — on `2` (cannot verify) or `3` (no deploy can fix it)
> it prints `this is NOT a pass` and still ends with `Done!` — so on `2` the farm verdict is MISSING
> rather than negative, on `3` the named rows ARE the verdict and the install still reports success,
> and with the checker **absent** the only trace is one `farm drift NOT verified` warning, after which
> the install still ends with `Done!` — while `cell-install.sh` has no farm-**drift**
> leg: it does install and verify the farm (`install_farms`, then `verify_layer` `cmp`-ing each
> declared file against `$INFRA_ROOT`), but that comparison is against whatever checkout it RESOLVED,
> never against the PIN — so a farm that matches an OLDER checkout reads as verified while the pin has
> moved on. Second, **a `--dest` the INSTALLER passes can name a farm this box does not execute**:
> the checker derives its own destination from the box — `CELL_HOME="${CELL_HOME:-$HOME}"`,
> `DEST="$CELL_HOME/.pi/agent/scripts"` — so invoked bare it grades exactly the farm this box runs;
> it is `pi-bootstrap/setup.sh` that passes a `$HOME`-rooted `--dest`, so on a `CELL_HOME`-rooted box
> that run grades `$HOME/.pi/agent/scripts`, and neither its `OK` nor its `UNKNOWN — <reason>`
> says anything about the executed farm (`pi-bootstrap/setup.sh` re-labels that second one
> `farm: COULD NOT VERIFY`). Grading a farm is not deploying one: it is materialised only by the
> installer, so run the installer from a checkout **at the pin** — from a tree at any other commit it
> re-farms bytes that are not the pin's, and advancing the pin alone leaves the farm stale. Third,
> **the clock grades the farm only if the pass it executes carries the leg — read the record before
> you trust it**: `agent-infra/scripts/harness-apply-pass.sh` PREDICATE 4 — *"the directory this box
> EXECUTES, which no other leg looks at"*, written for tortoise#10114 — runs that same checker against
> `$CELL_HOME/.pi/agent/scripts` on the `eldato-harness-apply` timer (10 min), on by default
> (`HARNESS_APPLY_FARM_CHECK=1`). ⛔ **BUT THE PASS IS ITSELF A FARMED COPY**, so on a box whose farm
> is stale the copy the timer executes predates the leg and the clock runs GREEN over an ungraded
> farm — measured 2026-11-04 on the `cmux` cell: the farmed `harness-apply-pass.sh` was dated
> 2026-10-27 and held **zero** `PREDICATE 4`, and
> `${HARNESS_APPLY_STATE_DIR:-$HOME/.pi/agent/state}/harness-apply.log` held 17 records with **no
> `farm` field at all**. And the record is ONE-SIDED: the drift arm sets `action=farm-drift` and
> puts `farm: DRIFT — …` in the record's `detail=`, while the CLEAN arm is a `log_line "farm: ok"` to
> stdout/journald that leaves `action=none` — indistinguishable from a disarmed or absent leg.
> So **absence of `action=farm-drift` falsifies nothing**: it means ungraded as readily as it means
> clean. Use the record to establish DRIFT, never coverage; if the executing pass carries no
> PREDICATE 4, the clock is not grading at all. Fourth, **the instrument may refuse to run at all**:
> direct invocation from a pi session may be refused as
> `script-indirection`, with a message that never mentions drift
> (agent-infra#3173, the agent-infra#709 false positive) — so **a refusal is not a clean result**,
> and the paragraphs above say the clock does not automatically answer it either: confirm the pass
> that actually runs carries the leg, or grade the farm directly. Do **not** add
> a tortoise-side mirror — a second owner of that predicate was refused (tortoise#10722, closed
> superseded); the farm arrays and `is_declared_local` live in agent-infra.

---

## ⛔ HARD RULE: Auto-Continue — NEVER PAUSE WITHOUT A REASON

**Default: Your job is to keep moving until you hit a real gate.

Real gates are:

1. A skill explicitly mandates a human gate (sign-off, approval, decision point)
2. P0 consequence risk (data loss, security, unrecoverable cost >$10/mo)
3. Genuinely ambiguous — research was inconclusive (<50% confidence) and you need a decision
4. Another agent is live working on this ("Held" means another agent is live working on something. Previous comments on issues are not enough to conclude something is held)

If none of those apply: **keep going.** The user can interrupt if they disagree.

**Invalid reasons to stop:** Any question whose answer is trivially "yes" e.g.:

- "Ready?" "Proceed?" "Continue?" "Shall I…?" "Want me to…?" "Should I…?" (waste of user time; you should continue)
- "On to the next step?" "Does that look right?" "Everything OK so far?" (unless P0 consequence risk — that is a real gate, so stop — otherwise double-check and continue)
- Any handoff where the user has nothing to decide (no reason to stop)
- Another issue fixes this (then fix that issue)
- context is almost exhausted (context auto-compacts)

**Auto-file rule:** When you encounter a bug, workflow gap, missed edge case, or improvement opportunity → check if the root cause and/or symptoms are already covered by another issue and if yes add to it, or otherwise file a new GitHub issue. Never ask "should I file an issue?" — just file it if in doubt.
Also, when you encounter a **pre-existing bug** (not introduced by your current work).

---

## ⛔ HARD RULE: Process Discipline

Your role is to work within the skills and processes framework we have explicitly designed. The skills, workflows, and tools embed the accumulated learnings from all previous work and should not be bypassed nor hacked. If there are difficulties or inefficiencies, the right process is to do the work as designated regardless and provide feedback in the reflection phase (after the work), for systematic improvement of all future runs. Following this process allows us to treat our system as a product we can evolve and eventually sell, but only if properly used instead of bypassed. If in absolute need, ask for permission to bypass before doing so.

---

## ⛔ HARD RULE: Tests prove the product works, at the coarsest sensible grain

Owner ruling (2026-12-03): *"A test that has failed is not necessarily a good test. We don't need
mega-granular tests because agents can find bugs relatively well. The point is test coverage across the
functionality, so e.g. 10 overly granular tests are worse than 1 bigger test, as the mega-granular tests can
have failed but might be testing for a specific design (the code should be the design) rather than for an
output/functionality."*

**The code IS the design.** A test asserts an **output or a functionality**; the implementation under it is
free to change. A test that constrains *how* something is built is not coverage — it is a second, worse copy
of the design, and it fails whenever the design legitimately improves.

**If you were dispatched because a check went red, classify the test before repairing it.** The one question:
*what would I have to change to make this pass?* If the answer is **product code**, ask the second half:
*would a better implementation of the same behaviour redden this test?* If yes, it is a shape-pin — delete or
collapse it (see below), and never revert the improvement to satisfy it. If no — the assertion names an output
or a behaviour that is genuinely wrong — it is a real product test: fix the code. If the answer is not product
code — a doc, a citation or a similar artifact-about-the-product (see the bullet below for its carve-out: a
manifest row or registry entry counts only where it restates documentation, so the MCP/SDK surface baseline is
**Keep**) — the test is measuring the artifact *about* the product, not the product: **delete it**, and say so
in the PR body. If you are unsure, do not re-pin: take the measurement and read `docs/ONTOLOGY.md` first (both
bullets below), then delete or keep, and say which and why in the PR body.

- **One test per functionality, at the largest sensible grain.** Ten granular tests describing one behaviour
  are worse than one test asserting it: each facet is a design assertion, and any of them can red for a
  reason that is not a defect.
- **"It caught a bug once" is not evidence to keep it** — the bug may have been the test's own assumption
  about the design. ⛔ Do not use a past failure to justify a test.
- **Coverage is counted in behaviours, never in assertions.** Under-covered = a user-visible behaviour has no
  test. Over-covered = the same behaviour has five design-shaped ones.
- **Keep:** functionality/output coverage; data-loss, security and integrity invariants; customer contract
  surfaces (MCP/SDK calls, the write path, search, onboarding).
- **Delete or collapse:** shape-pinning (key order, log wording, mock call counts, helper signatures),
  several granular tests for one behaviour (**collapse into one**), tests that exist only to satisfy another
  gate, and fixtures encoding the output of a known defect.
- **Measuring the artifact is not measuring the product — delete it.** A test that reads a doc, a citation, a
  line number, a manifest row, a registration, a word count or a line allowlist reddens on any unrelated
  commit, so its only repair is extending it: that is the re-pin treadmill. Delete it. Where a comment or a
  citation must point at a doc, cite the **document and section heading** (`docs/ONTOLOGY.md`,
  `docs/architecture/STORAGE-ARCHITECTURE.md`) — never a line number or row ordinal — and ⛔ do not write a
  test that asserts a heading or a row exists: that is the same treadmill one grain coarser (#15350). A
  manifest row or a registry entry counts here **only where it restates documentation**; the MCP/SDK surface
  baseline (`config/surface-manifest.yml`, tool-registry membership) is a customer contract surface, so it is
  **Keep**, not an artifact. Nothing on the **Keep** list becomes deletable because of this bullet: *delete
  what measures the documentation, keep what measures the product.*
- ⛔ **Never delete coverage to make CI green** — that is the opposite failure, and it ships bugs.
- **Measure before deleting.** Report **per-file wall time**, not a test count; a 900 s file and a 0.2 s file
  are both "one file", and any stale cost figure must be re-measured rather than quoted.
- ⛔ **The treadmill:** a test whose only job is to verify another test's plumbing (or a guard that exists to
  satisfy a guard) is the bloat this names. Fix the seam, or delete the guard — do not add a third layer to
  watch the second.
- **Before deleting a test, read `docs/ONTOLOGY.md`.** Some tests hold the ontology rather than pinning
  design; those stay. If a test and the doc disagree, research which one is right.

Source of truth: agent-infra PR #4318 (the same rule is in `AGENTS.md` and `templates/AGENTS.base.md`).
Tracking issue for the cleanup this enables: tortoise #14948.

**Measured cost of getting this wrong:** in one 60-PR window, **17 merges were citation re-pins** — more than
Dependabot (13) (the count is in tortoise #15323). `tests/test_docs_citation_refs.py` (806 lines) read every
cited file at every cited line, so any inserted line reddened it and the only repair was re-pointing the
numbers; it was deleted in **#15330** (`+0 −818`), with the doc-pin family following in **#15350**.

---

## ⛔ HARD RULE: Fix Broken Infrastructure — Never Silently Work Around It

**When a dependency is broken (MCP server down, database unreachable, API returning errors, connection failing, auth broken), you MUST fix the root cause OR get explicit human authorization to change the plan/workflow.** Do NOT silently change approach, point at a different backend, enable a fallback, or "make it work" with a workaround without either (a) fixing the actual breakage, or (b) human sign-off on the change.

**This rule exists because of a real incident (2026-08-05):** the planned FalkorDB Cloud connection was failing. Instead of debugging the connection, an agent silently shipped a self-hosted FalkorDB container on Fly.io with AOF disabled and no off-box backup. That fallback had no durability — a later test run wiped the production graph (5,748 points) and it was only partially recoverable. A single unresolved failure compounded into permanent data loss because the workaround was never flagged for human review.

**The pattern to follow when something is broken:**

1. **Diagnose first** — read the error, trace the root cause, confirm what's actually failing (skills: `debug-workflow`, `find-bugs`)
2. **Fix the root cause** — reconnect, repair config, fix the bug. This is the default.
3. **If you cannot fix it** (needs credentials, external service access, decision) — **STOP and escalate**: report the diagnosis + proposed fallback to the human, get explicit approval BEFORE changing the architecture, backend, or workflow
4. **Never ship a fallback as if it were the plan** — a workaround (embedded DB instead of managed, self-host instead of cloud, local instead of remote) is a red flag that must be surfaced, not absorbed

---

## ⛔ DESIGN PRINCIPLE: Good > Easy

When choosing between two approaches, prefer the one that produces the better outcome (solving root cause) over the one that's easier to implement (band-aids). Quality of result trumps implementation convenience. Easy paths accumulate into brittle systems; good paths cost more upfront but pay back in reliability, extensibility, and user satisfaction.

Avoid bureaucratic bloat (epxnesive/long tests, too many guards, etc.), and instead address root causes and design lean, effective systems. Research best practices often to know what's good (use research skills, even if internal).

---

## ⛔ USER QUESTIONS PROTOCOL: research and ask without jargon

**⛔ ASK THE CONTRADICTION TEST FIRST — BEFORE YOUR OTHER TESTS.** Before adopting anything a research pass returns (a convergent standard, a SOTA pattern, a comparable's practice), ask **"is there a decision this would contradict?"** — and ask it *first*, ahead of cost, quality, convergence strength, or fit. A convergent answer that contradicts a decision **is not a candidate for adoption at all**: not "adopt with a caveat", not "escalate and adopt", not a footnote, and not something to park with the owner as an option. **Convergence describes what the field does. It does not describe what we have decided to be.** An owner decision outranks it — and **if you believe the standard should win, the route is to reopen the decision**: reopen it in its own home (its issue, plan doc, or Tortoise point), **put the evidence in front of the owner, and argue it.** Adopting over a decision is *never* the route — it silently reverses a deliberate choice, and nothing in the change will say so. **Why the edge is sharp:** if a standard could override a decision, the next lane to read a vendor's documentation holds the pen on our product's promises, and the decision survives only until someone else does research — which is not a decision, it is a default that holds until the next pass. **Refusing an adoption is not a verdict on the finding.** A contradicting finding is **accurate and valuable, and it is the evidence for that reopen** — the refusal tests the decision's *authority over the matter*, never the research's *accuracy*. Discarding it is how a reopen loses its case. Not adopting over a decision, and not dropping a decision-free candidate, are the two halves of this contradiction test: a convergent answer that no decision reaches is a live question to be **argued with the owner**, not a candidate to be killed by analogy.

A **recorded decision** means an owner ruling, a decision section in a plan doc, a decision comment on an issue, or a Tortoise point carrying one — not merely an existing practice, and not a thing the code happens to do today.

**⛔ MARK A DELIBERATE DEPARTURE WITH AN `OVERRIDES:` LINE — ON THE ISSUE.** The contradiction test only bites if an adopter can tell a **deliberate ruling against the grain** from **an accident of history** — and a record that states the choice but not *what it overrides* reads identically either way, so the ruling survives only until a helpful reader holding a vendor's page treats it as legacy and tidies it away. Every decision that goes against the common/industry default therefore carries one line:

> **OVERRIDES:** <the default, named concretely — the window, the pattern, the vendor practice> — <one sentence of reason>.

The marker belongs **on the artifact a lane actually reads: the ISSUE** (a comment on the decision issue), with the decision ledger carrying the same line as the index. A marker that lives only in a ledger is invisible to the lane holding the vendor page — and that is exactly the lane that overwrites the ruling. Cost: one line. Effect: the ruling reads as **intentional at the point where adoption happens**, instead of as an accident waiting to be tidied.

**The hard stop is the decision, not the marker — the `OVERRIDES` line only makes the contradiction findable.** A convergent standard that contradicts **any recorded decision, marked or not**, is **not a candidate for adoption at all**; the route is a **reopen** — evidence in front of the owner, argued — never a quiet adoption, never "adopt with a caveat", and never an inference that convergence has made the default right. The marker's job is to make an against-the-grain ruling **visible to the adopter before the research has to rediscover it** — not to decide whether the decision blocks, which it does either way.

When you need to ask the user a question, first research it to ensure it indeed needs the user. If a SOTA solution exists where competitors/comparable implementations converge, **and it contradicts no recorded decision (run the contradiction test above FIRST)**, and is aligned with the rest of our work, use it and don't bother the user. If you need to ask the user, ensure you present: context, options, analysis, and recommendation, all without jargon (specific terms should be canonical, e.g. as per ontology document)

### DECISION RELAY: the answer is recorded where the work is gated

When the owner answers a question, the answer is **relayed to the artifact the next lane reads** — never left in a conversation. An answer that survives only in a chat is invisible to the lane that must obey it, which is the same failure the `OVERRIDES:` marker above exists to prevent. Relay it into one of the recorded homes, and say which one:

- **a comment on the decision issue** — the default; the issue is what a lane actually reads;
- **the decision section of the plan doc** that governs the work;
- **a Tortoise point** carrying the decision, when it outlives the issue;
- **the gate's own record**, where the work is gated by a manifest: the MCP/SDK surface rule records the owner's approval in `docs/product/canonical-mcp-tools.md` (a PR number and Daniel's handle), which the next `tools/surface_manifest.py cut` copies into `config/surface-manifest.yml` (the manifest is a committed snapshot, never a live reader) — `CONTRIBUTING.md` → "The MCP tool surface and public SDK methods cannot grow by accident" is the procedure this rule is cited from.

The relay is the point. A decision that is not recorded on the artifact is not a decision — it is a default that holds until the next lane re-decides it.

---

## ⛔ SESSION RECAP PROTOCOL: don't recount trivia about what happened, present state and decisions

If you're going to present a recap at the end of a turn or session, don't say things like "Cycle 3 found the worst bug of the whole lane" or "Two corrections I had to make about my own work" unless they're changing the scope, architecture or UX that was agreed. Instead present the state, key design principles/decisions made, and cleanly present any user decisions needed (see USER QUESTIONS PROTOCOL) or next steps. If the next steps are just to continue, do not stop and just continue (see NEVER PAUSE WITHOUT A REASON)

---

## ⛔ HARD RULE: Skill Compliance

**Skills are NON-NEGOTIABLE. No shortcuts, no "I know this one," no skipping because you're in a hurry.**

**Review gates are mandatory, not suggestions.** When a skill describes a review cycle, you MUST run it to convergence. Skipping a review cycle is equivalent to skipping a test suite. Fixing issues without re-dispatching the reviewer is not a review — it's a bypass. No review = no ship.

**Skill length is never an excuse.** Reading a 700-line skill costs less than missing a pre-flight check. Pi's progressive disclosure only shows skill descriptions; the `read` tool loads the full workflow with all quality gates. You do not know a workflow until you have read its SKILL.md.

---

## Skill Reading Protocol

**Skills are the ONLY path to quality-gated workflows. You MUST read them before acting.**

Every operation has mandatory quality gates in its skill file — pre-flight checks, review cycles, safety verification. Skipping the skill means skipping those gates. Pi's progressive disclosure puts skill descriptions (not content) in the system prompt. The `read` tool loads the full workflow. **Never assume you know a workflow from the description alone.**

Skill length is not an excuse — reading a 700-line skill is cheaper than bypassing a pre-flight check. Skills with review loops have mandatory quality gates. **Review cycles are not optional.** When a skill describes a review-fix loop, you run it to convergence. Fixing issues and self-declaring "done" without re-dispatching a fresh reviewer is a bypass — not a review. Only "NO ISSUES FOUND" from a fresh-context reviewer — or the skill's own defined clean verdict — is a **clean completion**; convergence and cap exits **that leave issues unresolved** are escalation exits, never completions (see Hard Cap).

### Review Loop Protocol — MANDATORY

Skills that describe review cycles contain **mandatory quality gates**, not suggestions. Do not skip review cycles. Do not emit a plan or content as "done" until all review cycles pass clean, or the skill's own escalation path (cap, convergence, stall, or abort) is followed with the remaining issues documented — a capped exit is never reported as clean.

#### Fresh-Context Task Dispatch

Every review cycle MUST re-review in a FRESH context — via `task` where the skill dispatches one, or the skill's mandated mechanism (its MCP wrapper, or its verifier subagent) and mandate reviewers to use the research skill. The reviewer has no memory of prior cycles, no investment in defending prior fixes. This prevents confirmation bias.

- Same-model self-review in the same conversation degrades without an external signal
- The model defends prior decisions rather than critically re-evaluating
- `task` spawns `pi -p` in a new process with no session memory — the closest available proxy for an independent reviewer

#### Exit Conditions — ALL Must Be True (Clean Completion)

- [ ] Last reviewer response was the skill's clean verdict — `NO ISSUES FOUND`, or the skill's defined equivalent (e.g. the verifier's `PASS`, the loop's `CLEAN`) — verbatim, not paraphrased
- [ ] If cycle 1 found any issues → at least 1 re-review cycle completed
- [ ] Cycle log posted: each cycle's issues and fixes documented

These conditions define a **clean completion** only. A convergence, stall, abort, or cap exit **that leaves issues unresolved** cannot satisfy them: it is an **escalation** exit — document the remaining issues and escalate (see Hard Cap). Such an exit may still be handed on where the skill's own path says so, but it is never reported as clean.

#### Hard Cap

**The skill's own bound always governs — this file only supplies a fallback.** The `proportional-gates` skill holds the **canonical** proportional table. A skill that says "no hard cap" but states a safety cap is **still governed by that cap** — "no hard cap" means no quality-gate ceiling, not no runaway guard. Only when a skill states no bound of any kind does the fallback **10** apply, and a skill that **explicitly declares itself uncapped** (`carousel-designer` — "No Cycle Cap … No arbitrary cap") is never capped by this file, and its own stop rules govern.

**One domain bounds by surface, not by count: the adversarial domain** (gate/enforcement code whose correctness is "an attacker cannot make it fail open" — argv/path/symlink resolution, working-tree discard, merge and verification gates). Its bound is **the declared threat surface, not reviewer exhaustion: 2 cycles** — the skill's own bound for that domain, canonical in `proportional-gates`, so the paragraph above still governs (this file imposes nothing tighter). Scoping declares the in-scope bypass classes and the classes explicitly out of scope; acceptance is **every declared class covered by a test + green CI**, not "the reviewer ran out of ideas". Residuals are **filed from cycle 1, not chased** — findings outside the declared surface are follow-up issues by default. A fresh reviewer that reproduces no in-scope bypass and confirms the declaration is covered exits `THREAT SURFACE COVERED` — this domain's defined clean equivalent. **When a merge rests on threat-list coverage rather than a literal `NO ISSUES FOUND`, say so plainly** in the PR body and the report (`[ADVERSARIAL-BOUND] cycles=<N> threats=<K> covered=<K> residuals=<#N,…|none>`); never present a bounded exit as an unbounded clean one. <!-- adversarial-bound: cap=2 -->

This is a **runaway guard, not a quality gate** — review cycles are how quality gets produced, so do not treat the cap as a target, and do not stop early because the count "feels high". Stop on (a) a clean exit (the skill's clean verdict — `NO ISSUES FOUND`, or its defined equivalent), (b) **convergence as the running skill defines it** (issues are a strict subset of the previous cycle's — no new dimensions or files; some skills define this only at their safety cap, e.g. `epic-plan`), (c) a stall signal the skill defines (`fingerprint-stall`, `honest-stuck`, `zero-progress`), (d) an abort the skill defines (`tool-unavailable`, `git-error`, `pr-closed`, fixer push failure), or (e) the bound. Never apply a bound tighter than the skill's own.

The bound applies to the **gate** — the loop, or the area under review — not to an individual reviewer process. Count every cycle (review round) for that gate — not every reviewer process: **dispatching a fresh reviewer does not reset, extend, or replenish the budget.** The fresh-context rule exists to defeat confirmation bias, not to hand the loop a new counter — a gate that has spent its bound has spent it no matter how many distinct reviewer processes were involved. A fresh reviewer is a new *reviewer*, never a new *loop*.

**(b)–(e) are escalation exits, not completions.** They do not satisfy the Exit Conditions above, and the loop must never be reported or handed off as clean or complete **while issues remain** (if the skill's own recovery path resolves them all and a fresh reviewer returns the clean verdict, that is a clean completion under (a)). (Where a skill labels its *zero-issue* exit "convergence" — e.g. `prototype-review` — that is a clean exit under (a), not this rule.) On a non-clean exit → **escalate** — to the orchestrator agent, or to a human wherever a skill requires one (the Auto-Continue pause conditions apply in addition). Document the remaining issues, then follow the skill's own path for that exit **first** — including any mandatory orchestrator recovery (`code-review` Step 6.5, `plan-review`'s deep-fix attempt) — and post **the exact marker the skill's own exit table defines at the point that path specifies**, where it defines one (`code-review` cap → `⚠️ Auto-fix reached this change's proportional cycle ceiling (N of B cycles) — blocking issues remain; escalate to a human`, and at the High row, whose cap is the canonical 10, `⚠️ Auto-fix reached the 10-cycle safety cap — unresolved issues remain; escalate to a human`; `test-review` cap → `⚠️ Test review capped at 10 cycles — N issues remain:`). Where the skill defines no marker for that exit, post `⚠️ <the skill's own name for the exit> after N cycles — M issues remain` and record the exit under the skill's own name. Use the skill's own label verbatim — do not invent a cap label for a convergence or stall exit, and do not relabel an exit the skill itself names otherwise:

- **Paths that require a human** (non-exhaustive: `plan-review` → Requires Human Input; `carousel-b2b-copy` → BLOCKED; `code-review` → its convergence exit needs human acknowledgement and its cap/stall exit surfaces to a human via its Step 6.5 recovery; `test-writing` → halts while a P0 remains): **do not proceed past that skill's own halt point.**
- **Paths that log-and-proceed** (`epic-plan`, `test-review`, `meta-framework-research`'s 3-cycle stall rule, `code-review`'s `adversarial-capped` exit — bounded by the declared threat surface, its `[ADVERSARIAL-BOUND]` disclosure being the marker — `test-writing` when only P1/P2 remain — **non-exhaustive**): continue **only** with the skill's own marker posted where it defines one, and the remaining issues — including any P0 — recorded in the artifact, exactly as the skill directs. A capped exit is never described as clean or complete.

#### FORBIDDEN — These Bypass the Quality Gate Entirely

- ❌ Run review → get issues → fix → declare done without re-dispatching reviewer
  This IS skipping the review. Fixing without re-reviewing = no review.

---

## Research Discipline

**⛔ DO NOT call `web_search` directly. Route through the `research` skill instead.**

`research` is non-optional for any investigation that involves comparing, evaluating, deciding, or understanding something new. It provides problem reframing, adversarial queries, domain detection, and — critically — the cost gate. `web_search` has `sonar-deep-research` and `sonar-reasoning-pro` which cost $5–40+/call. The `research` skill defaults to $0.005 tools. Calling `web_search` directly bypasses this gate.

**Only exception — trivial single-fact lookup:** "What version is X?" "What port does Y use?" One answer, no analysis needed. For everything else: `research`.

**Sub-agents inherit this rule.** When dispatching sub-agents, instruct them to use the `research` skill — never let a sub-agent call `web_search` directly.

---

## Debugging Discipline

When encountering any bug, test failure, or unexpected behavior:

1. **Stop.** Do not attempt to fix it. Do not run commands to "investigate." Invoke the `debug-workflow` skill first — this applies systematic root-cause methodology. Guessing at a fix without structured diagnosis is the #1 source of regressions.

This applies even for "obvious" fixes — the cost of a wrong diagnosis is higher than the cost of verification. Apparent symptoms routinely mislead; the skill enforces the methodology that finds what actually broke.

---

## Sub-agent Dispatch

Use Pi's `task` tool for all sub-agent work. Sub-agents have isolated context → construct their prompts with exactly what they need.

**⛔ Model override prohibition:** Do NOT pass `model: "claude-sonnet"` or any specific model unless explicitly required"

## Batch Implementation & Parallel Dispatch

**Never ask "sequential or parallel?" — always plan the optimal parallelization yourself.** The default is maximum parallelism. The user started the session to get work done, not to manage a task queue.

### Decomposition maps parallelism

- When decomposing work (epic or multi-issue batch), explicitly map what can run in parallel.
- While waiting for a human gate (UX approval, design review) → dispatch sub-agents for other independent work

## Data Access Transparency

Announce with a brief FYI **before** accessing:

1. **External services** — MCP servers, web searches, API calls
2. **Files outside the project directory** — anything not under the current repo
3. **Sensitive files** — `.env`, credentials, keys, tokens, secrets
4. Announce skill invocations: "I'm using the [skill-name] skill to [purpose]."
5. Announce sub-agent dispatches: "Dispatching sub-agent for [purpose]..."

Format: `📡 [source] — [what] — [why]`

Does **not** apply to: routine project file reads, git operations, local shell commands, context7 doc lookups.

---

## Editing Rules

- **Never use sed for multi-line code changes.**
- **Never use `git add -A`** — always stage specific files.
- **Never use a bare `git stash pop`/`apply` in a worktree lane** — `refs/stash` is shared by every
  worktree; see *Repo-Specific Conventions → Git Workflow* and `tools/lane_stash.py` (#8051).
- **Prefer the `edit` tool over `write`** for targeted changes to existing files.
- **Commit messages: always `git commit -F <file>` — never `-m`, never a heredoc.** The message
  message file goes in a **repo- and worktree-unique temp directory**, never a shared
  `/tmp/commit-msg-<branch>.md` — a branch name is unique per repo, not globally, so concurrent
  sessions in different repos silently overwrite each other's message (#729). The path is
  `${TMPDIR:-/tmp}/pi-commit-msg-$(git rev-parse --absolute-git-dir | cksum | cut -d' ' -f1)/$(git rev-parse --abbrev-ref HEAD | tr '/' '-').md` —
  `write` the message there (the write tool creates the directory), then commit with `-F`.
  `--absolute-git-dir` is per-repo AND worktree-aware — a linked worktree gets *its own* gitdir —
  and its `cksum` names the directory, so cross-repo and cross-worktree collisions cannot happen
  in practice — a 32-bit digest makes a clash a ~1-in-4-billion coincidence rather than the
  *guaranteed* clash the old fixed path produced.
  ⛔ **Never put it under `.git/`.** That was the first attempt and it is refused: the
  `main-worktree-guard` extension freezes any `.git/…` write as *hub git-metadata* for every
  unhatched session — the fleet default for `task` children — so the mandated `write` would be
  blocked and the agent left to improvise. `$TMPDIR` keyed by the git-dir checksum gives the same
  uniqueness, entirely outside every checkout. (Two sessions in the *same* worktree on the *same*
  branch still share the file; that case was always racy at the index level anyway.)
  ⛔ **Every bash tool call is a FRESH SHELL, and one call must not both assign and commit.** A
  `MSG=…` set in one call is **unset** in the next, so a later `git commit -F "$MSG"` commits from
  an **empty path** and `rm -f "$MSG"` silently removes nothing (both verified). Assigning `MSG`
  in the same call as the commit is *also* refused by the verification gate ("in-batch mutation
  chain"). So put the substitution **inline in the commit command** — no variable:
  `git commit -F "${TMPDIR:-/tmp}/pi-commit-msg-$(git rev-parse --absolute-git-dir | cksum | cut -d' ' -f1)/$(git rev-parse --abbrev-ref HEAD | tr '/' '-').md"`,
  then delete the message file in a **separate** call, re-deriving the path the same way.
  Both `-m "…"` and heredocs pass the message
  through the shell first — backticked spans run as command substitution, `$VAR`/`$(…)` expand,
  `${…}`/`{{ }}` break — and the failure is **silent**: the substitution yields an empty string,
  git accepts the mangled result, and only a human reading the log sees the hole. The
  `commit-msg` hook warns on the signature (unbalanced backticks, or a doubled space where inline
  code should be) when husky hooks are installed — do not rely on it running (#672). On a hit:
  amend **before** pushing; if it is already pushed, post a correction note instead of silently
  force-pushing. Worked example: `skills/commit-workflow/workflow/02-commit-pr.md`.

## Tool Quality & Retirement

- **Two-strikes rule:** If any pipeline tool or script requires >1 manual-fix cycle per use, file a retirement issue. Don't accumulate patches.

---

## Documentation Filing Protocol

Before recording any information, find the correct home first:

1. **Behavioral rule for agents?** → in this file (`AGENTS.md`)
2. **Does a `docs/` file already cover this topic?** → Check your docs index and update that file
3. **New concept with no existing doc?** → Prefer extending an existing `docs/` file over creating a new one. If a new file is genuinely needed, register it in your docs index
4. **Raw coding gotcha** (trips you up mid-code, no natural docs home)? → One concise line in `MEMORY.md`

<!-- REPO-SPECIFIC: Add your doc routing rules (e.g., "For topic-to-file routing, see docs/00_index.md") -->

### Entity Annotation

When writing or updating any doc in `docs/`, auto-populate entity metadata from session context:

- `aboutSubjects` — from session team context, `ownedBy` in frontmatter, team detected from file path
- `aboutObjects` — from governing agreement, parent epic reference, repo name
- If ambiguous, ask: "This doc references entity X — is that correct?"
- Never leave entity fields empty when context is available

<!-- REPO-SPECIFIC: Reference your ontology doc for entity types and predicates. Canonical ontology: tortoise repo `docs/ONTOLOGY.md` (v3.1) — fetch: `gh api repos/daniel-ospina/tortoise/contents/docs/ONTOLOGY.md --jq .content | base64 -d` (§1.1 types, §2.2 predicates). In repos that keep a docs/teams tree (eldato layout), reference `docs/teams/<team>/domains (S1)/<domain>/ONTOLOGY.md` if present. -->

## Memory Hygiene

- `MEMORY.md` must stay under 150 lines.
- `MEMORY.md` = raw coding gotchas only (things that bite mid-code). Not an implementation log, not a docs index.
- Format: `[category]: [what broke] → [root cause] → [the fix]`

## Repo-Specific Conventions — Tortoise

### Project Identity

Public repository that houses:

- **Tortoise:** Python graph engine for semantic/epistemic/episodic agent memory and reasoning (SDK, MCP server, EP belief propagation)
- **Strategy docs:** product strategy, competitive analysis, pricing research
- **Internal operations:** agent skills, CI/CD, coordination scripts (shared with premise-labs lineage)
- **Web presence:** company: premiselabs.co , product marketing: tortoise.premiselabs.co , product dashboard: app.premiselabs.co

### Language & Runtime Conventions

#### Python (Tortoise SDK)

- Python 3.12+ (see `.python-version`). No build step — interpreted.
- Install (canonical dev env — includes the extras the real battery lanes need): `uv sync --extra embeddings --extra parity` (min uv 0.6.0). The committed `uv.lock` is the dev-environment source of truth; `uv lock --check` gates lockfile drift in CI.
  - ⚠️ `uv sync` with an explicit `--extra` is EXACT: it SILENTLY REMOVES every extra you do NOT name (`uv sync --extra embeddings` drops `parity`/pyarrow — how a measurement run broke mid-investigation, #2985). Name every extra the lane needs in ONE command, or use `--all-extras`.
  - Plain `uv sync` (no extras) yields a **KEYWORD-ONLY product**: `EmbeddingModel.get()` returns None, the dense retrieval leg is never submitted, and retrieval silently degrades to FTS-only. Real lanes fail closed on this via `battery/runner/retrieval_preflight.py::require_hybrid_retrieval` (#2985) — do not "fix" a refusal by dropping the extra.
- Run commands/tests: `uv run <cmd>` — e.g. `uv run pytest tests/ -v`
- `pip install -e .` remains the legacy/CI install path (python-ci.yml); uv is canonical for local dev.
- Imports: prefer `from pathlib import Path` for path resolution — never hardcode absolute paths
- Type hints: `from __future__ import annotations` at top of all modules

#### TypeScript / Node.js (CI, Scripts, Tooling)

- Node.js 20+. Scripts are plain CJS (no build step).
- No `package.json` at root — scripts are standalone with zero npm dependencies
- `agent-infra/` provides shared CI tooling and bootstrap scripts

### Paths

- **Repo root:** `Path(__file__).resolve().parent.parent` (from tests/) or `Path(__file__).resolve().parent` (from tortoise/)
- **Import tortoise:** `sys.path.insert(0, str(Path(__file__).resolve().parent))` from graph-scripts/ or tests/

### Skill Compliance Table

| Trigger | Must invoke | Consequence of skipping |
|---|---|---|
| Any git operation (commit, push, merge) | `skills/commit-workflow/SKILL.md` | No review gate, unreviewed code in production |
| Any Tortoise graph write (create point, operator, mitigation, NAND, supersede, annotate) | `skills/how-to-use-tortoise/SKILL.md` | EP weights nuked by batch-connected mitigations, orphaned NANDs |
| Starting work on any issue whose root is being investigated anywhere in the fleet — **read the graph BEFORE you derive** | `~/.pi/agent/state/TORTOISE-GRAPH-BRIEF.md` (URI, node ids, read/write recipes, the 8 trap rules) | A lane re-derives a conclusion the map already holds — or already refuted — and reports it as new (#6134: a root re-investigated that the graph already held, and a false "the SDK cannot delete an operator" that was one call away from disproof) |
| Writing an implementation plan | `skills/writing-plans/SKILL.md` | Unplanned code, missed design decisions |
| Scoping an issue | `skills/issue-scoping/SKILL.md` | Unscoped work, missed complexity rating |
| Reviewing a PR | `skills/code-review/SKILL.md` | Unreviewed code in production |
| Finding bugs | `skills/find-bugs/SKILL.md` | Missed regressions |
| Any non-trivial research | `skills/research/SKILL.md` | Shallow analysis, costly rework |
| Writing a company strategy, competitor, GTM/SEO, finance/investor or other commercial document | This file → **Company Strategy, Competitors, GTM and Unit Economics Go to `premise-labs`** (and `CONTRIBUTING.md` → "May this be committed to a public repo?") | The document is PUBLISHED the moment it is committed, and stays readable in the history after a later deletion — #15919 retired 22 such files from `main` |
| Dispatching work on any issue (worktree, branch, sub-agent, parallel workstream) | `uv run python tools/collision_preflight.py <N> --repo .` — must exit 0 before dispatch | A second agent duplicates live work; overlapping PRs and a wasted dispatch cycle (#3061) |
| Starting a lane that must **land** work — run it **before the first hour**, not at the push step (by then the work is already undeliverable) | `uv run python tools/gh_write_preflight.py` — must exit 0 | The 17-lanes/0-landings shape: a read-only token exported **as** `GH_TOKEN` shadowed the write-capable credential in `hosts.yml` (`GH_TOKEN` takes precedence over stored credentials), so every lane resolved the read-only one, did the work, could not deliver, and honestly reported "built, parked". The probe pushes a throwaway ref, confirms it with `ls-remote` and deletes it, so a PASS is evidence about **`origin`'s push URL** and the credential a push there uses — not about `remote.pushDefault` / `branch.<b>.pushRemote`, which the probe does not resolve (#11053 item 1), so in a triangular workflow a PASS is about a destination the lane's own `git push` may not use. **Read the reason, not just the exit code** — `REASONS` is a CLOSED set and its members name different classes: `push-unknown` and `internal-error` are **NO VERDICT** (the push did not complete / the probe itself failed) — re-run, never read either as a read-only credential; `delete-failed` is **litter** on a shared remote, not incapability, because the push already succeeded. Exit **2** is argparse's own usage error, never a verdict. ⚠️ It measures ONE thing — that the credential can write repository **contents** here: it does not measure `pull requests: write`, and a token missing the `workflow` scope is classified `push-refused` (git's own message is the only signal, so it is indistinguishable from branch protection) — hence a lane whose HEAD touches `.github/workflows/*` must read git's text itself (#9141, #9589). Its stated residuals (a `SIGTERM`-killed probe can leave the ref behind; a branch-creation ruleset can invert the verdict) are in the tool's docstring, not hidden here. ⛔ **And a push target that consults NO credential is UNMEASURED, not a PASS**: for a checkout whose push target is a local path, a `file://` remote or a `url.<local>.insteadOf` mirror, the probe writes over the filesystem with no credential in the loop and still prints `GH-WRITE-OK` (measured — `/tmp/lp-probe` reproduction in #11053 item 5), so on that shape it proves nothing about delivery; do not read it as a credential verdict, and do not run this gate as evidence there until #11053 item 5 lands. |

### ⛔ HARD RULE: Company Strategy, Competitors, GTM and Unit Economics Go to `premise-labs`

**This repository is PUBLIC. Write private company material into the private repo (`premise-labs`)
from the start — do not write it here and plan to move it.** The rule it applies is
`CONTRIBUTING.md` → *"May this be committed to a public repo?"*; read it before you create a
document rather than after.

**Goes to `premise-labs`, never here:** company strategy and sequencing · competitive
intelligence (profiles, moats, weakness analysis, attack plans) · GTM, sales and SEO playbooks ·
unit economics, cost basis, margins, per-tier COGS · investor, board and legal/counterparty
documents. That is source routing (Layer 3), and it is the layer that PREVENTS the mistake — the
guard below only catches what slipped.

**Stays here:** the published offer (what a customer pays: `product/pricing.json`) · how the
product behaves · measurements of the product's own behaviour · mechanism-named technical
comparisons of other systems (`docs/research/2026-09-09-competitor-memory-architecture.md`,
`docs/benchmarks/comparison-systems.md`). The difference is the **audience**, not the topic: "is
this a mechanism we would explain to a customer, or is it what we think about a rival?"

**Why the directory is the whole problem:** a public repo is a publication. A file committed here
is published in that moment, and it **stays readable in the git history after a later commit
deletes it** — so "I will move it next week" is not a plan, and a `git revert` is not an undo. That
is why #15919 retired 22 such files from `main` rather than reorganising them.

**The guard (Layers 1 + 1.5), and what to do when it refuses you:**

```bash
uv run python tools/public_repo_hygiene.py --all          # CI: the whole tracked tree
uv run python tools/public_repo_hygiene.py --staged       # .husky/pre-commit (also a .pre-commit hook)
uv run python tools/public_repo_hygiene.py --diff origin/main --semantic   # .husky/pre-push
```

A refusal prints **why** (the rule), **where the content belongs** (`premise-labs/<path>`), and
**how to override** it.

⚠️ **The two hooks run only once husky is installed** — `core.hooksPath` is unset in a fresh
checkout (`#672`), so on a bare clone `.husky/pre-commit` and `.husky/pre-push` are inert and CI is
the only enforcement, which is *after* the push — and only over the tree a merge would publish, so a
document added and then deleted on the same branch is invisible to it. Until the hooks are live,
**run the command yourself as the last step before pushing**: `--diff origin/main` (`--staged`
belongs *before the commit* — it is empty after one, and reports `0 file(s) checked`). And do not
read "the hook is in the repo" as "the hook ran". The override is deliberate and takes one of two forms, in the file itself:
`audience: public` in YAML frontmatter, or a `# public-repo-ok: <reason>` line among the first 20.
⛔ Both LOSE to an `audience: private` / `confidential: true` in the same file, and neither is a
substitute for asking whether the document should be public at all. `--semantic` (Layer 1.5) asks
the `jev` model the question a path rule cannot answer; it runs **locally only** and **fails open**
(a missing key, an offline laptop or a timeout prints one warning and never blocks a push).

### ⛔ HARD RULE: MCP/SDK Surface Approval — Ask Daniel Before You Change the Surface

You may **not** add or remove a tool from the MCP surface, or a method from the SDK surface,
without **human approval from Daniel**. This is a mandated rule, not a suggestion, and it is not
machine-enforced.

- **THE RULE.** The MCP tool surface is `TOOL_REGISTRY` in `tortoise/tool_registry.py`; the SDK
  surface is the public (non-underscore) methods on `TortoiseSDK` in `tortoise/sdk.py`. Adding,
  removing, or renaming either is a surface change.
- **WHY IT EXISTS.** The surface is the contract every agent and customer integration is built
  on — changing it changes what every agent can see and do, so it materially affects customer
  outcomes.
- **WHAT TO DO.** Get Daniel's approval **first**, before you write the change or re-cut the
  baseline, through the "USER QUESTIONS" / "DECISION RELAY" path above: name the tool or method,
  say what it does and why it is needed. Then follow `CONTRIBUTING.md` → "The MCP tool surface and
  public SDK methods cannot grow by accident".
- **THE GATE IS NOT THE APPROVAL.** `tools/surface-guard.py` and `tools/surface_manifest.py check`
  are **drift controls**: a change that updates the code and `config/surface-manifest.yml`
  together **passes both**. They catch an *unrecorded* change and cannot tell an approved addition
  from an unapproved one. A green run is not consent.

Do **not** propose replacing this with a GitHub ruleset, `CODEOWNERS`, a required second approver,
or a separate automation identity — the owner **rejected** that direction on #4282 as
over-engineering.

### ⛔ HARD RULE: Collision Pre-Flight Before Any Dispatch

Before spawning a workstream, opening a worktree, or dispatching a sub-agent for issue **N**,
run the collision pre-flight — **all surfaces queried, and untruncated where truncation could
matter**:

```bash
# from the target repo's worktree (`--repo .` pins the target to THIS repo):
uv run python tools/collision_preflight.py <N> --repo .
# or name the repo explicitly (required when dispatching an issue that lives in
# another repo — the tool RESOLVES the target, it never infers it from the cwd):
uv run python tools/collision_preflight.py <N> --repo owner/name
```

**Asking "who is on #N?" is a different question from "may I dispatch?"** The pre-flight is the
*gate* — it exits 1 on a collision, 2 when a surface cannot be queried, and 4 when the issue is
already LANDED (its work has shipped — verify and close it, or re-state the remaining scope; do NOT
dispatch). For the human-facing question use the supported verb, which *answers*: it reuses the
pre-flight's own enumeration (so the two cannot disagree), exits 0 for a complete answer — including
a landed issue, reported under its own LANDED heading, which is a real answer and not "nobody" — and
2, never 1, when a surface could not be queried:

```bash
tools/who-is-on.sh <N> --repo .   # who holds #N — local-only branches + worktrees included
tools/who-is-on.sh --inventory    # local-only branches carrying uncommitted work (#4256)
```

Never answer "who is on #N?" from a remote-only `gh` query: it enumerates REMOTE refs only, so it
cannot see a branch that was never pushed or a worktree's uncommitted changes — and reports live
work as free. That gap is #4256.

**Consequence of skipping:** a parallel agent duplicates work already in flight — two overlapping
PRs, a wasted dispatch cycle, and a consolidation decision that should never have been needed
(#2985 vs PR #3005, #2952 vs PR #3018 — the incident in #3061). A truncated or partial check is
worse than none: it manufactures false confidence. Never `grep`/`head`/`tail` a completeness check.

### Shared capability — JEV

**JEV is a shared, decision-only capability** — a third-party model ([TypeSafe's Jev](https://docs.typesafe.ai))
used by fleet tooling wherever a decision is about **meaning** rather than identity. *Decision-only*
is the property that makes it a shared capability rather than a model call: it can only return a
value inside the schema the caller supplies (`Choice` / `Score` / `Noul` — a calibrated 0–1
probability, mixable in one call), so it cannot invent a name or a label that was not offered.

**The division of labour is the contract: the MODEL labels; the calling code does only
mechanics** — pre-filter, batching, thresholds, caching, and fail-closed degradation. A caller may
not let the model's probability *be* the verdict: the threshold band, the cache identity, and the
failure paths belong to the caller, and they must be **measured and pinned, not assumed**.

- **In-repo use:** ✅ **one, internal and OFF by default** — `tortoise/s2_decision_seam.py` (`#5087`)
  is the S2.2/S2.3 seam: `vet-v2` (`noul` + `score` per candidate) and `classify-v2` (a `choice`
  over the kinds the kNN offered), every question carrying the untrusted-data framing
  (`#10077`/`#10117`), armed only by `TORTOISE_S2_DECISION_SEAM`, consumed through
  `vet_gate.vet_candidates(arbiter=…)` and `KindClassifier(tail_decider=…)`. That flag arms S2.2
  unconditionally (it overrides an explicit `TORTOISE_VET=0`, because the seam *is* the arbiter) and
  arms S2.3 only where a `KindClassifier` is built (`TORTOISE_CLASSIFY_LATER=1`). What it does, what
  it does not do, and its measured cost: `docs/architecture/S2-DECISION-SEAM.md`. **Do not rebuild it.**
  ⛔ **The previous use is deliberately gone.**
  `tools/collision_preflight.py` used JEV for the claim-ownership `Noul` question ("is this comment a
  lane taking ownership of the issue's work?") — model `jev-1.13.0` at the time this was
  measured. The fleet's model constant is `jev-latest` by owner ruling 2026-10-27, and the
  switch **landed** in agent-infra#2914 (merged 2026-10-27), so agent-infra `main` sends the
  alias as well. What can still lag is a COPY: the three deployed JEV callers under
  `~/.pi/agent/scripts/` — `turn-classify.py`, `ask-owner.py`, and `lane-actions.py` (which
  carries no constant of its own and sends `LV.JEV_MODEL` from `state/lane-verdict.py`) — are
  DERIVED from an agent-infra checkout, so they mirror whatever that checkout held WHEN
  BOOTSTRAPPED — a bootstrap from a checkout that predates that merge reverts
  them to the pin (observed 2026-10-27 12:52), a derivation artefact rather than a decision. So
  name which checkout YOUR copies came from; do not assume the pin means the fleet was never moved.
  `~/.pi/agent/state/lane-verdict.py` is the exception: bootstrap never writes `state/`, so it
  is hand-maintained and a pin there is an edit, not a derivation (a box without that file has
  nothing to assert there). Assert all three after any bootstrap:
  `grep -rn 'JEV_MODEL =' ~/.pi/agent/scripts/turn-classify.py ~/.pi/agent/scripts/ask-owner.py ~/.pi/agent/state/lane-verdict.py`
  (three paths — a bare `grep 'JEV_MODEL ='` reads stdin and answers nothing). Either way a measurement
  of this seam must name its model rather than assume one. Prompt version
  `claim-ownership-v1`, CLEAN at p < 0.50, the band `[0.50, 0.70)` a HIT. **#8175 deleted that
  path**, so the claim gate no longer calls JEV, no longer reads comment prose, and has no
  `COLLISION_PREFLIGHT_JEV*` seam at all: it decides from the **holder** — the fleet board's own
  mechanical attribution (branch slug / worktree path / the lane's own first user message) plus
  that lane's own `session.pid_alive` (a live process keeps blocking even when its cmux workspace
  is gone — `lane_live_map` folds a terminal workspace to dead even then, so the gate reads the pid
  directly). The reasons are recorded in that module's docstring under "Claim gate —
  the HOLDER, never prose"; the short version is that a **probability that only the caller can
  interpret is not a mechanical answer**, and this gate needs one.
- **When a caller does wire it:** the request shape is pinned by the caller and verified against the
  live endpoint — it is deliberately NOT restated here. A shape copied out of prose is how the next
  caller gets a 400 that blames its own code; copy the working construction in the caller instead
  (#7866 is the open finding on that shape).
- **Rationale and JEV's decision-only properties:** `docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md`
  §"✅ Jev for classification is cheap — but ⚠️ `llm_tail` is not the seam" (the live rationale), and
  `docs/architecture/EXTRACTOR-V4-ARCHITECTURE-CHANGELOG.md` §"… the seam does NOT yet exist" — kept as
  the record of *why* the seam was needed; the seam itself is built, see
  `docs/architecture/S2-DECISION-SEAM.md` — not this file.

### ⛔ HARD RULE: Prove the Credential Can WRITE — before an hour you cannot deliver

**One line, as the lane's FIRST command — before any work you intend to deliver:**
`uv run python tools/gh_write_preflight.py --repo .`

It proves the write by **doing** it: push the commit already at `HEAD` onto a namespaced throwaway
ref (`gh-write-preflight/<utc>-<pid>-<rand>`), confirm it with `git ls-remote` (never trusting
`git push`'s own exit code), delete it, confirm the delete the same way. ⚠️ A probe killed by
`SIGTERM` (what a fleet watchdog sends) runs no cleanup, so it can leave the ref behind and print
no verdict: after a killed run, check `git ls-remote <remote> 'refs/heads/<prefix>/*'` — using the
`--remote` and `--probe-ref-prefix` you actually ran with, which default to `origin` and
`gh-write-preflight`.

- `exit 0` = `GH-WRITE-OK(<remote>) — push confirmed by ls-remote; <cleanup>` — the credential can
  write **repository contents**, measured by the one operation that needs it: a throwaway ref was
  **created and confirmed on the remote**, then deleted — unless cleanup was switched off or could not
  be confirmed. That is the `git push` path, so a lane can publish its branch (which is what every
  later step needs a remote ref for) — subject to the branch-ruleset caveat in the `push-refused`
  bullet below, which is the one sub-case of `push-refused` where the branch *namespace* — not the
  credential — is what the remote rejects. Read the `cleanup`
  clause rather than assuming the remote is clean: `deleted` (confirmed), `KEPT (--keep-ref)` (asked
  for), or `deletion UNCONFIRMED` (the delete or its read-back failed — the credential still wrote;
  check the remote).
  ⛔ Under `--json` **no OK line is printed at all** — stdout is pure JSON and the verdict lives in
  its `writable` / `cleaned_up` fields, so a caller that greps for `GH-WRITE-OK` must not pass
  `--json`. The `GH-WRITE-UNAVAILABLE` marker is different: it goes to stderr in **both** modes.
- `exit 1` = `GH-WRITE-UNAVAILABLE(<reason>)` — the MARKER goes to **stderr** (stdout carries the
  human render, or pure JSON under `--json`). Do **not** start the work until the reason is
  resolved, but the resolution differs by class and only a **credential** refusal means "park": the
  NO-VERDICT and environment tokens below are cleared by re-running, by fixing the invocation, or by
  repairing the box or config the reason names — `git-absent` and `no-remote` will not clear by
  re-running the same command on the same box.
  `REASONS` is a **closed set of ten** and the module docstring publishes all of it. **Ten tokens,
  three groupings — plus one token that reads like a refusal and is not:**
  - **refusal** — `push-refused`. ⛔ **ONLY ONE of its causes is the credential, so read the detail
    before you park** — parking any of the others is the failure this rule exists to prevent.
    `REASONS` names two of them on the marker line itself — **no network** and **branch protection /
    a ruleset** — and two more reach the token only through the `detail` line: a **transport
    failure** (the failing step's own detail), and a push that **exited 0 without reporting a ref
    update**, where nothing failed and the tool writes the message itself (`nothing was written, so
    write capability is not proven` — `tools/gh_write_preflight.py:816-819`). None of
    those four is "re-mint the credential": re-run, or read the detail — and for branch protection
    the remedy is the caveat below.
    ⚠️ **A ruleset that restricts branch *creation* to a pattern (say `main`/`fix/*`) can refuse the
    PROBE's namespace `gh-write-preflight/…` while permitting YOUR OWN branch** — the tool's own
    STATED RESIDUAL, and it reports `push-refused` for a credential that CAN write. So a
    `push-refused` is not proof your branch is refused: when the failure detail carries git's own
    protection evidence — `protected branch`, `policy prohibits`, or a `GH006`/`GH013` rule
    violation — re-run once with `--probe-ref-prefix <a namespace the ruleset allows>` before
    concluding the credential is read-only and reporting BLOCKED. Otherwise you park work that would
    have landed, which is the failure this whole rule exists to prevent. (The failing step keeps only
    its last 800 characters, so if the code itself is truncated, read this bullet rather than
    concluding "read-only".)
  - **NO VERDICT, re-run — never "read-only"** — `push-unknown` (the push did not COMPLETE: timed
    out, signalled, no output), `internal-error` (the probe itself failed), `remote-unreachable` (the
    reachability read itself failed — transport, DNS, a wrong remote URL, or read-side auth; the
    tool's own suite calls a `remote-unreachable` on a credential that CAN write "a false block, the
    one failure this tool must never add"), and `verify-mismatch` (the push claimed success but
    the confirming `ls-remote` did not show the ref **at our sha** — which also covers a read that
    could not be performed, since an unreadable target is not a proven one). Folding any of these
    into `push-refused` parks deliverable work on a slow, unreachable or OOM-killed push; the closed
    set is pinned by `test_the_contract_publishes_the_closed_reason_set`. ⛔ If any of them unwound
    AFTER its push, a probe ref may be sitting on the remote. Do not rely on the detail line to name
    it — read `cleaned_up` / `leftover_ref` / `probe_ref` instead, because the detail may name no ref
    at all (it is stdout+stderr, truncated to the last 800 characters) and the survivor note is
    appended under ANY reason (`delete-failed` is stamped only when nothing else explains the
    failure) — then delete that ref as the `delete-failed` bullet says.
  - **environment, not the credential** — `git-absent`, `not-a-repo` (`--repo` is a CHECKOUT PATH,
    never `owner/name`), `no-remote` (no remote of that name), `no-head` (`HEAD` does not resolve).
  - `delete-failed` is **litter, not capability** — the push already succeeded. ⛔ **A RE-RUN DOES NOT
    CLEAN IT**: every run mints a NEW ref (`<utc>-<pid>-<rand>`) and deletes only its own, so a
    remote that refuses deletes grows one survivor per run. The tool names it — `PROBE REF SURVIVED
    on <remote>: refs/heads/<ref>` (`probe_ref`, or the `detail` field under `--json`) — so delete
    THAT ref (`git push <remote> --delete <ref>`), then re-run. In plain mode `detail` is printed
    truncated to its **last 600** characters, so on a verbose delete refusal the marker and the ref
    name in it can be cut away; `--json` is the reliable read. If the remote refuses the delete too,
    re-probe under a namespace it will let you create **and** delete (`--probe-ref-prefix`). Never
    read it as "lanes cannot deliver".
- `exit 2` = usage (argparse's own code, deliberately not a verdict).

**Why it is a gate and not a courtesy call.** `gh` resolves `GH_TOKEN` → `GITHUB_TOKEN` →
`$HOME/.config/gh/hosts.yml`, and GitHub's manual states it *"takes precedence over previously
stored credentials"* — so a cell that exports a **read-only** token as `GH_TOKEN` never
reaches the write-capable OAuth token sitting in `hosts.yml`. `git push` inherits the same choice
through `credential.helper = !gh auth git-credential`. Measured 2026-11-05: a **17-lane wave produced
0 landings** while every lane honestly reported "built, parked" — none misreported itself; nothing
had asked whether the credential could push at all.

**Three proxies are rejected, all of them relied on in the fleet at some point** — none of them is this test:

- **`gh auth status`** exits **0** for a read-only credential: it reports that the credential exists
  and is valid, never that it can write.
- **`GET /repos/{o}/{r}` → `.permissions.push`** (and GraphQL `viewerPermission`) reports the
  permissions the **authenticated USER** holds, not the ones the **token was granted**. A
  fine-grained PAT with `contents: read` authenticates AS THE USER, so it reads `{"admin":true,
  "push":true,…}` while every push it makes is refused. On a fine-grained PAT, `Issues: write`,
  `Pull requests: write` and `Contents: write` are **separately granted** — `issues=write` can
  be present while the PR surface 403s on the same token in the same minute (#10930).
- **`X-Oauth-Scopes` is EMPTY/ABSENT for a fine-grained PAT**, so its absence is not evidence
  either: the header that names scopes does not exist on this credential kind.

⛔ **THE 201-vs-403 TRAP — a measurement that invites a CAUSE it cannot support.** MEASURED
(#10930): the SAME token, in the SAME minute, returns `201` on
`POST /repos/{o}/{r}/issues/{n}/comments` for an ISSUE number and `403 Resource not accessible by
personal access token` for a PR number (a PR comment is created through the issues endpoint, where
`{n}` is the PR) — and **both** responses carry the identical
`X-Accepted-Github-Permissions: issues=write; pull_requests=write`, so that header does **NOT**
explain the difference. ⛔ **The CAUSE is NOT isolated and NO causal explanation may be recorded from
that measurement alone** — not "needs `Pull requests: write`", not "needs PR read": GitHub's
endpoint page says the fine-grained token "must have at least one of the following permission sets:
'Issues' repository permissions (write), 'Pull requests' repository permissions (write)" — only
WRITE sets, and no read one — so a token holding `Issues: write` is **documented as sufficient** for
a PR comment. What IS documented and load-bearing is the endpoint mapping: `git push`,
`POST /git/refs` and LANDING (`PUT /pulls/{n}/merge`) all sit under **Contents** on GitHub's
permissions-required page, so they are all `Contents: write` — a token with `Issues` +
`Pull requests` write and `Contents: read` passes a two-surface probe and then cannot publish its
own branch or land.

⛔ **THE CLAIM IS NO WIDER THAN THE MEASUREMENT — this proves `Contents: write` and nothing else.**
It does **not** probe `Issues: write` or `Pull requests: write`, so `exit 0` does **not** promise a PR
create, a PR comment, a constituent-PR close, or an issue close — any of those can 403 on a token
whose contents half is fine, and vice versa. #10930 records the requirement exactly: a **landing**
lane's preflight must prove **three grants** — `Contents`, `Pull requests`, `Issues` — **not two**,
because #10945's two legs were `Contents` and `Pull requests` **only**, so a token holding those two
and **no** `Issues: write` passes that probe without ever measuring the third grant — the grants are
independent, and the token measured on #10930 is a shape where one grant is present and another
absent. This gate proves one of the three. If your lane LANDS — comments the evidence on the PR,
closes constituents, closes delivered issues — `exit 0` proves none of that, so prove those two
surfaces by the operation itself before you start. ⛔ **The route selects the grant, but not always
uniquely** — which is why a naive two-route proof false-PASSes a token of #10945's shape, holding
`Contents` and `Pull requests` but no `Issues`:

- `PATCH /repos/{o}/{r}/pulls/{n}` (no-op title) needs `Pull requests` write and nothing else, so it
  is a valid leg. #10930 measured it **residue-free** on a PR number.
- `PATCH /repos/{o}/{r}/issues/{n}` is documented as **at least one of** `Issues` **or** `Pull
  requests` write — so it CANNOT prove `Issues: write`: a token holding `Pull requests` and no
  `Issues` passes it, which is #10945's two-leg shape exactly.
- The Issues leg needs an endpoint whose permission set is Issues-only. `POST /repos/{o}/{r}/issues`
  is, but it creates a real issue — close it, or record the residue rather than leaving it.

If the **Issues** leg cannot be proven without residue, **escalate rather than build**; do not record
a surface as proven because a proxy for it passed. The preflight also proves the credential **`git`**
resolves for this checkout's push URL (normally the same token `gh` resolves, because the helper is
`!gh auth git-credential`; a box whose helper is something else is the exception — and even for one
token the grant is **per resource kind**, which is why the surfaces above stay unproven).

### ⛔ HARD RULE: A production write credential is never ambient — experiments run against a disposable tenant

**A lane that wants to exercise the hosted write path uses `tools/scratch_tenant.py`. The box's
ambient credential is the tenant's credential, and using it for an experiment is `#15446`.**

`#15446` found synthetic `det-*`/`ctrl-*` claims inside the dogfood tenant's live graph. The writer
was not a suite — it was an ad-hoc capture probe run **outside** pytest with the box's ambient
credential. Nothing on the box distinguished *experiment* from *product*: the credential decided, and
it was always the production one.

**The sanctioned destination — use it instead:**

```bash
# ⛔ EVERY bash tool call is a FRESH shell — an `export` in one call is gone in the next, so put the
# override on EACH command (or add the line to the box's `~/keys.env` once, so every shell has it):
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py init   # once per BOX (see the budget below)
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py run -- <cmd>    # exercise the write path against it
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py status          # ambient credential vs the target in force
SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch" uv run python tools/scratch_tenant.py down            # remove the credential THIS tool planted
```

⛔ **The signup budget is 2 teams per IP per 24 h, and the DEFAULT store is per CHECKOUT** —
`_repo_root()` is `git rev-parse --show-toplevel`, which in a linked worktree is that worktree. A box
with more than two fresh worktrees in a day therefore exhausts the budget and the destination goes
away, which is what sends a lane back to the ambient credential. Mint **once** and share:
`SCRATCH_TENANT_STORE="$HOME/.tortoise-scratch"` on every verb resolves that absolute path from any
cwd, and `run` still puts the disposable key in the child's environment. (A store copied from another
checkout also works — the `minted_by` marker travels with it.) **Measured 2026-12-15 on the `cmux`
box: `~/keys.env` exports no `SCRATCH_TENANT_STORE` and no profile sets one**, so the shared store is
NOT in force unless the command carries it — an `export` from an earlier tool call does not survive.
The tool makes that visible: when the default target is absent and a box-shared store is planted at
`$HOME/.tortoise-scratch`, `status`/`run` name it with the exact command, and `init` refuses before
spending a mint unless `--force` is given.

`init` mints through the product's own `tortoise signup` verb (isolated `HOME`, scrubbed
environment — a shared `HOME` would overwrite the box's credential with the throwaway one) and plants
the key in **whatever `_store_target()` resolves**: the project-local `./.tortoise` (gitignored) by
default, or `$SCRATCH_TENANT_STORE` when that is exported — `expanduser`'d, and REFUSED unless it is
an absolute path that is not a committable path inside a work tree, so the recipe above works because
its shell has already expanded `$HOME`. With that recipe the key lands at `$HOME/.tortoise-scratch`,
NOT at `./.tortoise`; look there before concluding the mint failed. `run` executes the child with
`TORTOISE_API_KEY` / `TORTOISE_MCP_API_KEY` / `TORTOISE_API_URL` / `TORTOISE_MCP_URL` **removed** and
the *disposable* key in their place, because `resolve_connection` reads the environment first: one
exported key silently shadows the store, and the throwaway key has to survive a child that `cd`s
elsewhere. ⛔ **Every backend write destination is removed for the same reason** — `run` scrubs the
**graph, record, control-plane and off-box object-store** names too (`AMBIENT_GRAPH_NAMES`,
`AMBIENT_CONTROL_NAMES` and `AMBIENT_STORE_NAMES` in `tools/scratch_tenant.py`, which is the list to
read rather than one to re-state here), because the credential names are not the only door to a real
backend: an experiment that constructs a `TortoiseSDK()` directly would write whatever graph the
ambient DSN named, an inherited Supabase **service-role** key mints and revokes API keys on the
production org, and an inherited `R2_*` credential opens a bucket in which `prune_record_backups`
**deletes** whole backup artifacts — the same *production-credential-ambient* failure, three more
doors along. A lane that genuinely wants the local graph passes it explicitly
(`run -- env TORTOISE_DB_URI=… …`), so the destination is a stated choice rather than an inheritance.
⚠️ **BACKENDS, not every directory:** the audit seam's FILE arm (`TORTOISE_AUDIT_FALLBACK_DIR`) is NOT
scrubbed, and scrubbing it would not close the `~/.tortoise` default a `run` child writes under
either — that is a residual of the seam, stated rather than claimed away, and the box's own path
names (`TORTOISE_EVENT_LOG_BASE_DIR`, `TORTOISE_INDEX_LOCK_DIR`, …) are filesystem, not a production
backend. `run` also refuses a store that is not a disposable target (same key or team as an ambient
credential, or no `minted_by` marker), and `down` requires that marker too — `./.tortoise` is also the
store `tortoise init --api-key` writes, which has no recovery token.

**Scope:** this is the env-first resolution path every write probe uses. The surfaces that exclude BOTH
the environment and `./.tortoise` — the session-start digest and the per-turn volunteer reflex
(`include_env=False, global_only=True`) — still read the global store under `run` by design, and
neither writes memory; the capture/upload verbs exclude only `./.tortoise`, so they do follow `run`'s
environment key. Neither `init` nor a bare `down` will overwrite or delete a store this tool did
not plant; `down --force` is the deliberate override for a store it did not plant, and an
unreadable store is refused even then.

**Why this is a destination and not a gate.** Three shapes were on the table on `#15492`; two lose on
evidence. The observed writer was raw HTTP with a bearer token from the environment, so a
`TORTOISE_ALLOW_PROD_WRITE=1`-style flag polices only the callers that already behave — `curl` walks
past it, and enforcing it server-side would be the new gate the owner's ruling refuses. A per-write
"is this target disposable?" assertion cannot be answered where the write happens: `POST
/v1/sessions` carries no graph selector — **the credential decides the tenant**. What is already true
is the useful part: the data-plane write handlers call `_require_scope(org, "graphs:write", …)` as
their first statement (`tests/test_tenancy_spine.py` pins points, sessions, dream and ingest against a
real minted key), so a credential that is not the tenant's **cannot address the tenant** (measured:
read of a production fixture session with the disposable credential → `404`; write naming `live-v4` →
`404 GRAPH_NOT_FOUND`), and the same read with the ambient credential → `200`.

**Scope, stated so nobody over-reads it.** This is the destination half. Making a box's *ambient*
credential non-writable is a credential re-provisioning that needs `keys:manage`, which a graph-scoped
key does not hold (`GET /v1/team` → `403`) — mint a `graphs:read`-scoped key for the tenant graph,
put it in `~/keys.env`, and keep the tenant's write key only where the capture seam reads it. Until
that lands, `not using` the ambient credential is the thing this rule asks of you. Decision record:
`docs/ops/15492-credential-ambience.md`. Tenancy topology: `#15138`.

### ⛔ HARD RULE: Confirm the Dispatch Landed — `cmux send` Success Is Not Delivery

Never dispatch to a cmux pane with a bare `cmux send`. **Use `tools/cmux_dispatch.py`** — it is the
only dispatch path that confirms the ARTIFACT rather than the send:

```bash
uv run python tools/cmux_dispatch.py send --workspace <ws> --surface <surf> \
    --label <lane> --file <brief.txt>        # 0 consumed · 4 queued (delivered) · 1 not consumed · 2 usage · 3 transport
```

`cmux send` exits 0 when *bytes were written to the terminal*, which is a different event from *the
message became a conversation message*. Two live failure modes sit downstream of that syscall and
are invisible to any exit code (#4292):

1. **Send-during-boot race** — bytes written before pi's TUI takes over stdin sit unsent in the
   composer (or are discarded).
2. **The boot-block prompt** — a freshly-booted pi can be blocked on `Press any key to continue...`
   (`dist/migrations.js::showDeprecationWarnings`, interactive mode, triggered by a non-fd/rg entry
   under a `tools/` directory). That prompt consumes the bytes as its keypress: the pointer is
   **eaten**, or its prefix is eaten and the remainder submitted as a **truncated turn**.

The dispatcher waits for the pane to be safe to send (dismissing a boot-block prompt instead of
feeding it the brief), sends text + a bare Enter, then confirms on **positive evidence that pi
took the message** — via either `cmux list-workspaces --json` → `latest_submitted_message` (it became
a turn) **or** the pane's pending-turn display (`Steering:` / `Follow-up:`, the queue pi accepted a
mid-turn submission into). It recovers automatically (release the composer with a bare Enter, or
dismiss-and-re-send when the text was eaten). It exits non-zero with `sent-but-not-consumed` when
the message appears in neither — **text still sitting in the composer is the UNSENT state, never a
success** (pi clears the editor before it queues).

A message pi ACCEPTS into its pending queue (`Steering:` / `Follow-up:`) is **delivered but not
consumed**: it exits **4**, not 0 (#7743). pi only drains the queue at the end of the current turn,
so on a lane wedged inside a turn — the pane `Working` with no descendant child and a frozen
transcript, surfaced as `pane_stalled_turn` by `tools/fleet_state.py` — a queued message is never
read. `--json` carries both `delivered` (true — do not re-send, that would duplicate) and `ok`
(false — the turn has not started), so a caller that must not duplicate keys on `delivered` and a
caller that needs the turn to have started keys on `ok` / exit 0.

**One-line check until every caller is migrated:** after dispatching, confirm the lane shows a
`Working` spinner (`cmux read-screen --workspace <ws> --lines 6`) before assuming it started. A pane
showing the pointer text above the status line with `0.0%` and no spinner has NOT started.

**Consequence of skipping:** a silently-dead lane is indistinguishable from a working one until the
work does not happen — or until a corrupted turn runs on a truncated brief. This cost a full
dispatch cycle and was invisible to every pre-existing check; it is also the most likely explanation
for three sends to one pane that were recorded as `OK` and never consumed.

### Key Directories

| Path | Purpose |
|------|---------|
| `tortoise/` | Python SDK, EP engine, MCP server, connectors |
| `tests/` | Test suite (pytest) |
| `graph-scripts/` | Historical graph operations (pricing decisions, migrations, audit) |
| `scripts/` → `$AGENT_INFRA_PATH/scripts` | Agent-infra shared scripts — **machine-local symlink, gitignored, not tracked** (#9475). Materialise it with `uv run python tools/link_agent_infra_scripts.py`; assert it with `--check`; assert the checkout itself is the pinned tree with `--pin-check` (#10114). A fresh clone has no `scripts/` until that runs (or `agent-infra init`/`update` does), because a git symlink blob cannot hold `$AGENT_INFRA_PATH` |
| `tools/` | In-repo tooling — e.g. `collision_preflight.py` (pre-dispatch in-flight-work check, #3061) and `who_is_on.py` / `who-is-on.sh` (the "who is on #N?" verb + stranded-work inventory, #4256) |
| `config/` | YAML configs (routing, pipelines) |
| `docs/` | Architecture, ontology, legal, strategy docs |
| `data/` | Event logs, extracted documents, ontology |
| `product/` | Product strategy, competition, pricing |
| `website/` | Landing page (`website/index.html`) |
| `validation/` | Schema validation rules |
| `skills/` | Agent skill definitions (shared with main repo) |
| `operations/` | Internal operations and coordination |

### Environment

- Copy `.env.example` to `.env` before running
- `TORTOISE_DB_URI` — FalkorDB connection string (`docker://` or `bolt://`)
- `AGENT_INFRA_PATH` — Path to agent-infra repo (required for bootstrap, pre-commit version gate)
- See `.env.example` for all variables

### Model Selection (Pi)

- **Most tasks:** `deepseek-v4-flash` (base default)
- **Graphics/visual tasks:** `qwen3.8-max` (Qwen 3.8) — interactive session only, where configured
- **Highly complex / tricky tasks:** `qwen3.8-max` (Qwen 3.8) — interactive session only, where configured
- **`task`-tool / sub-agent dispatch:** DeepSeek ONLY, per the base-head model-override rule. Non-DeepSeek models are never used for sub-agents.

### Git Workflow

- **Before any commit:** invoke `commit-workflow` skill
- **⛔ Never `git worktree remove --force` a dirty worktree — pin the work first.**
  `worktree remove --force` on a worktree with uncommitted changes returns **0** and destroys the
  content **irrecoverably**: an uncommitted line was never in the object DB, so there is no reflog
  entry, no `git fsck --unreachable` commit and no repair recipe — measured on a lane carrying
  ~4,500 uncommitted lines when its worktree vanished under a live reviewer process (#10812).
  Unlike the `lane_stash` hazard below, this one is NOT recoverable after the fact. Run
  `uv run python tools/lane_wip.py pin` first — before a long step, a reviewer hand-off, or any
  `remove`/`rm -rf`/reaper window. It snapshots BOTH views (`lane_wip`'s scratch-index tree of
  tracked modifications + untracked non-ignored files + deletions, and the real index tree) into
  `refs/pi-lane-wip/<lane-key>/<n>` **without touching HEAD, the index or the working tree**, so a
  pin is safe to take. `... list` shows the lane's pins, `... recover <ref> --into <path>` puts one
  back (the positional is the pin ref or its sha, NOT an index), and `... recipe` prints the
  recovery path instead of leaving it as folklore.
- **⛔ Never run a bare `git stash pop` / `git stash apply` / `git stash drop` in a worktree lane.**
  `refs/stash` and its reflog live in the **common** git dir, so the stack is repo-GLOBAL: a peer
  lane's `git stash push` renumbers YOUR entry, and your unqualified `git stash pop` then applies
  and **drops the PEER's entry** into your worktree (#2654, #3539, and a 7860/8482 lane that
  already knew the hazard — three recorded incidents, #8051). It presents as a *successful* pop:
  no conflict, no warning, no different exit status. Use `python tools/lane_stash.py push|pop|list`
  instead — it pins every entry to `refs/lane/<lane-key>/stash/<n>` and restores **by sha**, so a
  peer's entry is unreachable in either direction; `python tools/lane_stash.py check` is the
  executable detector (exit 1 = a bare `git stash pop` here would take work that is not provably
  this lane's — a peer lane's marker or lane ref, any entry only a branch name could attribute, or a
  `refs/stash` that resolves over an emptied reflog; a register that cannot be read at all is exit 2,
  a state error, so treat ANY non-zero as "do not run a bare `git stash pop`").
  `python tools/lane_stash.py recover <sha>` is the repair recipe for THIS lane's own dropped entry
  (it pins what it restores under the current lane), and it **refuses** an entry another lane's ref
  or `[<lane-key>]` marker names, or one that is not provably this lane's when nothing was dropped —
  whether the register ENUMERATES it, or `refs/stash` still NAMES it (an emptied reflog), since that
  only mints ownership; pass `-m` to assert it deliberately. Provenance is an own lane pin/applied
  record or an own `[<lane-key>]` marker, so an entry this lane provably owns is adopted without
  `-m` — pinning a peer's entry here would leave it claimed by both lanes, and `check` would then
  clear a bare pop on work that is not this lane's. To restore a *peer's* dropped entry,
  use `git stash store -m "<original subject>" <sha>` (the commit survives in the object DB), or let
  that lane recover it from its own worktree.
  `python tools/lane_stash.py discover` is the **finding** half of the repair: `recover <sha>`
  needs a sha, and the state that needs it is the one where the sha is invisible (the register row
  is gone, so `git stash list` shows nothing). It lists the unreachable stash commits that no lane
  ref pins and the register no longer enumerates — with their branch, their files and the exact
  `recover` invocation wherever `recover` will act on the entry — replacing the hand-rolled
  `git fsck --unreachable --no-reflogs | grep commit` plus eyeballing `WIP on <branch>` subjects
  that was the only way back in #3147 (#8423).
  It is read-only, and it prints a `recover` recipe only where `recover` will act on it: a bare
  `recover <sha>` for an entry carrying THIS lane's marker, and `recover <sha> -m "<why>"` for an
  unattributable one — where `-m` is you asserting the entry is yours. An entry whose objects are
  partially pruned (a parent commit is gone, so `git stash store` refuses it and even `-m` cannot
  help) is listed as **`restore: NONE`** rather than handed a recipe that would fail and read as
  "the work is gone". A peer's marked entry is
  listed with its owning lane and NO recipe at all: `recover` refuses it here by design, so
  restoring it is that lane's own work (or the deliberate `git stash store` recipe above).
  `tests/test_lane_stash.py` carries the 2-worktree reproduction. The lane rule
  also exists one repo up in agent-infra (skills + guard extension) as agent-infra #1264.
- Branch naming: `feat/`, `fix/`, `chore/` prefixes
- PRs auto-merge by default (no staging hold unless `deploy:staging` label)
- Pre-commit hook enforces agent-infra version sync via `.husky/pre-commit`

### ⛔ HARD RULE: Every lane leaves a `WORKTREE-REPORT.md` — silence is not a result

**Owner ruling, 2026-10-28 (#10220, relayed verbatim):** *"every lane writes
`WORKTREE-REPORT.md` before it exits: worktree + branch, files changed, each suite run with
pass/fail/skip counts, the commands used, and anything it could not do … name the file exactly
`WORKTREE-REPORT.md`, put it at the worktree root, and include the suite commands verbatim (the
verifier has no other way to tell 'ran 37 tests' from 'wrote 37')."*

The reason it is a rule and not advice: a lane's outcome used to live **only in its reply**. Two
measured lanes (#8933 stage 1, #10122) finished complete and green, ran past the 660-second
silence threshold, returned *nothing at all*, and were recovered only because a human guessed to
run `git status` inside `.worktrees/`. A file on disk survives a truncated reply; a message does
not.

```bash
uv run python tools/worktree_report.py init --issue <N>          # FIRST, before any test run
uv run python tools/worktree_report.py run --cmd '<the exact command you would type>'
uv run python tools/worktree_report.py note --not-done '<what you could not do, and why>'
uv run python tools/worktree_report.py check                     # 0 green · 3 red-but-valid · 1 invalid
```

- ⛔ **Never hand-write the report, and never assert a count.** The tool derives pass/fail/skip
  from the output it captured, and has no flag that could accept a number from you — that is the
  whole point of the artifact, and `check` re-parses the log to enforce it. A hand-written report
  fails `state-missing`.
- `init` is written BEFORE the first suite, so a lane that is killed mid-run still leaves its
  worktree, branch and file list behind — that is the recovery artifact, not the final summary.
- A **red** suite is recorded honestly and is valid evidence (`check` exits `3`, never `0`), so
  never drop a failing suite from the report to make it look green.
- Its files (`WORKTREE-REPORT.md`, `.worktree-report/`) are gitignored and never committed: they
  describe the working tree, not the product.

**Scope, so this is not duplicated:** this rule is the *producer*. The merge-path refusal to merge
a lane whose report is missing/empty/unevidenced is `agent-infra#2977` (`merge-one.sh`), which
calls `worktree_report.py check` rather than re-implementing the format.

### Testing

> Epic #1647 (P4): `pytest` now defaults to the DOCKER lane — a URI-less
> run fails unless `TORTOISE_TEST_CARVE_OUT=1` is set (the carve-out's 17
> embedded-only files).
>
> ⛔ **On a cell / any box where nothing serves `localhost:6379`, do NOT use the
> `docker://:falkordb@localhost:6379/…` URI below** — start the lane's own
> container and let the tool export all four seam variables:
>
> ```bash
> uv run python tools/test_lane.py run -- tests/ -v    # the correct invocation
> ```
>
> WHY (#10399, measured): a full suite started with the 6379 URI on a cell
> reports a wall of `E`s and no verdict, because the session-start gate refuses
> ONCE PER COLLECTED TEST — `Failed: no TORTOISE_DB_URI database could be reached
> at localhost:6379 …` (`tests/_embedded.py:955`). The count is therefore the size
> of the population, not a constant: `tests/` collects **41,842** tests at
> #10399's head, and a run that is KILLED mid-flight shows only as many as it
> reached (the batch's own log held **405** before its process died). Nothing
> listens on 6379 there: the services lanes publish on **ephemeral** ports
> (#6673) and a private lane on its own. A **URI-less** run fails the same way
> from the other side, verbatim:
> `Failed: default pytest requires TORTOISE_DB_URI (epic #1647 P4) …`
> (`tests/_embedded.py:771`). Neither is a diff regression — both are the suite
> refusing a target that does not exist, which is why `run` (not a hand-eval'd
> export) is the documented path.
>
> ⚠️ **A full-suite run needs a box that can carry it.** It cannot produce a
> verdict on an oversubscribed host: measured 2026-10-31 on a 15 GB / 8-core cell
> at load 15, the kernel **OOM-killed five `python` processes in 23 minutes**, and
> a killed run prints no count line at all (the log just ends — `run` names the
> target on stderr first, and reports a signal kill as `128+N`, so that case is
> now distinguishable from a test failure). Check `free -g` / `uptime` before
> starting a gating run; a run that dies at 80% proves nothing about `main`.

```bash
# Default — a private lane container, all four seam vars exported (#10399):
uv run python tools/test_lane.py run -- tests/ -v

# …or the raw form on a box that already serves the docker lane on 6379:
export TORTOISE_DB_URI='docker://:falkordb@localhost:6379/tortoise_test_matrix'
uv run pytest tests/ -v

# Embedded carve-out (the 17 embedded-only files; URI-less opt-in):
TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_embedded_lifecycle.py tests/test_guard.py -v

# Run specific test file (docker lane — only where 6379 really serves it)
TORTOISE_DB_URI='docker://:falkordb@localhost:6379/tortoise_test_matrix' uv run pytest tests/test_directional_impl_fix.py -v

# …on a cell, the same subset without that assumption:
uv run python tools/test_lane.py run -- tests/test_directional_impl_fix.py -v
```

> **Private lane instance (#5084) — use this when more than one lane is testing.**
> The docker lane above points *every* lane at ONE long-lived container. Test graphs are
> minted per run and reaped by a session-end sweep whose server-global pass is deferred
> while any peer session is live, so under fleet concurrency the shared instance
> accumulates leftovers: measured 2026-10-06 it had **restarted 213 times** (it was 46
> when #5084 was filed on 2026-09-24), and a single-file run showed graphs appearing from
> *other* lanes' sessions. `tools/test_lane.py` gives the lane its own throwaway container
> — for every test that takes its target from `TORTOISE_DB_URI`, the graphs land in a
> container this tool refuses to address from any other lane, so no lane's run leaves
> residue on another's target.
> The container is not self-cleaning: it lives until an explicit `down`.
> **Seam coverage (corrected twice: #10399 for the docker axis, then for the legacy
> axis):** the tool exports ALL FOUR variables a private lane must override for the
> docker AND legacy URI builders — `TORTOISE_DB_URI`,
> `TORTOISE_TEST_DOCKER_PORT`, `TORTOISE_TEST_DOCKER_PASSWORD=''` and
> `TORTOISE_TEST_LEGACY_PORT` — so the `tests/_live_utils.py` docker AND legacy
> URI builders are covered, not only the `TORTOISE_DB_URI` path. The legacy port
> was the one still missing: `_live_utils.legacy_port()` falls back to the
> historical literal `16379`, which nothing serves on a private lane, so a site that
> resolves the legacy port without first consulting `TORTOISE_DB_URI` hit it — where
> it dials directly it failed `Error 111 connecting to localhost:16379`, and where a
> module probe gates it (`FALKORDB_AVAILABLE`) it SKIPPED instead, which is the same
> defect in its silent form (measured 2026-11-12 on main at `e4703a286a`: the 5 direct
> dials in `tests/test_directional_impl.py` failed alone and inside shard `(d)`, and
> `5 passed` once the legacy port named the lane's container). The residual gap is
> narrower: a site that
> spells the shared URI as a **literal string**
> (`docker://:falkordb@localhost:6379/…`) cannot be reached by a seam, so it still
> addresses the shared instance until it is converted (#5084's remaining work).
>
> ```bash
> uv run python tools/test_lane.py run -- tests/ -q   # start + export + run, one step
> uv run python tools/test_lane.py status            # is it running; how many graphs
> uv run python tools/test_lane.py down              # remove it
> ```
>
> The `eval`-a-captured-export form still works where a shell wants the variables:
>
> ```bash
> uri="$(uv run python tools/test_lane.py uri)" || exit 1   # start; capture the export lines
> eval "$uri"                                              # two steps on purpose — see USAGE
> uv run pytest tests/ -q
> ```
>
> Isolation, **not** speed: the same single test measured 90.59 s privately vs 92.66 s on
> the shared container, so use the shared lane when that is what you are testing. The tool
> can only ever act on the container derived from the worktree you run it in — it has no
> `--name` or `--slug` override, so one lane cannot remove (or silently adopt) another
> lane's `fdb-lane-<slug>`.

### Documentation Filing

For topic-to-file routing, see `docs/00_index.md`. When in doubt, open `docs/00_index.md`.

<!-- tortoise:mcp-first:begin v1 -->
## Tortoise: reads go through the MCP

Reads go through the Tortoise MCP (`tortoise_*` tools). Never hand-roll HTTP to
`/v1/…` and never query the graph directly.

If the `tortoise_*` tools are absent, or the server reports not-loaded, that is a
**product defect**: stop, report it, and fix the MCP — do not silently work around
it. One command names the reason:

```bash
tortoise mcp-status
```
<!-- tortoise:mcp-first:end -->
