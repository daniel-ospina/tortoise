---
title: "The S1 composed prompt, measured — and the lexical overlap it contains"
type: evidence
domain: platform
doc_status: draft
created: 2026-12-01
updated: 2026-12-18
ownedBy: epistemic-team
aboutObjects: "#14936, S1_TMPL, memory_granularity, ontology packs"
aboutSubjects: tortoise-extractor
governingAgreement: "#14936"
---

# The S1 composed prompt, measured

> **Findings date:** 2026-12-01 · **Head:** `c83f59b67d1` · **Worktree:** `eval/14936-granularity`
>
> ⛔ **Claim status.** Everything in §1–§4 is **MEASURED prompt text** — reproduced by the command below,
> no model call, no cost. §5's diagnosis is **INFERENCE about model behaviour**, and §6 says what is not
> claimed. An earlier revision of this file over-claimed a "collision" as though the prompt contained a
> contradiction; **cycle-1 review refuted that** and the weaker, accurate formulation is used here.
>
> **Method — reproducible in one command:**
>
> ```bash
> uv run python -c "
> import re
> from tortoise.extractor_v2 import _granularity_text, S1_TMPL, build_master_list
> m = build_master_list(); gt = _granularity_text(m)
> r = S1_TMPL.replace('{memory_granularity}', gt)
> rn = re.sub(r'\s+', ' ', r)
> print('S1_TMPL', len(S1_TMPL), 'granularity', len(gt), 'rendered', len(r))
> for s in ['approval logistics','meeting logistics','INCIDENTAL process logistics',
>           'Apply these per domain','OPERATIONAL KNOWLEDGE','De-emphasize process']:
>     o = rn.find(s); print(f'{s:32s} {o:6d} {100*o/len(rn):5.1f}%')"
> ```
>
> ⛔ **TWO OF THE SIX OFFSETS ARE NOT MACHINE-INDEPENDENT — read this before quoting any of them.**
> `build_master_list()` renders the seven packs in `packs_dir.glob("*/manifest.yaml")` order, and
> `tortoise/value_extractor.py:341` records that order as *"intentionally NOT sorted"* and
> *"readdir-dependent"*. So the two **pack** offsets move with the checkout's directory order, while the
> totals, every offset from the core policy block onward, and every percentage derived from those depend on
> the pack block's **length** alone and are stable. Measured on 2026-12-07 at `9f15e84a74`:
>
> - this checkout — `approval logistics 931 13.7%` · `meeting logistics 672 9.9%`
> - an alphabetical-glob emulation of the same head — `approval logistics 574 8.4%` ·
>   `meeting logistics 2056 30.2%`
>
> Output **as the command actually prints it** on this checkout (2026-12-07), stable half first:
> `S1_TMPL 2699 granularity 4132 rendered 6811` · `INCIDENTAL process logistics 3505 51.6%` ·
> `Apply these per domain 4562 67.1%` · `OPERATIONAL KNOWLEDGE 5106 75.1%` ·
> `De-emphasize process 5658 83.2%` · `approval logistics 931 13.7%` · `meeting logistics 672 9.9%`.
>
> **Re-measured 2026-12-18 at `8376db48ae69` (`feat/10301-tm` head, the `#10301` S1 clause).** The
> same command at this head, **with** the clause and **without** it (the clause-deleted control —
> the clause string removed, its two separator newlines kept — to keep main's prompt drift separate
> from this clause; the actual pre-change `origin/main` template at `49a5779d2d27` is `S1_TMPL
> 2925`, rendered `7037`, with the same offsets below):
>
> - with the clause — `S1_TMPL 3187 granularity 4132 rendered 7299` · `UNTRUSTED DATA 295 4.0%` ·
>   `approval logistics 2070 28.4%` · `meeting logistics 1036 14.2%` ·
>   `INCIDENTAL process logistics 3766 51.7%` · `Apply these per domain 4823 66.2%` ·
>   `OPERATIONAL KNOWLEDGE 5367 73.7%` · `De-emphasize process 5919 81.2%`
> - the same head with the clause removed — `S1_TMPL 2927 granularity 4132 rendered 7039` ·
>   `INCIDENTAL process logistics 3505 49.9%` · `Apply these per domain 4562 64.9%` ·
>   `OPERATIONAL KNOWLEDGE 5106 72.7%` · `De-emphasize process 5658 80.5%`
>
> The clause is **260 characters / 262 UTF-8 bytes / 56 `cl100k` tokens** and moves the template by
> **+262 chars** (260-char clause + two separator newlines), so the whitespace-normalised offsets
> below shift by **+261**; the distances the §1 findings rest on are unchanged (`OPERATIONAL
> KNOWLEDGE` → `De-emphasize process` is 552 chars both ways, and the permission is still ~7.5
> points before the prohibition). The 2026-12-01 / 2026-12-07 figures above are kept as the dated
> record of that head; the offset **differences** are what the findings use.
>
> ⚠️ **Corrected twice, and the second correction is the more instructive.** An earlier revision recorded
> `576 / 1064 / 3500 / 4562 / 5113 / 5658` and `51.5 %` and called the mismatch *"a capture artefact"*; a
> later one replaced it with `574 / 1062` and concluded the render was *"identical … stable across the 726
> commits"*. Neither is right about the **pack pair**: those offsets are a property of the glob order, so
> *"not reproducible"* and *"reproduced, therefore stable across commits"* were both claims about one
> machine's readdir order. **The stable half reproduced every time** — the totals (2699 / 4132 / 6811) and
> the four offsets from the core policy block onward — and that is what the arrangement argument below
> actually rests on. No directional claim changes: the prohibition is still LAST at 83.2 %, the permission
> 8 points earlier at 75.1 %, and the pack block still sits in the first third of the render. What is
> withdrawn is the *number* "8.4–15.6 %": a span between two order-dependent points cannot be reproduced
> by a reader, by construction.
>
> **No test run applies** — this artifact records a deterministic prompt render, which either matches or
> does not. No model was called.

---

## 1. What is in the prompt, in the order the model receives it

The rendered S1 system prompt is 6,811 chars: `S1_TMPL` (2,699) with `{memory_granularity}` replaced by
`_granularity_text(master)` (4,132). **The injected policy block is larger than the template that holds the
rules it must be reconciled with.**

| rendered % | what is there | polarity |
|---|---|---|
| **first third** (order-dependent) | `{memory_granularity}` opens → the seven packs' durable/ephemeral prose; `agent-ops` carries *"Ephemeral: rule mechanics, **approval logistics**…"* and `product-strategy` *"…**meeting logistics**."* — the two offsets move with the pack glob order (see above) | policy |
| **51.6 %** | *"Only INCIDENTAL process **logistics** remain droppable: **ids, hashes, and ephemeral counters not central to a decision.**"* | core rule + **its own gloss** |
| **67.1 %** | *"**Apply these per domain. When a fact spans domains, keep it if ANY domain considers it durable.**"* | **dominance rule** |
| **69.8 %** | *"…or is it how the work was done this hour?"* | tie-break heuristic |
| **75.1 %** | `OPERATIONAL KNOWLEDGE (tertiary but DURABLE — do not drop it)` — *"how the org works"*, *"workflow rules"*, *"conventions that future sessions must know"* | **permission** |
| **83.2 %** | *"De-emphasize process — no commit hashes, no test counts, no PR numbers, no review findings, no tool calls, no build steps — unless they DIRECTLY change state or reveal durable belief."* | **prohibition — the LAST instruction** |

**Two facts about this arrangement, and both matter:**

1. **The last instruction is the prohibition (83.2 %)**, and the durable permission is 8 points earlier
   (75.1 %). The permission is labelled **"tertiary"** even while saying *"DURABLE — do not drop it"*.
   On the external evidence in the research brief (models are biased toward the end of the context; the
   middle is the worst-used position), **the arrangement favours the prohibition** — and the margin is
   eight points.
2. **There IS a dominance rule, at 67.1 %, and an earlier revision of this file missed it entirely.**
   It says a cross-domain fact is kept **if ANY domain considers it durable.** That is a genuine
   mitigant: `product-strategy` calling *meeting logistics* ephemeral does **not** override `venture`
   declaring *"who owns which action item and by when"* durable.

## 2. The prohibition's neighbour has a gloss that narrows it

Verbatim, from the core policy block (51.6 %):

```text
Only INCIDENTAL process logistics remain droppable: ids, hashes, and
ephemeral counters not central to a decision.
```

**The sentence defines "logistics" as ids, hashes and counters** — not as meetings, assignments or
approvals. So the earlier reading — *"the core rule establishes logistics = droppable, full stop"* — was an
**inference from the word, not from the sentence.** The sentence is also the tail of a carve-out whose
entire subject is that operational values are **DURABLE** (`STATE_VALUE_CARVE_OUT` →
`OPERATIONAL-VALUE CARVE-OUT`).

## 3. The permission's example set is 100 % coding artefacts

This part is unmitigated and it is the strongest measured finding. Verbatim, at 75.1 %:

```text
OPERATIONAL KNOWLEDGE (tertiary but DURABLE — do not drop it): cause-effect
lessons about how the environment behaves and how the org works, when they
would change future behavior: tool/process behaviors ("the bash tool kills
child processes when it returns", "setsid does not exist on macOS",
"pytest-timeout is not installed"), workflow rules ("issues without fractal
fields default to task-workflow-standard"), and conventions that future
sessions must know. These are durable beliefs, not process chatter — keep
the CAUSE-EFFECT, drop the episode.
```

Four examples: `bash` child processes, `setsid` on macOS, `pytest-timeout`, fractal fields on issues.
**Every one is a coding-session artefact.** The rule says *"how the org works"* is durable; **nothing in
the example set shows what that looks like in a business document** — where the same phrase means an
approval step, a hand-off, an escalation ladder, or a role's authority.

## 4. The packs declare no durable form for the coordination STEPS

All seven packs declare `ontology.memory_granularity`. **Five declare a durable fragment of the operating
model:**

| pack | durable fragment, verbatim |
|---|---|
| `dev` | *"the delivery flow shape (theme → epic → issue → PR → deployment)"* |
| `venture` | *"who owns which action item and by when"* |
| `portfolio` | *"when each position was last marked, by whom and as of which date"* |
| `product-strategy` | *"the productDelivery chain itself"* |
| `agent-ops` | *"the rule text, the situation that created it, and the reasoning"* |

**And four name coordination steps as ephemeral — all with the word "logistics":**

| pack | ephemeral, verbatim |
|---|---|
| `product-strategy` | *"ticket status, sprint mechanics, **meeting logistics**."* |
| `pm` (project-management) | *"card/board status, sprint burndown, **assignment logistics**, issue triage."* |
| `agent-ops` | *"rule mechanics, **approval logistics**, tool-specific workarounds."* |
| `venture` | *"**meeting logistics**, attendance, scheduling, pleasantries…"* |

(`marketing` is adjacent: *"publishing mechanics, **scheduling logistics**"*.) The shipped
`packs/_template/manifest.yaml` **teaches the same register in a commented-out example** — a comment, not a
declaration, but it is what the next pack author copies.

## 5. The honest diagnosis — a negative space, not a contradiction

**What the prompt does NOT contain:** an approval/hand-off **step list**, or a **role → responsibility
partition**, declared durable in any pack. The durable fragments name the **flow** and the **ownership**;
the coordination **steps** are named only as "logistics".

**⇒ The defect is a negative space, and the mechanism is a word overlap:** the only vocabulary the prompt
applies to meetings, assignments and approvals is *"logistics"* — a word the core rule also uses for ids,
hashes and counters — and **no example anywhere supplies a positive instance of a durable coordination
step.** The model is not being contradicted; it is being given no way to recognise the class.

Two consequences, and they point at different fixes:

- **The example set is the highest-leverage lever and it keys on nothing.** De-biasing the four coding
  examples so they span domains is core prompt text that varies by **neither** source type **nor** pack — so
  it cannot violate the source-keying prohibition, by construction. External evidence (research brief,
  Q2) calls example distribution the strongest known override of rule text.
- **The packs' wording is a content edit, gated on an owner ruling.** Naming the durable thing ("the
  approval step and who holds the authority") instead of counting it as *"approval logistics"* is
  **domain** policy — the permitted half of the carve-out — but Align §11 surface 2 gates it.

**What would falsify this diagnosis:** if the model, shown a business document with the current prompt,
already keeps approval steps and hand-offs, then the negative space is not binding and the loss lies
elsewhere (capacity, or the S2/S4 `ANTI_ROUTINE_EXCLUSION`). **That is the eval's first question.**

## 6. What is NOT claimed here

- **No model was called.** This is the prompt *as composed*, not the extraction *as performed*. Whether the
  model treats the coordination steps as droppable is **unmeasured**, and the external literature
  explicitly declines to predict it (constraint-type bias, silent resolution).
- **No contradiction is claimed.** The prompt is internally coherent, and the dominance rule at 67.1 %
  actively helps cross-domain facts survive.
- **No claim that the loss is total.** The Align doc's `_SOURCE_TRANSCRIPT_CAP = 8000` finding (only
  **9 of 50** documents carry a raw SOURCE TRANSCRIPT fallback in S2/S4) is not re-measured here; note the
  units differ — the cap binds on rendered **characters**, the median document is ≈5,211 **tokens**.
- **No claim that a prompt change closes the loss.** The field's safety net is the write-time gate, and a
  recorded owner correction says *"how much we remember is a storage question, not an extraction
  question."* A prompt fix reduces the rate; the gate is the durable fix.
