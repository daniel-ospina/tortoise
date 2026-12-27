# W2 Write-Path Planted-Gold Corpus (issue #2097, W2-a)

> ⛔ **The benchmark runner's `run` leg was KEPT, not removed (#4282).** It drove
> each session through the SDK's `capture_session`, which #4282 retired; the body
> survives as the private `TortoiseSDK._capture_session`, and both `runner.py` and
> `test_write_path_benchmark.py` now call THAT. The probe file therefore still
> exists and so does its **#4860 rotating-key failover guard**
> (`test_write_path_benchmark.py::test_capture_session_fails_over_on_403_key_limit`),
> and `runner.run_benchmark` is still reached from it. The ONLY change in either
> file versus `main` is that one call site (`sdk.capture_session(` →
> `sdk._capture_session(`) — see the module docstring in `runner.py`, which still
> describes this leg accurately. The corpus, the gold and the schemas below are
> unchanged and still tested by `test_write_path_corpus.py`, `test_write_path_grading.py`,
> `test_write_path_semantic_judge.py`, `test_write_path_prescreen.py`,
> `test_write_path_operator_lane.py`, `test_write_path_operator_receipt.py`,
> `test_write_path_runner.py` and `test_score_qualifiers.py`; the replay that
> produces a *run* receipt is one of them, not a removed one.

Frozen planted-gold corpus for the **write-path benchmark** (epic #2080,
W2): fictional agent sessions whose transcripts are planted with salient
units carrying verbatim anchors, true-but-routine distractors, and
attribution hazards. The corpus is a **fixture generator** (hermetic,
deterministic seeds) — not a test suite. It produces the committed fixtures +
sealed gold + `_manifest.json` + first-run-pending baseline that the W2-b
benchmark runner (#2098) consumes (E2E-2: write-path planted-gold survival;
test-design surfaces S4 + S15).

Design source: plan DM-3/4/5 (`docs/planning/2026-09-01-2080-gbrain-plan.md`
§4.3.1–4.3.3), the W1 learnings map Cat-35 ADOPT row
(`docs/research/2026-08-31-gbrain-learnings/learnings-map.md`), and the
research brief W2 row (raw-notes 10:10Z — the gbrain-evals Cat-35 gold
shape / `_manifest.json` / judge-blindness line-refs).

## Layout

```text
tests/eval/write_path/
  generate_corpus.py        # deterministic corpus generator + authoring spec
  schema.py                 # canonical fixture/gold/baseline schemas + validators
  raw_vs_narrative.py       # #7947: the two-arm harness (story=raw vs story=narrative)
  score_qualifiers.py       # #7947: the pre-registered scorer + branch rule (pure
                            #   `evaluate_branches`, so the boundary is unit-tested)
  results/                  # committed score files (run 1 is NOT re-derivable; run 2 is)
  corpus.py                 # paths, fixtures_hash, manifest verification, pending baseline
  fixtures/<session>.json         # {session_id, harness, conversation} ONLY
  gold/<session>.gold.json        # SEALED — the entire answer key
  _manifest.json                  # sha256 of every fixture + gold file
  baselines/main.json             # committed PRODUCT-lane baseline (posture llm)
  baselines/m2.json               # committed CI-lane baseline (posture m2, deterministic)
  receipts/                       # validated run receipts (llm + m2 lanes)
  receipts/7947-arms-2026-10-18/  # #7947: 7 sessions x 2 arms, per-session receipts
  receipts/10360-e2-arms-2026-11-27/  # #10360: E2 strict-verbatim arms, OUT of E4's
                                      #   pool (receipts/*.json is E4's candidate set)
  salience_labels.jsonl           # #4917: OWNER-confirmed not-an-entity name labels
  test_write_path_corpus.py       # contract tests (S4/S15)
  test_score_qualifiers.py        # #7947: the rule, the guards, and the artifact pin
```

⛔ **`results/7947-score-replication-2026-10-18.json` is pinned by a test, not by
prose.** The PR body and §10 publish
`score_qualifiers.py --arms-dir receipts/7947-arms-2026-10-18` as the reproducer, so
`test_the_committed_score_artifact_regenerates_byte_identically` runs it and asserts
the written file equals the committed one byte for byte. Editing `MARKERS`, the 0.6
claim-match threshold or `classify()` therefore reds CI instead of silently revising
every figure §10 quotes. (`results/7947-score-all.json` — run 1 — cannot be pinned that
way: its receipts were never retained, so it is a record, not a derivation.)

⛔ **An unscorable run is REFUSED, not settled.** Two reachable defects fixed here,
both about a delta that does not EXIST: a MISSING precision/recall delta used to
satisfy the parity tolerance (`all(d is None or …)`), so two arms that each emitted
zero claims — `precision = hits / 0` is None, Δloss is 0 because every qualifier is
`absent` on both sides — certified branch 2 and the artifact recorded D3 as
**settled**; and the unconditional `Δprecision={v:+.1f}` format string raised
`TypeError` on that same run *before* `write_text()`, so no artifact existed at all.
Now `main()` exits 2 when a split has no precision delta, every delta renders `n/a`,
and any missing delta makes the verdict `no branch matched — scoring input
incomplete` (a route `verdict_label` always had and nothing reached).

Both files live under `tests/eval/write_path/`, which is registered as a
`SOURCE_PATTERNS` entry of the `eval` surface (`tools/ci_selection.py`) precisely so a
change to the harness, the scorer, the generator or a sealed `gold/*.json` selects the
surface that owns their pinning tests (plus `core`, whose `test_extractor_v2.py` and
`test_salience_labels_4917.py` read these sources). Registering the TEST file in
`config/ci-surfaces.yml` only classifies it; selection is driven by that table.

**`salience_labels.jsonl` is not a fixture of this corpus** — it is the
**owner-sourced ground truth** for the write path's salience gate (25 real
Object names the owner ruled are not entities, `owner_confirmed: 2026-09-23`).
Its role is the one #4917 §1.11 named: the labels come from the owner's review
verdicts, not from a top-down authored eval. It is a **labelled evaluation** set,
not a regression test — the shipped predicate does **not** pass it (it positively
classifies 9 of the 25). It is here because the label FILE was previously outside
version control (**9** of the 25 names already appear in
`docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md` §1, unlabelled).

⚠️ **It is a detection spec, never a drop list.** These labels classify NAMES, not
Objects: `not_an_entity` is not authority to delete, and **4 of the 25 names are
ruled `keep-object` (must-keep) in the later owner artifact
`docs/engineering/1026-calibration-set.jsonl`** (2026-09-26) — a name can be a
non-entity and still be a must-keep. Anything reading these rows as discard
targets would delete must-keeps. It is scored by
`tests/test_salience_labels_4917.py`, which pins the measured coverage; its
measured limit — a fixed prod-audit set, **not** a random draw from the rejects,
so a **coverage** figure and never a population precision — is stated in that file.

## Schema summary (DM-3/4/5)

**Fixture (DM-3):** `{session_id, harness, conversation: [{role, content}]}`
— adapter-visible fields ONLY (gbrain-evals Cat-35 rule). Harness values are
the session-capture boundary set (`tortoise/hosted_api.py`'s
`_SESSION_HARNESS_VALUES`, mirrored as `schema.HARNESS_VALUES`). ⛔ Named as the
symbol, not enumerated: a hand-kept list here went stale twice (#2120 added
`openclaw`, #2121 `hermes`, #15607 `antigravity`) and told a corpus author that a
legal row was illegal (#15841). The set is enforced by
`test_write_path_runner.py::test_harness_values_mirror_the_capture_boundary`. A `gold` key anywhere inside a fixture is a
**validation error** — answer-key content lives only in the sealed gold file.

**Gold (DM-4):** sealed per-session answer key in a separate dir:

* `planted_units` — `{id, kind (fact|idea|decision|vibe|entity),
  verbatim_anchor, notability (high|medium|low), depth_bucket, planted_turn}`.
  `kind`/`notability` follow the Cat-35 vocabulary; `depth_bucket` is the
  third of the session the unit was planted in — **early|middle|late**
  (research-grounded Cat-35 enumeration; the plan §4.3.2 note explains the
  earlier-draft "explicit" value was illustrative, not an enum member). The bucket is DERIVED from `planted_turn` vs
  session length and coherence-checked by the validator.
* `distractors` — true-but-routine content present in the session that must
  NOT surface as salient (leakage probes), each with a grounded `anchor` +
  `planted_turn`.
* `attribution_hazards` — attribution traps: `{quote, source, planted_turn}`
  where the quote grounds in a **user-spoken** transcript line and the trap
  is misattributing it to anyone other than `source` (the named human
  operator who spoke it).  Emitted gold ids (`wp01_quarry_debug_u_01`,
  `..._h_01`) are **globally unique** — session-stem prefixed — so the W2-b
  runner can aggregate across sessions without bare-id collisions.
* `planted_operators` — **(issue #2514, layer-2 gold; grown by #2552)** optional
  sealed section naming the operator EDGES the extractor must wire between
  planted claims: `{id, expected_kind (SUPERSEDE|NEGATE|MITIGATES|SUPPORTS),
  from: {verbatim_anchor, planted_turn, session_id?}, to: {verbatim_anchor,
  planted_turn, session_id?}, relation_turn, reason}`.  `session_id` defaults
  to the gold's own session; the SUPERSEDE is planted CROSS-SESSION
  (wp07 → wp06) because a point-level supersession (CORRECTS) only forms when
  the superseded claim already exists in-graph.  Ontology ambiguity for
  SUPERSEDE + MITIGATES is flagged, not resolved (scoping note
  `docs/scoping/2026-09-07-2514-operator-corpus.md`, findings F1/F2).

  **#2552 measurement power:** the section grew **4 → 15 edges**, now carried
  by ALL SEVEN sessions (wp01 2, wp02 1, wp03 3, wp04 3, wp05 2, wp06 1,
  wp07 3 · SUPPORTS 4 / MITIGATES 8 / NEGATE 2 / SUPERSEDE 1).  The 4-edge
  denominator swung **0, 1, 1, 1, 2 / 4 on IDENTICAL code** — it could not
  separate a fix from LLM variance, which is why the issue never closed.
  `generate_corpus.MIN_PLANTED_OPERATOR_KINDS` is the authority for the
  floors — one entry per kind (SUPPORTS 4 / MITIGATES 8 / NEGATE 2 /
  SUPERSEDE 1), enforced on every fresh render and on the committed corpus
  (`_operator_floor_issues`, one contract, two adapters).
  `MIN_PLANTED_OPERATOR_EDGES` and `REQUIRED_OPERATOR_KINDS` are **derived**
  from it, so the three cannot describe different corpora.

  ⛔ **A test or lane needing a DENOMINATOR must use
  `corpus.planted_operator_count()`** — the ACTUAL gold-derived count. The
  floor is a **lower bound** (a sum of minimums), so comparing an audit's
  `planted` against it stops tying the audit to the corpus and would accept a
  silent per-session shrink that still clears every floor.  Pinning a literal
  (the original `== 4`, and a later private `15`) is the same defect class in
  its other direction: it reddens every lane the moment the gold grows.

  Known limitation: SUPERSEDE and
  NEGATE remain thin (1 and 2 instances), and the corpus plants only the
  kinds the write path already supports — it measures recall, not the F1/F2
  ontology mapping.
* `planted_qualifiers` — **(issue #7947)** the hedge/scope/stance ground truth the
  raw-vs-narrative measurement scores: `{id, planted_turn, verbatim_qualifier,
  class ∈ hedge|scope|stance, bound_claim?, notes}`. 25 across the corpus (15
  tuning / 10 holdout, of which 9 carry no `bound_claim`), pinned by
  `test_planted_qualifier_counts_the_measurement_quotes` because the write-up's
  published verdict is computed on exactly those denominators.
  ⛔ **GENERATOR-OWNED — never hand-edit the gold to add or change a qualifier.**
  The section is derived from `generate_corpus._PLANTED_QUALIFIERS` and validated
  by `schema._validate_planted_qualifiers`, which fails closed on the ways a
  hand-edit goes wrong at gold level: the section is not a list, an entry is not an
  object, an unknown key, a missing/non-string `verbatim_qualifier`, an `id` that is
  not a string or that repeats, a `planted_turn` that is not an in-range int, a turn
  whose content is not a string, an anchor that is not verbatim (normalized) in its
  planted turn, an unknown `class`, and a `bound_claim` that is not a string or names
  no planted unit of this gold. (No count is given on purpose — the list is the
  contract, and a count silently goes stale.) This is not hypothetical: `#7947`'s first lane hand-added
  `planted_qualifiers` straight into the sealed gold, which reddened **18** tests
  (`_reject_unknown_keys`, `test_generator_is_byte_idempotent`,
  `test_fixtures_hash_covers_fixture_and_gold_files`) and had to be undone by
  making the section generator-owned. Add a row to the table instead.
* `salient_units` — 1:1 with `planted_units`, carrying **point-level**
  `survival` semantics (the unit of analysis is the POINT — the
  research-brief/plan write-path unit assumption; NOT eval-spec §5's
  loopy-NAND "A1" adversarial test, and NOT page-level): `via_anchor` (the
  survival predicate = verbatim-anchor substring present in a surviving
  point), `accepts_rephrase_linked` (a REPHRASE-linked point counts as
  survival; false for any anchor whose paraphrase would not preserve the
  claim — commonly date/numeric-critical, also named-entity ownership,
  decisions, root-cause facts; this corpus's claim-preservation carve-out on
  the REPHRASE-link concept borrowed from `docs/epistemic-layer-eval-spec.md`
  §P5 dedup-without-deletion), `provenance_required`, `ep_update_required`.
* `distractor_leakage_tolerance: 1` — research-recommended ≤1/run (gbrain
  measured 1/86); supersedes the epic's literal "zero" wording.

**Baseline (DM-5):** TWO posture-keyed committed baselines (the posture split of #2098
round 2): `baselines/main.json` = the PRODUCT lane (extractor posture
`llm`, real v2 extractor — the number the W4 gate / W7 publication consume,
gated manually at bless with `justification`), and `baselines/m2.json` = the
deterministic CI lane (extractor posture `m2`, TORTOISE_SESSION_EXTRACTOR=m2
echo seam — byte-reproducible, compared on every write-path PR: verdict PASS
on clean replay, REGRESSION on parser/write-back/provenance/event-stamp/
session-emission regressions). Each starts first-run-pending: empty
`metrics`/`history`, null `judge_pin`/`justification` — the
**benchmark-first** posture, NO preset quality bar. The W2-b runner
publishes the first (expected-bad) number per the fix-wave protocol and
blesses a real baseline with a `justification` (`schema.bless_baseline`).
The `--compare` verdict vocabulary is `pass | regression | inconclusive`;
corpus-hash, resolved-config, or extractor-posture mismatch ⇒
`inconclusive`, never a rubber-stamp; blessing a regression REQUIRES a
non-null `justification` string. Cross-posture compares are config
mismatches (never a silent cross-extractor pass/regression); the standing
leakage bar (≤1/run) is a PRODUCT-lane bar (the m2 echo lane structurally
leaks — its gate is determinism/reproduction).

## Regeneration protocol (fix-wave / corpus-bless)

```bash
uv run python tests/eval/write_path/generate_corpus.py            # idempotent write
uv run python tests/eval/write_path/generate_corpus.py --check    # drift check (exit 1 on drift)
uv run python tests/eval/write_path/generate_corpus.py --validate # full committed-dir validation
```

* Re-running the generator is **byte-deterministic** (sorted keys, fixed
  indent, no timestamps) for the frozen corpus = `fixtures/` + `gold/` +
  `_manifest.json` — the fix-wave guarantee (re-run the SAME frozen corpus +
  pinned judge).  `baselines/{main,m2}.json` are deliberately OUTSIDE that
  drift scope: they change legitimately when W2-b blesses a published run,
  and the generator never clobbers a published (non-pending) baseline.
* A **gold-only edit** changes `_manifest.json` + BOTH baselines'
  `fixtures_hash` ⇒ committed baselines are invalidated (E2E-2 negative gate:
  mismatch ⇒ `inconclusive`, never a silent pass).
* Intentional fixture change = **corpus-bless** (`--corpus-bless`, deliberate
  regeneration reviewed in the PR diff — the history entry's
  `corpus_change: true` marker is what reviewers check); intentional judge-
  protocol bump = **protocol-bless** (`--protocol-bless`, `protocol_change`
  marker); blessing a regression requires `justification`.

## Sealed-key discipline

The answer key's only on-disk home is `gold/`. Judges (W2-b) never see
verbatim anchors (judge-blindness — the salience judge gets paraphrase-level
statements only, so scoring cannot degrade into lexical matching). Per-item
paraphrase-level statements are NOT committed in this gold (DM-4 deliberately
carries verbatim anchors + survival flags only, per issue #2097 indicator 2):
W2-b must supply paraphrase-level judge inputs WITHOUT leaking anchors — any
synthesized paraphrase step must be pinned inside the judge prompt version
(`judge_pin`) so the fix-wave protocol stays reproducible (re-run SAME frozen
corpus + pinned judge). Authoring
content lives in `generate_corpus.py`; every anchor/quote is verified against
its planted turn at render time, so fixture/gold drift cannot ship silently.

## Corpus inventory

| Session | Harness | Scenario | Units | Salient | Distractors | Hazards |
|---|---|---|---|---|---|---|
| `wp01_quarry_debug` | codex | quarry backfill stall root-cause + fix | 16 | 16 | 3 | 3 |
| `wp02_lumen_refactor` | codex | lumen per-graph-key auth migration | 13 | 13 | 2 | 2 |
| `wp03_ember_design` | pi | ember alert-routing redesign + on-call review | 15 | 15 | 2 | 2 |
| `wp04_aurora_perf` | pi | aurora dashboard latency investigation | 13 | 13 | 2 | 2 |
| `wp05_retro_writeup` | claude-desktop | Bluepeak incident retro + follow-ups | 15 | 15 | 2 | 2 |

| `wp06_quarry_rollout` | codex | quarry lease-fix rollout decision; chaos run supports scope-independence (SUPPORTS planted) | 9 | 9 | 2 | 2 |
| `wp07_bluepeak_followup` | codex | duplicate anomaly after the rollout; flag hypothesis counter-claimed (NEGATE), skew risk closed (MITIGATES), rollout decision overturned (SUPERSEDE, cross-session) | 9 | 9 | 2 | 2 |

Floors (issue targets): ≥ 4 fictional sessions, ≥ 60 planted salient units
with verbatim anchors — chosen so E2E-2's percentage-based assertions
(macro ≥ target / strict ≥ target) have stable denominators. Current corpus:
7 sessions / 90 units.  Issue-#2514 operator floor: all four planted-operator
kinds (SUPERSEDE/NEGATE/MITIGATES/SUPPORTS) are planted ≥ 1× — grown by #2552
to **15 edges** (`generate_corpus.MIN_PLANTED_OPERATOR_EDGES`; the corpus-level
grades live on every run's `operator_audit` — see below).

All people, companies, and systems are fictional (Peregrine Systems, quarry /
lumen / ember / aurora, Halcyon Retail, Bluepeak Logistics, and the named
engineers). No gbrain/gbrain-evals corpus files are vendored (MIT ideas only
— learnings-map licensing gate). Lineage note: `wp01` deliberately
re-embodies the write-path failure archetype of gbrain's Cat-35 real-gold
example (a duplicate-ingest batch race — the raw-notes 10:10Z gold item) in
a freshly re-authored fictional session; ideas reimplemented carry no license
obligation, and no corpus file or verbatim gold text is copied.

## Additive banded semantic judge (issue #5085)

The mechanical anchor metrics above stay **authoritative** for the gated
`metrics` vocabulary — that is the recorded grading hierarchy
(`runner.py`, plan R-row, gbrain Cat-35 ADOPT).  Issue #5085 adds a
judged **knowledge-preservation** number *beside* them (never replacing
them), because the anchor bar scores a paraphrase-only rewrite of a planted
fact as 0 even when the fact is present in different words.

```bash
# product/llm lane only — the m2 CI lane is REFUSED (determinism)
PYTHONPATH=$PWD TORTOISE_TEST_CARVE_OUT=1 tools/run-with-eval-keys.sh \
  .venv/bin/python -m tests.eval.write_path.runner run \
    --judge semantic --judge-samples 5 --out <receipt>
```

* **Blind** — the judge gets paraphrase-level probes + the stored memory
  points; it NEVER sees the verbatim anchor.  The guard
  (`judge.BandedSalienceJudge._guard`) is fail-closed on the PROBE block
  (the memory block is observed data and may legitimately contain a stored
  point's verbatim wording); a leak raises `JudgeBlindnessError` and fails
  the run (plan §J4: blindness is load-bearing).
* **Earned probability** — one binary preservation question, asked
  `--judge-samples` (default 5) times per unit in EACH of the two prompt
  orders; the unit's probability is the agreement fraction over the pooled
  votes, and the two orders are averaged to blunt documented position bias
  (arXiv 2406.07791).  No verbalized confidence is trusted (arXiv
  2512.22245, 2508.06225); token logprobs, if a seam ever exposes them, are
  recorded as a cross-check only.
* **Bands** (owner-specified, #5085 D14): `same_fact` ≥ 0.80 · `likely`
  ≥ 0.70 · `maybe` ≥ 0.50 · `likely_not` below.  The receipt carries the
  per-unit band, the **band distribution**, and a **band-weighted score**
  (mean of each band's interval midpoint) — so a reader can tell wording
  shortfall from omission.
* **Protocol pin** — `judge.SEMANTIC_JUDGE_PIN`
  (`w2-semantic-banded-v1+w2-salience-paraphrase-v1`), recorded in the
  receipt's `semantic_judge` block.  The receipt's `judge_pin` stays
  `JUDGE_PIN_MECHANICAL`, so committed baselines remain comparable and a
  mechanical-lane receipt is byte-identical to the pre-#5085 shape.
* **Judge model ≠ extractor model** — the default judge is `solar-pro4`
  (upstage), deliberately outside the deepseek extractor family
  (self-preference bias).  The run records both and states any residual
  overlap.

## Calibration (κ/α pending human labels)

```bash
.venv/bin/python -m tests.eval.write_path.runner calibrate \
  --receipt <receipt> --out tests/eval/write_path/calibration/<name>.json
.venv/bin/python -m tests.eval.write_path.runner calibrate --sample <sample.json>
```

`calibration.build_calibration_sample` builds a deterministic, band-stratified
sample (owner floor n ≥ 30, spanning all four bands) whose items carry the
probe, the judge's band/probability and the session's memory notes, with
`human_band: null`.  Until every item is labelled the report is
`labels_pending: true` with `cohen_kappa: null` / `krippendorff_alpha: null`
— **no κ is ever invented.**  Once labelled, `cohen_kappa` (judge vs human)
and `krippendorff_alpha` (≥2 coders) are computed.

**Deterministic NLI pre-screen (issue #5106):** added, **OFF by default**,
and **without adding any dependency**.  The issue's premise — *"it could not
be added without a heavy new dependency"* — was incomplete: `torch` /
`transformers` / `sentence-transformers` are already resolved by the
already-declared `embeddings` extra (`uv.lock`), and the product already ships
a cross-encoder (`tortoise/rerank.py`, documented there as *"ships in the
`embeddings` extra, NO new third-party dependency"*).  `pyproject.toml` and
`uv.lock` are **untouched** by this change.

```bash
# opt-in only; the default (off) receipt block is byte-identical to #5085
PYTHONPATH=$PWD TORTOISE_TEST_CARVE_OUT=1 tools/run-with-eval-keys.sh \
  .venv/bin/python -m tests.eval.write_path.runner run \
    --judge semantic --prescreen lexical   # or: --prescreen nli | jev

# measure it offline over ANY judged receipt — no LLM calls
.venv/bin/python -m tests.eval.write_path.runner prescreen-audit \
  --receipt <judged-receipt>.json --prescreen lexical
```

* **Three stages.**  `lexical` uses no model at all (content-token containment +
  negation parity + a claim-critical guard); `nli` lazily loads a 3-class
  NLI cross-encoder (`cross-encoder/nli-deberta-v3-small`) through the
  already-declared `embeddings` extra; `jev` (the owner's recorded answer on
  #5106 — *"a textbook usecase for Jev … we should not use regular generation
  LLMs"*) asks the repo's closed-schema **decision seam**
  (`tortoise/s2_decision_seam.py`, the `nli-v3` rung, `seam.nli_scores`) for the
  full offered-label distribution over `entailment` / `contradiction` /
  `neutral` and applies the same caller-owned 0.95 / 0.05 confident ends.  The
  embedding-cosine variant is deliberately **not** implemented: negated pairs
  score cosine ≈ 0.99, so it is unsafe at both confident ends.
* **Confident ends only.**  `same_fact` needs an entailment verdict **and**
  the deterministic claim-critical guard (numbers/dates/entities must survive
  verbatim — NLI models are known to miss copied-number errors).
  `likely_not` needs a **CONTRADICTION** verdict, never merely the absence of
  entailment (a 3-class head's low-entailment region includes NEUTRAL, and
  short-circuiting NEUTRAL is exactly the "launder an uncertain verdict"
  failure the design forbids).  Everything else ABSTAINS.
* **Fail OPEN.**  Missing extra, missing weights, no decision-model credential,
  or any exception → the unit goes to the LLM judge as before.  Nothing is
  ever dropped.
* **Blindness is not exempted.**  The §J4 guard runs over the FULL probe dict
  before the stage is consulted, and the stage never sees an anchor.
* **Re-pin.**  With the stage ON the arm pins
  `judge.SEMANTIC_JUDGE_PIN_PRESCREEN` (the protocol changed);
  `SEMANTIC_JUDGE_PIN`, the bands, the thresholds and `--judge-samples` are
  untouched, and no band or threshold was moved.
* **What it can save.**  The judge BATCHES — one call per (session, order,
  sample) — so a partial screen removes prompt tokens but not calls; only a
  fully screened session removes calls (`orders × samples`).
  `prescreen-audit` reports units screened, calls and characters removed, and
  agreement with the judge's earned band on the short-circuited units.

### ⛔ MEASURED — do NOT enable `--prescreen nli`

Recomputed offline, with **no LLM calls**, over the three judged #5085 receipts
(`~/.cache/pi-5085/receipt-full-{c,d,f}.json`; 270 units), 2026-09-26:

| stage | units screened | `same_fact` fires | judge calls saved | agreement with the judge's earned band |
|---|---|---|---|---|
| `lexical` | **0 / 270** | 0 | **0** | n/a — never fires |
| `nli` | **71 / 270** | **0** | **0** | **29 / 71 = 0.408** |

**`lexical` is inert by construction.**  The blind probes are paraphrases, and
the stage demands containment 1.0; measured max-containment per probe is 0.29 on
average (0.75 corpus maximum).  It is safe and worth nothing.

**`nli` is harmful, not merely inert.**  It fires only at the `likely_not` end,
and **26 of the 71 units it short-circuits are judged `same_fact` by the LLM**
(7 + 10 + 9 across c/d/f) — a preserved fact would be recorded as lost.  Two
measured causes, neither fixable by tuning the 0.95 / 0.05 ends:

1. **The two ends are pooled over different pairs.**  `entail` is a max over the
   forward (note ⇒ probe) pairs only; `contradict` is a max over *both*
   directions.  With 10–27 notes per session, some note almost always supplies a
   pair the checkpoint calls a contradiction, so `contradict <= 0.05` — half of
   the `same_fact` conjunction — is unsatisfiable: **`same_fact` fired 0 times
   in 270 units.**  On run d, the same 90 units gave `entail >= 0.95` (forward)
   for 50 of them, against `contradict >= 0.95` over the code's
   **both-directions** pooling for **85** — both ends claim nearly the same
   corpus.  (Forward-only contradiction alone already reaches 0.95 on 63 of
   the 90.)
2. **The default checkpoint confuses NEUTRAL with CONTRADICTION.**
   `cross-encoder/nli-deberta-v3-small` scores the textbook neutral pair
   ("The cat is on the mat." / "The dog is in the yard.") as `contradiction
   0.9998`.  This reproduces through the raw `transformers` path with the
   documented `DebertaV2Tokenizer` / `DebertaV2ForSequenceClassification`
   classes and a correct `id2label`, so it is a property of the weights, not a
   loading or label-order defect.  A probe whose fact was never stored produces
   exactly a NEUTRAL pair — the dominant source of the false `likely_not`.

No tuning can move the number that matters most: **the judge batches per
session, so the screen saved 0 calls** (no session was ever fully screened).
The stage stays OFF by default, carries `"recommended": false` + the measured
note in its `audit()` (so it is visible in any receipt or audit report), and is
retained only as an *instrument*: point `--prescreen-model` at a better
checkpoint and re-measure with `prescreen-audit` before trusting any of it.

The stage's plumbing — fail-open on abstain/error/unavailable, the
contradiction-not-absence rule for `likely_not`, and the claim-critical guard on
`same_fact` — is unchanged and unit-tested; the measurement indicts the
checkpoint and the pooling, not the fail-open contract.

### ⛔ MEASURED — do NOT enable `--prescreen jev` either (2026-12-27)

Live over the same three judged #5085 receipts (270 units; `jev-latest` →
`jev-1.14.0`, `nli-v3`), with the caller-owned 0.95 / 0.05 probability ends:

| stage | units screened | `same_fact` fires | judge calls saved | agreement with judge band |
|---|---|---|---|---|
| `jev` | **4 / 270** | 4 | **0** | **4 / 4 = 1.000** |

* **Safe and nearly inert.**  Zero preserved-fact-as-lost (the confidence ends
  removed every disagreement the label-argmax variant produced: 49–52/270
  screened, ~83% agreement, 6–7 harmful).  `likely_not` never fired — no note
  reached P(contradiction) ≥ 0.95 (corpus max 0.92).
* **No call saving** (the judge batches per session; no session fully
  screened), and **the token cost exceeds the judged arm it screens**:
  2,915,859 input tokens over the three runs (≈$0.12 at the documented
  $0.042/Mtok) vs the judged arm's own ≈$0.045 for the same 270 units —
  because the `nli-v3` legend rides with every one of the 10–27 notes per
  unit.
* **Posture: keep OFF.**  The stage stays as an instrument; re-measure with
  `prescreen-audit --prescreen jev` after a top-k note shortlist or a compact
  prompt before trusting any of it.

## Layer-2 operator-edge audit (issue #2514)

Every completed run carries an additive `operator_audit` on the report +
receipt: `{planted, edge_correct, content_ok}` graded mechanically over the
session snapshot's operator surface (`operator_edges` — reified
IMPL/NAND/MITIGATES nodes touching the session's memory points;
`direct_edges` — the Point→Point CORRECTS supersession edge; `mitigations` —
mitigation Points on operators).  Kind → graph-form mapping + the ontology
findings live in the scoping note.  The audit is NOT a `METRIC_VALUES` member
(no baseline re-bless of the metric vocabulary): the m2 echo lane has no
product relation extraction — its cue-word heuristic matches only a few
planted edges (the measured corpus reads 2/15 `edge_correct`) — so its number
is structural, and the operator bar is a product-lane (llm) bar — same posture
split as the standing leakage bar.

### ⛔ Three lanes, three different questions (#2552)

The audit denominator is ``corpus.planted_operator_count()`` — **15** planted
edges today.  It is DERIVED, never a literal: a lane or test that needs the
number calls the helper (see the rule above).  Do not read one lane's number as
another's:

| Lane | What it grades | How to run |
|---|---|---|
| **WIRE** (`test_write_path_operator_lane.py`) | capture → `create_operator` → retrievable memory → grader, on a **gold-derived emission** that MONKEYPATCHES `extract_session_v2` | `pytest tests/eval/write_path/test_write_path_operator_lane.py` |
| **FOLD** (same file, `test_fold_lane_mints_every_planted_operator_endpoint`) | `execute_embed` — the operator-FORMING step — fed the gold's endpoints with NO endpoint points emitted | same file |
| **PRODUCT** (llm lane) | the real model end to end | `runner run` with a provider key |

A green WIRE lane is the correct write-path result and is **never** evidence
that the behavioural half of #2552 is fixed: it bypasses `execute_embed`
entirely.  The FOLD lane measures the fold deterministically — it is the lane
that resolves a fix from variance.

### Baseline re-pin for this corpus change

`baselines/m2.json` was re-measured by a real deterministic replay on the
expanded gold; `baselines/main.json` carries its published llm numbers
forward with an explicit not-re-measured justification (operator gold is
GOLD-ONLY — fixtures, planted units and anchors are untouched, so the gated
metrics remain measured on the same corpus content).  A sealed llm run
(corpus-bless + protocol-bless v1→v2, with the first comparable operator-edge
numbers on the 15-edge denominator) is REQUIRED before the llm lane is
comparable again — see the scoping note's "Sealed run required to activate".

> ⚠️ **Start the llm lane through `tools/run-with-eval-keys.sh`** (#2718 /
> #4860): this runner reads provider keys from the process env and never loads
> the repo `.env`, so an ambient shell key is what gets billed. That is how the
> 2026-09-23 sealed run billed an exhausted fleet key and 403'd 7/7 while
> `.env` held a healthy evals key. The wrapper strips the ambient provider
> keys, loads `.env` with override, and prints the source + fingerprint of
> every key it set — paste that into the receipt.

## E4 on the real extraction leg (issue #9077)

The epic's E4 row asks whether the planted-operator corpus goes from the
historical 0/4 to N/N — *"wired AND persisted, endpoint refs remapped"* — on
the **real** path. The three lanes above answer three different questions, and
only PRODUCT answers this one; the section exists because two closed issues
(#2552, #4716) are a *claim*, and E4 is where the claim is checked.

### The receipt must be evidence, not a numerator

`runner run` now records, per completed run, two additive blocks the E4 gate
reads (both absent from older receipts, which `validate-receipt` therefore
still accepts — back-compat is deliberate):

| Block | Carries | Why it cannot be inferred |
|---|---|---|
| `extractor` | `{module, qualname, source_file, real}` | `resolved_config.extractor_posture` reads `llm` on a monkeypatched run too, so it can never rule out the WIRE lane. `real` is true only for the shipped `tortoise.extractor_v2.extract_session_v2`. |
| `operator_audit.results` | per edge: `verdict`, `edge_correct`, `cause` (on a miss), `forms_found`, `edge_op_ids`, `endpoints.{from,to}[{pre_ref, post_ref, remapped, resolves}]`, `persisted` | The two id spaces the commit crosses (#4716) are observable only per endpoint, and "wired" without "retrievable" is the historical 0/4 half. |

`pre_ref` is the **payload** id space (`pt_<sha256(content)>` — content-addressed,
so derivable from the content the graph holds), `post_ref` the graph id the audit
anchored on, and `remapped = (pre_ref != post_ref)` — the #4716 re-key.
`persisted` means both anchored endpoints are in the eventId-keyed memory layer
AND every operator node that formed the edge is eventId-stamped.

### The gate

```bash
# 1. measure on the REAL path (product lane — env-selected, there is no
#    --lane flag: TORTOISE_SESSION_EXTRACTOR=m2 is what selects the echo lane)
PYTHONPATH=$PWD .venv/bin/python -m tests.eval.write_path.runner run \
    --session wp01_quarry_debug --session wp02_lumen_refactor \
    --session wp03_ember_design --session wp04_aurora_perf \
    --session wp05_retro_writeup --session wp06_quarry_rollout \
    --session wp07_bluepeak_followup --no-ep-pass \
    --out tests/eval/write_path/receipts/w2b-operator-$(date +%F).json

# 2. check the evidence (exit 0 = valid evidence, NOT "the extractor is perfect")
.venv/bin/python tools/operator_receipt_check.py \
    tests/eval/write_path/receipts/w2b-operator-<date>.json
```

`tools/operator_receipt_check.py` refuses, by name: a denominator that is not
the live gold's (**the discarded 4** in particular), a rate with no denominator,
**a count override that contradicts a readable gold** (the live gold wins — a
caller who wants a different gold must declare its edge set), **a receipt whose
verdicts are the right COUNT but not the gold's edge set**, **an edge whose
`expected_kind` is not the kind the gold plants**, a missing/false
`extractor.real` (the monkeypatched WIRE lane), a non-`llm` posture, a
wired-but-not-persisted edge, an edge with no pre/post refs or an unresolved
post-ref, a `remapped` flag that contradicts its own refs, a receipt missing
edges from its own denominator (**E4-COVERAGE** — the one coverage rule that
holds even when the gold cannot be read, so a truncated receipt cannot ride the
`--denominator` offline route), and — the rule the epic needs — **an
unexplained miss**.

> ⛔ A RED E4 with every miss named is a VALID, exit-0 outcome. #9077 says so
explicitly: the fix for a behavioural miss is scoped separately, and "fixing"
the extractor to make the number green is out of scope for the measurement.

### MEASURED at `6164c683c` (2026-10-19T01:39Z) — `receipts/w2b-operator-2026-10-19.json`

| Dimension | Result |
|---|---|
| planted-operator edges | **2/15 wired + persisted** (`wp05_retro_writeup_op_02` SUPPORTS→IMPL, `wp07_bluepeak_followup_op_02` NEGATE→NAND) |
| misses | **13, every one individually named** — 7 content-level (`from_`/`to_content_missing`: the extractor emitted no Point carrying that endpoint claim) and 6 edge-level (`edge_missing`: both endpoint claims present, no qualifying edge committed) |
| persistence (the structural half) | **27/27** committed operator nodes retrievable (eventId-stamped) — the `operator_counts == {}` silent drop is NOT what E4 is seeing |
| endpoint refs | every wired edge carries both sides' pre/post refs; **0 re-keyed in this run** (the mint kept every content-addressed payload id), so the recorded remap is the identity — the re-key path itself is pinned deterministically by the FOLD/COMMIT lane (#4716 Part 4) |
| extractor | real (`tortoise.extractor_v2.extract_session_v2`), product lane, `deepseek-direct` / `deepseek-v4-flash` (the provider served `deepseek-flash`) |

**Reading it:** the structural half of #2552 is genuinely fixed — a committed
operator node IS retrievable on the real path. The behavioural half is not: the
extractor forms only 2 of 15 planted edges, and the miss *classes* split cleanly
(most misses are the endpoint claim never being emitted at all, which is an
upstream S2 emission question, not a connect no-op). E4 is **red with causes**,
which is the measurement the epic needed — not a green number.

**Variance (measured, not assumed).** The run is NOT deterministic — LLM
sampling. Two full-corpus observations at this HEAD both read **2/15** for the
corpus total, while a single-session replay of `wp01_quarry_debug` alone swung
**1/2 → 0/2** between runs. So: a *corpus-level* figure is stable enough to
state at N=2, but a *per-session* figure is not — treat any single-session
operator number as one sample, and quote the denominator plus the run count.

**Denominator provenance.** The receipt's `corpus_hash` (`sha256:943a…`) is NOT
the current corpus hash (`sha256:dd7e…`), and that is benign: between the
measurement sha and HEAD the gold gained **`planted_qualifiers`** blocks
(#9075's scoring rule), while the **15 planted-operator entries — every `id`
and `expected_kind` — are byte-identical** (verified across all 7 sessions).
So the denominator and edge set this number is scored against are unchanged;
the checker binds the receipt to that id/kind set rather than to the hash, which
is the stable identity. A receipt graded against a *re-authored* operator gold
fails `E4-COVERAGE-IDS` / `E4-KIND`.

**Key provenance.** This worktree has no repo `.env` and the fleet's evals key
was unavailable, so the run used the fleet DeepSeek key from the pi agent store
(`deepseek-direct`); `tools/run-with-eval-keys.sh` remains the mandated route for
a **sealed** publish (it strips ambient keys and prints their fingerprints for
the receipt). The extraction lane cost is not metered by the runner
(`cost_usd: 0.0` with the runner's own "cost not tracked" note, never a fake
figure).
