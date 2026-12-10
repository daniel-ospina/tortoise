---
title: "E1–E5 — which criterion has an EXECUTABLE proof (audit, #7949)"
type: evidence
domain: platform
doc_status: final
created: 2026-10-26
subjects.team: epistemic-team
aboutSubjects: Tortoise extractor v4
aboutObjects: "#7949, #9080, #9116, #9736, #9738, #9775, #5333, #8503, #9596, #7947, #5199"
---

# E1–E5 — which criterion is PROVEN by an executable test, and which is not

> ⛔ **ARCHIVAL — the `#7949`/`#9075` document-pin set this audit names was DELETED by `#15731`**
> (under the `#14948` ruling): `tests/test_7949_capstone_measure.py`,
> `tests/test_7949_capstone_verdict_check.py`, `tests/test_7949_e5_section10_writeback.py`,
> `tests/test_7949_e5_population_reconcile.py`, `tests/test_capstone_a_rows_10982.py`,
> `tests/test_capstone_preregistration_9075.py`, `tests/test_e1_e2_measurement.py` and
> `tools/capstone_preregistration_check.py`. **Every sentence below that says one of THOSE paths
> pins, enforces, refuses, reds, passes or runs something describes a check that NO LONGER RUNS.** ⚠️ **The
> audit's OTHER pins are LIVE and this banner does not touch them** — `tests/test_extractor_v2.py`,
> `tests/test_value_gate_4899.py`, `tests/test_graph_census_7949.py`,
> `tests/test_8501_capture_path_anchor.py` and `tests/eval/write_path/test_score_qualifiers.py` all
> exist and are CI-registered, so their rows are still real checks today.
> **This document records an AUDIT at `3fbca18ed`:** every "green" and "pinned by" below states
> what executed **at that head**. Where the pin is one of the deleted eight, the verdict stands and
> the coverage is gone — a change it would have caught now reds nothing. Where the pin survives,
> both stand.

**Question this file answers.** The scoreboard beside it
(`capstone-measured-9152448d.log` — re-measured 2026-11-02; the superseded `e0fc940b5`, `8a8bbcba2`, `6020cbd5f` stamps live in `#7949`'s comments)
says what was **measured**. This file answers a different, stricter question, which
the epic's closing rule actually needs:

> For each of E1–E5, is there a test that **executes the property end to end** —
> drives the production path, not a helper restating it — passes today, and **reds
> when the property is removed**?

A measurement recorded in prose is evidence. A criterion with no test behind it is a
claim nothing re-checks: it can rot silently, and the epic cannot be re-verified
without re-reading a comment. That distinction is the whole content of this file.

**Audited at `3fbca18ed`** (`origin/main` at the time of the audit). Every "green"
below was run at that head; every mutation named in the last column was **applied,
run, and reverted** (`git status` clean after each), so the discrimination claim is
measured rather than asserted.

---

## The table

`none` in column 2 means no test executes the property — not "the number is
unknown". The blockers are named with the artefact that has to move first.

⛔ **READ THIS BEFORE THE TABLE.** Every `green` below was run at `3fbca18ed`, the audit's own head,
and two of the pins the table names were **DELETED by `#15731`** with the `#7949`/`#9075` benchmark-
document pin suite: `tests/test_e1_e2_measurement.py` (E1's nearest pin, and the E2/E2a evidence
quotes) and `tests/test_7949_e5_section10_writeback.py` (the `ADDED HERE` write-back pin). Those rows
record what an executing test proved **at that head**; the verdicts they carry are unchanged, but the
pins themselves no longer run, so a change they would have caught now reds nothing. The other rows'
pins still exist and still run.

| item | end-to-end test at `3fbca18ed` | green / red | what it proves | mutation that reds it |
|---|---|---|---|---|
| **E1** volume falls | **none** — the mechanism does not exist. Nearest pin: `tests/test_e1_e2_measurement.py::test_the_shipped_arm_moves_the_share_by_exactly_zero` | green | the shipped S2.2 selection path moves the `^the <X>` share by **exactly 0.0** through the real pipeline. It pins the **absence** of E1's mechanism, which is why E1's MECHANISM is refuted while its ROW stays undecided — the row is REFUSED at n=1 per arm (`docs/evidence/9889/e1-e2-scores.json`), never "unmeasured" | ✔ measured: making `value_gate.mechanical_verdict` discard definite descriptions moves the share `0.600000 → 0.333333` and the pin reds |
| **E2** *mechanism* — the carve-out reaches the prompt | `tests/test_extractor_v2.py::TestMasterList::test_operational_value_carve_out_surfaces`; `tests/test_value_gate_4899.py::test_2453_decision_relevant_identifier_survives` | green | the operational/state value carve-out is rendered into the **real** S1 slot and the **real** S2/S4 master list (verbose *and* core-only), and the mechanical predicate cannot fire on a decision-relevant value. This is **not** a registered criterion — `E2a` is the survival count below — it is the mechanism the survival criterion depends on | ✔ measured: deleting the carve-out append in the verbose render reds it (`OPERATIONAL-VALUE CARVE-OUT` absent from the rendered master list) |
| **E2a** values *strictly survive* a capture (bar `>= 13 of 14`) | **none** — and the property does not hold: **8 of 14** value-bearing units strictly survive against `>= 13 of 14` (the `#9889` record, `docs/evidence/9889/e2a-value-units.json`; the earlier reading this audit carried — `#9775`'s 1/14 — is SUPERSEDED) | red | nothing. The loss is **upstream of the filter** — the same run's `docs/evidence/9889/e1-gate-drops.json` records `drops_total` **0**, so no value-gate selection removed them — i.e. an extraction/render loss, not a selection loss, `#9775`. ⚠️ The row is now MEASURED on its registered denominator rather than reported: that denominator is carried by `docs/evidence/9889/e2a-value-units.json`, and the injection falsifier reaching 14/14 over the same population is what shows the counter moves. The committed table still reads **BLOCKED** because a row moves only by RE-RUNNING the probe (`README.md:85`) — the re-run scores it **RED (8 of 14)** | — (no test can prove a property the pipeline does not have) |
| **E2b** the *fusion* control (bar `<= 0.05`) | **none** — no test executes it; the figure exists only as an artifact reading | not RED | the registered anti-gaming control: surviving planted units whose matched `Point` also matches another distinct surviving unit. The artifact figure is **1/114 = 0.008772** (`README.md:85`) — **a proxy, not the criterion**: `README.md:857-859` records that 1/114 is *"printed, and NOT used to green the row, because the artifact counts atomic Points, not surviving planted units"*, so it does **not** certify the registered denominator, and `README.md:90-94` states plainly that neither E1's nor E2's proxy may become the verdict. ⚠️ **E2b's own bar is MET** — 1/114 is ~5× inside `<= 0.05`, and the record's `e2b.below_floor` is `false`; what goes RED is the **composite E2 row**, and `e2.decided_by` says `E2a`. So the re-run score for the E2 row is **RED** on E2a's 8 of 14, NOT on this half | — (a criterion that must stay *low*; what it needs is an artifact on its registered denominator, not a proof) |
| **E3** every derivation carries its anchor | `tests/test_8501_capture_path_anchor.py::test_capture_anchors_every_extractedfrom_link`; `tests/test_graph_census_7949.py::test_the_session_source_to_event_reference_anchor_is_counted` | green | on a **real `capture_session`**: every `(Point)-[:extractedFrom]->` link records the version it was read from, and `references` anchored == total | ✔ measured: making the anchor never stamp a version reds it with the unanchored rows printed |
| **E3** `:Object` included | `tests/test_graph_census_7949.py::test_an_object_reached_only_by_aboutObject_has_no_derivation_link` | green (as a **reported gap**) | the capture's `:Object` carries **no derivation link at all** (`with_derivation_link == 0`), so E3's literal "every derived node" bar is unreachable **as registered** — an owner metric decision (`#9736`), not a defect a lane may repair | n/a — the pin exists so a change in this fact is noticed, not to green the row |
| **E4** planted operator edges wired + persisted | **none on the unpatched leg.** `tests/eval/write_path/test_write_path_operator_lane.py` monkeypatches `extract_session_v2` and says so in its own docstring | red (5 of 15) | nothing about the product: a patched extractor cannot say whether the extractor *forms* the operators | — (the criterion is not implemented; no proof is possible) |
| **E5** the falsifier is run on OUR corpus | `tests/eval/write_path/test_score_qualifiers.py::test_the_committed_score_artifact_regenerates_byte_identically` | green | a fresh run of the registered scorer over the committed arm receipts reproduces the committed score artefact **byte for byte** | (pre-existing; its own docstring names the mutation class — an edit to `MARKERS`, the 0.6 threshold or `classify()`) |
| **E5** …and **written back into §10** | **ADDED HERE** — `tests/test_7949_e5_section10_writeback.py::test_section10_publishes_the_numbers_the_registered_falsifier_produces` | green | §10's replicated-run table publishes exactly the figures a fresh falsifier run produces — the write-back half of E5's criterion, which nothing in the tree checked | ✔ measured ×8: `52.0%` → `53.0%` in §10 reds; deleting the replicated subsection reds (heading named); moving the scorer's claim threshold `0.6 → 0.9` reds (instrument drift with no write-back); swapping the arms table's `recall` / `precision` HEADER labels reds (the cells are read by position, so without this the table could publish the wrong figure green); swapping the SPLIT table's `raw loss` / `narrative loss` header labels reds (before the fix it left the decision input published inverted, GREEN); `holdout \| bound` `Δ +16.7 pp` → `+99.9 pp` reds (the figure §10 calls *past branch 1's trigger*); a `tuning` split row's rate or loss count moved reds; `Δloss +10.0 pp` → `+11.0 pp` reds while `+10 pp`, `+10.00 pp`, `+16.67 pp` and `0.0 pp` stay green (the Δ cells are parsed on the document's printed precision, not text-compared) |

### Why the E5 write-back was the one hole that could be closed now

E5 is the only criterion whose **property already holds** and whose **proof was
missing**. Its two halves were done by hand on 2026-10-18/19: the falsifier ran, and
§10 was edited to carry the result. The run half was pinned by a test. The
**write-back** half had no test at all — §10's table could be retyped, edited by one
digit, or deleted, and every gate in the repo stayed green while `#7949` and `#7947`
went on citing numbers the design document no longer recorded. That is exactly the
failure the epic's closing rule exists to catch, and it was unpinned.

One test, one behaviour. It re-runs the registered scorer (stdlib only, no DB, no
network, no model, ~2.4 s) and compares §10's published cells against what that run
produced: the two pooled arm rows (loss/absent/flattened, distortion, recall,
precision, claims emitted), both table HEADERS (the cells are compared by position,
so a relabelled column would otherwise publish the wrong figure green), all six rows
of the split table (n, both loss counts, the rates the document prints there, and Δ
— `holdout` /
`tuning` × `all qualifiers` / `bound` / `unbound`), and the holdout decision-input
row's Δprecision/Δrecall legs, which the registered rule also reads. It pins **no
prose**, not the split table's `other` column, and not the run-1 block, whose
receipts were never retained (`#9738`).

⚠️ **The Δprecision/Δrecall legs were unpinned in the first draft of this pin**, and
the gap is worth recording because it is this document's own failure mode: the pin
compared the holdout row up to Δloss and stopped, so `Δprecision +0.8` could be
retyped `+8.0` and stay **GREEN** — publishing a branch-1 FIRING the run does not
have, in the one cell §10's prose immediately below reads (*"the holdout's (+0.8) is
inside it"*, sc. the registered ±5 tolerance; `+8.0` is outside it). The registered
rule consumes all three legs (`tests/eval/write_path/score_qualifiers.py:760-761`
`evaluate_branches(hold["delta_loss_pp"], hold["delta_precision_pp"],
hold["delta_recall_pp"], …)`), so an unpinned leg was an unpinned verdict. Found by
the `#10108` review, measured both ways (`+8.0` and `Δrecall +9.0` now red); the cell
is pinned by `_DELTA_CELL`.

⚠️ **Three more gaps of the same shape were found by the two review rounds that
followed**, and each was measured before being closed — recorded because every one is
a *pin that stops one step short*, which is exactly what this file exists to name:

1. **The arms table's column HEADER was unpinned.** Every arm cell is compared by
   POSITION (`got[2]` is recall, `got[3]` is precision), so a header edit that swaps
   two labels publishes the wrong figure under the right number and stays GREEN —
   measured: swapping `recall` / `precision`, deleting the header row, and renaming
   `qualifier loss` → `distortion` all left the pin GREEN. Now pinned by
   `_ARM_HEADER` / `_header_cells`; measured red, naming the header it read.
2. **The holdout Δloss was a TEXT compare**, contradicting this pin's own doctrine one
   cell over: `got_holdout[4] == f"+{…:.1f} pp"` reds a re-publication that is
   numerically CORRECT in the document's own format (§10's `unbound` row already
   renders `0 pp`, not `0.0 pp`), and renders a negative Δ as `+-12.3 pp`, which can
   never match. Now parsed by `_pp`; measured: `+10 pp` and `+10.00 pp` are GREEN,
   `+11.0 pp` reds.
3. **The SPLIT table — the decision input's own table — was read only on its
   `all qualifiers` row, and its HEADER was unpinned.** Measured GREEN before the
   fix: swapping `raw loss` / `narrative loss` in the header (after which §10
   publishes the holdout decision input INVERTED — narrative `6 (60%)` vs raw
   `7 (70%)`, a Δ of −10 pp — next to its own unchanged `**+10.0 pp**` cell); and
   `holdout | bound`'s `**+16.7 pp**` → `**+99.9 pp**`, which is the one figure §10
   names as *"past branch 1's trigger"*, i.e. the single place the registered
   falsifier's trigger is crossed. Now pinned wholesale by `_SPLIT_HEADER` /
   `_split_table` / `_assert_split_table` — all six rows, every numeric cell — with
   a row-length check so a cell added or dropped cannot silently shift the columns.
   Measured after: each of those reds, while a correct re-rendering (`+16.67 pp` for
   `+16.7 pp`, `0.0 pp` for `0 pp`) stays GREEN. ⚠️ The FIRST version of that fix
   was weaker than its own claim, and the measurement that showed it is kept here
   because it is the same failure mode one level up: the rows were keyed in a dict,
   so a **duplicated** row collapsed onto its key and a corrupted row hid behind a
   correct twin (measured GREEN — and the same content graded RED with the rows in
   the other order, i.e. the verdict depended on merge order); a printed rate could
   be **deleted** and stay GREEN; and a second `| split |` table placed above the
   real one would be the only one read. All three are now pinned — physical row
   count, a unique-table assertion, and `_RATE_ROWS` for the four rows that print a
   rate today — and each is measured red, while a row written `||` (a valid empty
   final cell) and a rate ADDED to a row that prints none both stay GREEN.

---

## What this audit does NOT add, and why

* **No new instrument, probe, gate or fixture.** The tree already carries a
  measurement probe, a refusal probe, a verdict gate and their pins; a further
  counter would be machinery guarding machinery.
* **No edit to `tools/capstone_verdict_check.py`, the shipped log, or any frozen
  number.** A row moves by re-running the probe and deleting the file it replaces —
  never by editing a number. The new test is a *pin on the write-back*, not a
  verdict change.
* **One `docs/00_index.md` row — added in this PR, not "none".** The bundle carries
  one row PER ARTEFACT (the `#7949` / `#9080` gate/probes/logs row, the
  PRE-REGISTRATION row, and the E1+E2 row), cited **by title, never by line**: a line
  number ROTS. ⚠️ Corrected by the `#10108` review: the first draft of this bullet
  said those numbers *rotted* (`:140`/`:146`/`:147`/`:148` → `:141`/`:148`/`:149`/`:150`).
  Measured with `git show <ref>:docs/00_index.md` over every commit that touched the
  bundle's rows, they read `:141`/`:148`/`:149` at the pre-PR head `59cd1101` and
  `:141`/`:148`/`:149`/`:150` at the commit that wrote that sentence (`b65c79080`) —
  i.e. those four numbers were **wrong when written, not stale** at `b65c79080`. The
  rot claim is the same kind of unmeasured assertion this audit exists to catch, so it
  is recorded rather than deleted. ⚠️ Then it happened to this bullet's OWN numbers,
  which is why they are gone: at `b2027e46b` the draft's `:140` / `:146` / `:147` were
  the Objective-7 exit row, the hosted-prerequisites row and the read-path row, and
  the merge of `origin/main` in `75d9ef846` shifted every one of them (`+1` / `+2` /
  `+2`). A reader is therefore given **titles, never line numbers**: the three rows
  those numbers now land on belong to other epics (the `#7846` graph-key `RESTORE`
  row, the `#10183` AX-principles row and the `#7950` capstone-evidence row), so three
  of the four would have routed a reader into someone else's epic. And
  the README does not name this file — so "reachable through the bundle's rows" was
  false and a reader routing by the documented entry point could not reach it. (An
  earlier draft justified adding nothing by `_index_row`'s "exactly one" rule; that was
  wrong — `_index_row` (`tests/test_e1_e2_measurement.py:3218`) selects rows
  containing the literal cell `docs/evidence/7949-capstone/E1-E2.md`, so a second row
  cannot collide. Both the premise and the conclusion were wrong, caught by the
  `#10108` review.)
* **No E1/E2/E4 proof.** Their mechanisms are missing, not their pins (below).

---

## Why no row can be GREEN — the structural cap, re-verified here

`tools/capstone_verdict_check.py:192` declares `STEPS = ("S0", "S1", "S2.1", "S2.2",
"S2.3", "S3", "S5", "S6")`, and `_step_accounting` (`:788`) refuses a GREEN row whose
run left a REQUIRED step out: the rule is `missing = [s for s in required if s not in
observed]`, reported as `GREEN with steps not observed in the run: …`. (Those two inner
cites are deliberately NOT line numbers — #10215's own review rounds moved them twice
inside this one PR, once in the commit that had just re-pointed them.)

⚠️ **The two numbers above are not read by the bundle sweep — and, since the B4 cut,
not read by anything.** `tests/test_7949_capstone_measure.py`'s `_BUNDLE_CITE` matches
only the three sources this bundle prints numbers for (`sdk.py`, `edges.py`,
`extractor_v2.py`), so a `tools/*.py` cite and the bare `:N` continuations above are
invisible to it. They USED to be pinned by phrase, in
`test_the_bare_continuation_cites_name_what_they_say` — which required each number to sit
on the sentence that names it AND required the line it points at to carry the symbol
claimed there, so a renamed message could not leave the quote behind. ⛔ THAT PIN WAS CUT
(test-bureaucracy batch B4, 2026-11-23): no arm reads these two numbers now, so re-derive
them by hand against `tools/capstone_verdict_check.py` before you rely on them. Stated
here so "swept" is never read into a number nothing re-checks: a **new** `tools/*.py`
number in this document is unguarded until it earns a row there.

The only entry point the capstone may drive is `TortoiseSDK.capture_session`. Its
receipt folds the extractor's `stats` and `error_census` and nothing else —
`tortoise/sdk.py:22434` is the meta fold — while the extractor builds
`result["classify_later"]` (`tortoise/extractor_v2.py:16894`) and `result["vet"]`
(`tortoise/extractor_v2.py:16904`) on the extractor's OWN return.

⛔ **`#9116`'s seam has since LANDED, and this paragraph is the pre-seam state
it was written in.** The fold no longer forwards `stats` alone — it calls
`_capture_stats_with_step_witness`, which copies each stage's own counts onto
`stats["step_witness"]` (a sub-key of the `stats` key the receipt already
carried, so no new receipt key and no SDK/MCP verb). S2.2 and S2.3 are
therefore REACHABLE through the capstone's own entry point at this head; what is
still true is that they were **absent on the SUPERSEDED `e0fc940b5` run** — the
6-of-8 count is that run's record, never this bundle's. The scored log this
bundle ships is `capstone-measured-9152448d.log` (stamped `9152448d7`,
re-measured 2026-11-02), and it reports `steps_observed` = **all eight** with
`steps_unobserved` empty and `run.status = COMPLETED`; S2.3's own witness is
non-empty — `enabled: true`, `s2 = {"adjudication_calls": 1,
"adjudication_tail": 7, "assigned_knn": 0, "assigned_llm": 7, …}`, session
`wp06_quarry_rollout` — which is this bundle's own definition of witnessed.

⇒ **A table measured BEFORE the seam reports 6 of 8 steps observed** and no row
the already-scored log contains can be certified GREEN, whatever the underlying
numbers do — that is a limit of the measurement's stamp, not of the verdicts.
The seam does not by itself move a row: a row moves only by RE-RUNNING
`probes/capstone_measure.py` at a post-seam head, which is what makes those two
rows **witnessable**. Both moved: on the committed re-run
(`capstone-measured-9152448d.log`, `9152448d7`) S2.2 reports a non-empty `s2`,
and so does S2.3. S2.3 would not have HAD to move — since `#10215` restated
V5/G5 as **all eight accounted**, an idle classify pass is ACCOUNTED from the
receipt's own facts (flag ON, no activity, no fail-open marker, a positive
candidate count) instead of being required to appear in `steps_observed` — and every run this
probe produces SINCE `#10215` landed writes that accounting into its own log
(`run.steps_required` / `run.steps_conditional`, read from the SAME frozen record G5 reads),
because a restatement the scoring probe does not emit leaves V5 refusing its rows for the
step, which is `#10215`'s own symptom. ⚠️ The log committed in THIS bundle predates the emitter
(generated `2026-11-02T12:16:06Z`; `#10215` landed `8bc2fbed1a` at 12:22:19Z), so its run block
carries `steps_observed` / `steps_unobserved` only — all eight observed, which V5 accepts either
way — and NOT the conditional split. ⇒ **That re-run is not pending: it is the
scored log this bundle ships.** The epic's closing rule therefore no longer
waits on one — what makes it unsatisfiable at this head is each row's OWN
blocker, in the table below.

---

## Honest closure verdict

**`#7949` is not closeable, and nothing this lane can land changes that.** Ranked by
what would have to move:

| to make this row closable | what has to land first | state (the audit is at `3fbca18ed`; every row re-read at `6986dcd4d`, 2026-10-27 EXCEPT the three this lane touched on 2026-11-02 — the `#9116` row re-read at this PR's head, and E4 (`#8503` CLOSED → `#9596` OPEN) and E5 (`#9738` CLOSED → `#5087` OPEN) re-attributed against `blocker-states.json`, `checked_at` `2026-11-02T14:22:24Z`) |
|---|---|---|
| **every row** (GREEN is unreachable) | `#9116`'s seam has **LANDED** (this PR): `stats["step_witness"]` carries `vet` / `classify_later` (and the other six) on the capture receipt, so S2.2/S2.3 are now observable through the capstone's own entry point. The **post-seam re-run has LANDED too** — `capstone-measured-9152448d.log` (`9152448d7`) observes **all eight** steps with `steps_unobserved` empty and reaches `COMPLETED`, so the step count is no longer what holds this row. `#10215` then restated V5/G5 as **all eight ACCOUNTED** (seven observed + the one step the frozen pre-registration declares conditional, witnessed idle or observed), so even an idle classify pass would not refuse the run: it is accounted from the receipt's own facts, by BOTH probes on every run since `8bc2fbed1a` (`capstone_measure.py` emits `run.steps_required` / `run.steps_conditional` from the same frozen record G5 reads; the log shipped here predates that emitter, so it states the split by `steps_observed` alone). What holds the row is the rows' own blockers, below | `#9116` **LANDED** (this PR); `#10215` **LANDED** (the step set: seven unconditional + S2.3 conditional, recorded in the pre-registration) |
| E1 | `#5333` — **its design half is no longer pending; it was DECIDED on 2026-10-26** (`EXTRACTOR-V4-ARCHITECTURE.md:869`, commit `6986dcd4d`, PR `#10069`): a pass may **add**, may execute an authorised `MERGE`, and after COMMIT may not remove a committed row except through **the journaled `restatus` fold where no visible successor exists, or the D7 `ObjectSuperseded` arm where one does** (`ONLY` is scoped to the successorless case and never denies the D7 arm); a physical delete is **foreclosed to every pass**; the journaled `restatus` fold — the only permitted form of removal-from-recall where no visible successor exists — is **deferred until recall cost is measured** and writes nothing until a relocation pass is authorised, while the D7 `ObjectSuperseded` arm is **permitted now** where a visible successor exists (that is pre-existing supersession, not the deferred relocation). The same paragraph records the measurement that settles this row's shape: **"E1's share is moved by no non-destructive mechanism"** (the shipped gate drops 0 of 34 `^the <X>`; `value_gate`'s own docstring says a definite description is *"left to the arbiter, and is reported, not dropped"*). So the ruling did not hand E1 a mechanism — it foreclosed the one that would move the number. What stays open in `#5333` is **task 1, the owner's authorisation to ever RUN a relocation**, and even that buys only a deferred fold, never a delete | `#5333` **OPEN** (design half **decided**) |
| E2 | `#10360` — the **render half is fixed** (PR `#10382` on `#9775`: every render path carries the carve-out, the compact one included, pinned by `tests/test_v4_declared_mechanisms.py::test_every_render_path_carries_the_carve_out_the_guarantee_requires` and `::test_the_dispatcher_prompts_carry_the_carve_out_once_and_compactly`), so what remains is the OTHER half: nothing in the write path *enforces* retention (`#10360`), and the surviving-value loss (`6 of 14` lost on the `#9889` record) is upstream of the filter, so the row needs the extraction loss fixed, not the gate | `#9775` render half **fixed** (PR `#10382`) / `#10360` **OPEN** |
| E3 | `#9736` — the denominator as registered on 2026-10-21 counted `:Object` mention links, which carry no anchor **by design** (owner option A, `#5199`). **AMENDED 2026-11-01:** `PRE-REGISTRATION.md` §10.1 re-registers the class set to `Point`+`Event`+`Document` (re-derived `148/383 = 0.38642`, still RED; no threshold moved) as the reopen — following `#5199`, not choosing over it — and the probe derives the same set from `_DERIVATION_REFERENCES_LABELS`. ⛔ BOTH §10.1 figures (`148/433` as registered, `148/383` under the amendment) are computed on the **SUPERSEDED** run's census and are stated as the RECORD's arithmetic, not this bundle's scoreboard: the scored run shipped here (`capstone-measured-9152448d.log`) reads E3 **`157/397 = 0.395466`** over **354** `:Point` nodes (150 anchored), and its own row note carries that composition — the two must not be quoted as one number. The residual (188 of 338 `Point`s can never carry the link) stays this issue's attribution. **§7 item 8 (2026-11-03):** a registered class the run measured **zero** nodes of can no longer satisfy `= 1.000` — the probe derives the empty legs from its own census and the row cannot PASS (FAIL, or REFUSED below the node floor) with the leg named, because `:Document` is a retired label (remapped onto `:Source`) and its `0/0` leg could otherwise only ever pass. Measured false green it closes: the pre-fix probe, given those totals from a census with `Document` and `Event` at zero nodes and `Point` 30/30 anchored, reported `outcome=PASS` (GREEN, `1.000000`). On the scored run shipped here the empty leg is REAL — `capstone-measured-9152448d.log` carries `e3 label=Document nodes=0` — so a POST-2026-11-03 run of the same graph would disclose it beside its `157/397` shortfall. ⚠️ **The committed log predates this rule**: `capstone-measured-9152448d.log` (2026-11-02) carries no `unmeasured_legs` line and its E3 row has no empty-leg clause — the disclosure is a property of a later run, not of that artifact. Its row stays **RED** either way: no softening, no new red. Choosing `Document` vs `Source`-as-document, and whether the document anchor belongs in the denominator at all, stays this issue's owner-gated ruling | **OPEN — owner-gated** |
| E4 | the planted edges are not formed: 5 of 15 wired-and-persisted on the frozen corpus (`#8503`'s own criterion reports 5/14 with `wp02` excluded as the pre-registered exclusion, `#9873`; the frozen denominator is **15** and every receipt reads `planted=15` — the remaining misses are content-level as well as connect-level), and the receipt's retrievability rate is still unmeasured (`#9596`) | `#8503` CLOSED / `#9596` **OPEN** |
| E5 | the epic's own wording is **met** (falsifier run + written back; both halves now test-pinned). The **pre-registered** outcome floor is not: raw recovery 0.4800 against a `>= 0.80` bar, on an n of 25 that must be reconciled with the record's 29 marker sentences — `#5087` carries that reconciliation (`#9738`, which this row cited until 2026-11-02, CLOSED that morning on its own §10 *record* correction, which is not a measurement of this number). Reporting that as GREEN is the one thing this bundle exists to refuse | `#5087` **OPEN** (`#9738` closed 2026-11-02 on its own §10 record correction, which is NOT a measurement of this number) |

### One measured correction to the scoreboard's E4 row — applied to the row, not edited into the shipped log

Until 2026-11-02 the E4 row cited `tests/eval/write_path/receipts/w2b-operator-2026-10-19.json`
(`edge_correct` **2** of 15), whose own `corpus_hash` is `sha256:943a99ec…` — **not**
the frozen pin. **Three** later receipts landed with `#9873` (`2cba48d3c`) on the **frozen**
corpus (`sha256:dd7e8520…cb035dc`, re-derived from this tree and matched against
`preregistration.json`), and all three agree — and a FOURTH, added by `#11237`, agrees too.
That fourth one is now the artifact `select_e4_receipt` returns, because it filters to the
frozen corpus and takes the newest by `(date, run_id)`:

| receipt | date | planted | `edge_correct` | corpus |
|---|---|---|---|---|
| `w2b-operator-2026-10-24-8503-preleg.json` | 2026-10-24T05:46:51Z | 15 | **5** | frozen pin |
| `w2b-operator-2026-10-24-8503-a.json` | 2026-10-24T06:03:47Z | 15 | **5** | frozen pin |
| `w2b-operator-2026-10-24-8503-b.json` | 2026-10-24T06:10:47Z | 15 | **5** | frozen pin |
| `w2b-relations-2026-11-08-11237.json` (added by `#11237` — the **SELECTED** artifact since 2026-11-08) | 2026-11-08T09:56:01Z | 15 | **5** | frozen pin |
| `w2b-operator-2026-10-19.json` (cited by the row until 2026-11-02) | 2026-10-19T01:39:26Z | 15 | 2 | `943a99ec…` |

The figure does not depend on which frozen receipt is read. ⚠️ The `#11237` receipt is
named here rather than left implicit because WHICH on-pin receipt is read is exactly what
`select_e4_receipt` decides, and a row whose evidence file changes without the docs saying
so is the class that selector exists to end (`#9873`).

E4 is therefore **5 of 15**, not 2 of 15, and the fresher figure is measured on the
pre-registered corpus. The verdict does not move — the bar is 15 of 15 — and the
number is **not** edited into the shipped log: a row moves by re-running the probe
and removing the file it replaces. This note is the correction that rule permits.

⛔ **APPLIED 2026-11-02 — the defect is closed mechanically, not by this paragraph.**
`probes/capstone_measure.py::select_e4_receipt` now selects E4's receipt by the receipt's OWN
`corpus_hash`: the newest match on the frozen pin wins, no match REFUSES (naming the pin and every
candidate scanned) rather than falling back to "the newest file", and an absent pin refuses. The
row's `evidence` follows that selection instead of a filename constant, so the row can no longer
cite an artifact it was not measured from — which is what let this note exist while the row
published `2/15`. Pinned by `tests/test_7949_capstone_measure.py`
(`test_the_e4_row_reads_a_receipt_on_the_frozen_pin_and_not_the_old_constant`,
`test_main_builds_the_e4_row_from_the_selector_and_never_from_the_constant`,
`test_a_row_with_no_evidence_path_is_refused_not_defaulted_to_the_constant`).

---

## Reproduce

```bash
# ⛔ #15731 DELETED `tests/test_7949_e5_section10_writeback.py` with the `#7949`/`#9075`
# benchmark-document pin suite, so the command this block used to carry (the §10 write-back
# proof and the three mutants behind its red) no longer exists and has been REMOVED rather
# than left to die with an unexplained "file not found". Consequence: §10's replicated-run
# table is now ungraded — a retyped digit in it reds nothing. The measurements it compared
# are unchanged and still cited above; nothing here re-derives them.

# the pre-existing proofs cited above — ⛔ `tests/test_e1_e2_measurement.py` was deleted by
# the same change, so its leg (`test_the_shipped_arm_moves_the_share_by_exactly_zero`) is
# gone from this command too; what remains are the proofs that still exist at this head:
TORTOISE_TEST_CARVE_OUT=1 \
uv run pytest tests/test_extractor_v2.py::TestMasterList::test_operational_value_carve_out_surfaces \
              tests/test_8501_capture_path_anchor.py \
              tests/test_graph_census_7949.py \
              tests/eval/write_path/test_score_qualifiers.py -q -p no:cacheprovider
```

Measured on two heads, because the new pin does not exist on the first: at
`3fbca18ed` (the pre-PR baseline) the four pre-existing capstone/measurement files
(`tests/test_7949_capstone_verdict_check.py`, `tests/test_7949_capstone_measure.py`,
`tests/test_e1_e2_measurement.py`, `tests/eval/write_path/test_score_qualifiers.py`)
→ **308 passed** in 575 s; the new file, run in this PR's worktree at a head that
carries it → **1 passed** in 2.4 s (the harness calls the test body directly, since
`pytest` is not installed in that worktree — `git cat-file -e
3fbca18ed:tests/test_7949_e5_section10_writeback.py` fails, the file is *added* by
this PR, so the pin's own run cannot be attributed to that head).
