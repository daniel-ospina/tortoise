# S2 prompt audit — 38,590 chars, 5,972 words

> ⛔ **A RECORDED SNAPSHOT, not the current render.** The audited prompt predates changes that each alter it —
> #15642 (three new relations, the `qualifier` field, `core:outcome`) and #14964 (document kinds out of the claim menu:

> `dev:runbook` and `dev:architectureDoc` are still listed in this snapshot). It has moved again since (#14936's graded
> mitigation ladder, then the #15642 relation-narrowing sentence), so a "today's render" character count is a moving
> target and is deliberately **not** re-pinned here — re-measure it rather than trusting a number in this file (#15666
> review). What did NOT move: MASTER LIST 1,512 → 1,683 and pack kinds 47 → 45. ⛔ The per-region sizes below (EVENTS,
> carve-out) DID move with those last two edits — both regions are edited by them — so **every figure in this file is a
> figure of the audited render, not of today's prompt**. The table below is deliberately left as measured — it is the
> audit of *that* render, and `learnings.md` §6 quotes these figures. For a current render, write a new dated file and
> restate the figures there rather than overwriting this one.


## Share per region (largest first)

| region | chars | share |
|---|---|---|
| `EVENTS` | 29,381 | 76.1% |
| `CARVE-OUT — USER-PERSONAL-STATE VALUES ARE NOT MECHANICS TOKENS` | 7,255 | 18.8% |
| `MASTER LIST` | 1,512 | 3.9% |
| `TASK` | 288 | 0.7% |
| `POINTS` | 89 | 0.2% |
| `(preamble)` | 60 | 0.2% |

## How many kinds are offered, and at what cost

- pack kinds: **47**
- core point kinds: **1** (statement)
- object/subject/event/chains groups: 17 / 5 / 7 / 6

## Words appearing 25+ times (repetition that may be compressible)

`the`×363, `and`×62, `not`×61, `that`×54, `point`×47, `claim`×43, `value`×41, `event`×36, `core`×36, `never`×36, `content`×33, `with`×31, `str`×31, `when`×29, `kind`×28, `are`×27, `for`×27, `emit`×27, `decision`×25

## Read this with

The question this prompt asks in ONE call: find entities, find events, find points,
assign each a kind from the list above, attach subject/object/event slots, write a
verbatim quote per point, decide lifecycle, and emit a fixed JSON contract. The kind
experiment (#14936, `kind_menu_experiment.py`) measured that asking ONLY the kind
question scores 9/17 while this bundled prompt scores 0/11 on the same rows — so the
audit question is not only 'is it long' but 'how many tasks are in it'.
