---
title: "State questions in `tortoise_search_knowledge` — which wordings reach the ended population"
type: reference
domain: epistemic
doc_status: live
created: 2026-12-08
issue: 15521
ownedBy: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: tortoise, how-to-use-tortoise
---

# State questions — which wordings route, and which do not

> **What this file is.** The how-to half of `tortoise_search_knowledge`'s guidance,
> moved OFF the tool description (#15521) so it costs a caller nothing until it is
> needed. The description now carries only the selection facts and points here; the
> shipped `how-to-use-tortoise` skill links to this page.
>
> **Not a second copy.** The block below is `state_intent.ROUTING_NOTE`, served
> verbatim; `tests/test_14033_state_cue_gap.py` parses it against the real detector
> (`detect_state_question`) and asserts this page publishes that exact text. If the
> two disagree, the test reds — edit the constant, then re-run the page derivation
> rather than hand-editing here.

⛔ WHICH STATE QUESTIONS ROUTE, so you can predict it (#14033). An ENDING question
is answered from the ended records only when the ending word IS the question's own
PREDICATE — not one merely near a wh-word, nor one that only MODIFIES a noun. The four rows below are the common spellings; the same rule also
routes an unqualified `which <records> were <ending word>` question (e.g. `which
claims were withdrawn`) when the records are named by ONE plain lowercase ASCII
word, optionally behind one of 9 fixed determiners (`our` `the` `all` `your` `their`
`its` `my` `these` `those`), or `of` and one, and nothing else — so
`which all-hands meetings were cancelled` and `which café plans were archived`
keep the relevance read. And it has to be a PLAIN question: a call carrying a retrieval
knob at a value other than its default (`min_confidence`, `threshold`, `order_by`,
`relationship_filter`, `traversal_path`) keeps the read it
asked for — un-routed and un-reported, and so does `include_retracted=True`
— a DEPRECATED spelling of `scope='all'` that still forwards as `include_terminal`.
A `scope=` other than the default likewise keeps the read you asked for, and
NAMING the default (`scope='current'`) stops the ended route — the word is a
CHOICE, not a no-op, and the schema advertises it as the `default`, so a client that
materialises that default holds a live-only read — unless it ALSO sets
`include_retracted=True`, whose `all` read above wins. The read's
other knobs (`fusion_*`, `time_aware`, …) are SDK-only: naming one here is
REFUSED, as are `ended_scope=` and `include_terminal=`, which are parameters of the
SDK's own read.

  ROUTES — rows from the ended population (in `mode='hybrid'`), each carrying how it ended:
    `has anything we relied on been withdrawn`
    `what ended`
    `is the onboarding flow retired?`
    `list what we retired`

  DOES NOT ROUTE — you get relevance rows, and only the rows differ:
    `what has ended recently`  (trailing adverb; ask `what ended`)
    `which of our withdrawn claims affected pricing`
        (the ending word MODIFIES `claims`; ask `which claims were withdrawn`)

⛔ SO A STATE QUESTION THAT DOES NOT ROUTE BEHAVES EXACTLY LIKE A NORMAL
SEARCH. No second attempt, no fallback: the matched rows may be empty or unrelated
 — an EMPTY ANSWER HERE IS NOT EVIDENCE THAT NOTHING HAS ENDED. ⛔ A PARAMETER DOES FORCE IT, in `mode='hybrid'`: `scope='history'` ENUMERATES the ended records
(omit `query` and any ranking knob, and use `entity_type='point'|'object'|'subject'`), and `scope='all'` searches both populations. ⛔ A ROUTED READ IS NOT ANNOUNCED IN THE
ROWS either — the ROWS carry no such label; the reply may also carry the one-line `scope` NOTICE
that the `scope` help describes. It is NOT reported on every surface: the report rides the
HOSTED `GET /v1/search` response body — a SELF-HOST `/v1/search` runs the
same ended read and answers with the rows alone, unreported — and the SDK's
caller-owned state-question sink (a private keyword argument, so it is reachable
from the SDK and not from this tool). The
report's keys, exactly: `{routed, population, cue}` on every payload — `cue` is the
wording that was SEEN and selected the population: the matched question on a
ROUTED read AND on a `reason: family` decline (a shape did fire there, so the
question is what selected the population), and the ending word only on a
`reason: shape` decline (where none applied, and it may be one that only
MODIFIES a noun), so its presence is NOT proof that the route fired — plus
`{shape}` on a routed read (the shape that fired), or `{reason, hint}` on a declined one
(`reason` is a closed token: `shape` when no shape applied, `family` when a shape
fired but the requested entity_type or `kind` filter has no arm for that
population; `hint` is the
remedy). Branch on `routed`, never on the presence of `shape`. So: this MCP tool cannot
report the distinction, the hosted route can.
