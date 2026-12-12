# LongMemEval external comparability runner (issue #1144, axis 2)

Runs the official **LongMemEval-S** benchmark (500 questions, ~40-session
histories) against Tortoise as an external comparability measurement: ingest
each question's chat history into the graph → hybrid retrieval (graph points +
raw session transcripts) → reader LLM answers from retrieved context →
answer-check judge (our own pinned model by default since the #8486 owner
ruling of 2026-10-27; the **official GPT-4o** judge is one explicit override
away — see the env table below). Reports overall + per-category accuracy,
retrieval recall@k, context tokens and latency, with the full methodology in
a provenance JSON. **No "#1" claims — published numbers carry their
methodology** (design-locked 2026-08-15, issue #1144 axis 2).

## Usage

```bash
# CI / offline smoke (committed mini fixture, mocked reader+judge, no keys).
# --skip-preflight WAIVES the dense leg: without it a host with no embedder
# stops at the pre-flight (#4718) — drop the flag to require the real leg.
python -m tools.longmem_eval.run --data tests/fixtures/longmemeval_mini.json \
    --limit 5 --mock --skip-preflight --output /tmp/lme_smoke.json

# Full run (downloads the dataset + real LLM reader/judge):
python -m tools.longmem_eval.run --split s            # 500 questions, LongMemEval-S
python -m tools.longmem_eval.run --split s --limit 10 # first 10 (sanity)
```

⚠️ **`--limit N` takes the split's HEAD, and the head is ~`single-session-user`**
(measured on the 2026-12-12 rung 10: **10 of 10** questions of that one type).
A rung or smoke run that must SEE the other question types — the
multi-session / knowledge-update / temporal-reasoning / preference /
assistant classes a retrieval change can break — has to start from a
**type-stratified** slice, the same selection the step-3 pilot uses (#2516):

```bash
# 1. materialise a type-stratified slice of any size (cached corpus only;
#    prints the composition + the exact rung command that consumes it)
python -m tools.longmem_eval.run_protocol slice --n 10
#    -> .longmemeval_cache/runs/pilot_stratified_10.json, 6 of 6 types

# 2. run that rung on it — `--data`, never `--limit`
python -m tools.longmem_eval.run \
    --data .longmemeval_cache/runs/pilot_stratified_10.json --retrieval-only
```

## Dense-leg setup (R3, #1542)

The vector/dense retrieval leg runs **only when sentence-transformers is
installed** (the `[embeddings]` extra — `BAAI/bge-small-en-v1.5`, the pinned
384-dim embedder since the #1349 swap; `all-MiniLM-L6-v2` before it). The eval
env must install it once; the R3 pre-flight **refuses to start a run without a
working embedder** — any run, including `--mock` (whose flag selects the
reader/judge, not the dense leg; #4718). The only waiver is the explicit
`--skip-preflight` — a dense-less report is never published silently.

```bash
# eval env (repo root): dev tooling + the extras the real lanes need.
# An explicit --extra list is EXACT — it REMOVES every extra you leave out
# (`--extra embeddings` alone drops parity/pyarrow), so name them all or use
# --all-extras. Plain `uv sync` = keyword-only product (#2985).
uv sync --group dev --extra embeddings --extra parity

# pre-download the ~90MB model (first run downloads it on demand; pre-warm
# avoids a >30s cold-load during the run's first create_point)
uv run python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('BAAI/bge-small-en-v1.5')"

# verify the embedder is usable (R3 pre-flight gate)
uv run python -c "from tortoise.embeddings import EmbeddingModel; m = EmbeddingModel.get(load_timeout=600); assert m is not None; print('embedder OK')"
```

Contract: with the embedder present, every `create_point` writes a 384-dim
`embedding` and the vector strategy runs at query time (`embedding_coverage`
per question is `1.0`); without it, a run that WAIVED the leg records coverage
`0.0` and traces `no_embedder` in the vector leg — observable, never silent (a
run that did NOT waive the leg does not reach this point at all: the pre-flight
stops it). A run whose dense leg was explicitly **waived**
(`--skip-preflight`) warns, records `vector_strategy: "unavailable"`, and its
report is not a measurement; the attribute that decides this is what the run
*needs*, never `--mock` (#4718).
The test suite keeps the same guarantee by waiving the leg on every harness
invocation that does not assert dense-leg behavior — so a local run without
the `[embeddings]` extra does not need it either (R3 #1542 D6).

## Configuration (env-driven, never hardcoded)

> ⛔ **Use `tools/run-with-eval-keys.sh` for real runs (#2718 / #4860).** The
> harness reads provider keys from the process env and never loads the repo
> `.env`, so an ambient shell key (this fleet sources `~/pi-keys.env`) is what
> gets billed. The wrapper strips the ambient provider keys, loads the repo
> `.env` with override, and prints the key `source` + fingerprint to paste into
> the run record:
> `tools/run-with-eval-keys.sh .venv/bin/python -m tools.longmem_eval.run ...`

| Var | Purpose | Default |
|---|---|---|
| `OPENROUTER_API_KEY` / `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` / `GEMINI_API_KEY` | provider keys (existing repo pattern, `tortoise.ingest._PROVIDERS`) | required for non-mock runs |
| `TORTOISE_LME_READER_MODEL` | reader model spec `<provider>:<model>` or bare | `deepseek:deepseek-v4-flash` (M5 pinned — #1525; transport repointed by #8486 — see "Reader pinning" below) |
| `TORTOISE_LME_JUDGE_MODEL` | judge model spec | `deepseek:deepseek-v4-flash` (#8486 owner ruling 2026-10-27 — internal baseline series; the receipt records `unpinned:<model>` + `inconclusive` by design) |
| `TORTOISE_LME_CACHE_DIR` | dataset cache dir (outside the repo) | `~/.cache/tortoise-longmemeval` |
| `TORTOISE_LME_CHUNK_TURNS` | turns per raw-chunk window (R1 #1540) | `2` (the run protocol step-2 sweep selects the pilot/500-Q value) |
| `TORTOISE_LME_CONTEXT_CAP` | reader context token budget — rank-interleaved (C1 #1745: points + chunks in true RRF order, the R1 points-first tiering deliberately reversed) bounded by the item cap | `8000` |
| `TORTOISE_LME_MAX_CHUNKS_PER_SESSION` | per-session raw-chunk cap in the retrieval pool (E2E-1 session dedup; C5 #1745 raised 2→3 so the evidence chunk is not capped out) | `3` |
| `TORTOISE_LME_CONTEXT_ITEMS` | reader context ITEM cap (C1 #1745 — the token budget rarely binds at ~114 tok/item, so the item cap bounds reader flood; TR questions keep the pinned `--tr-top-k` item cap) | `40` |
| `TORTOISE_LME_EVIDENCE_BOOST` | C2 evidence-mark rank boost gate (OFF by default in code — ON only for the re-validation run; only `1/true/yes/on` enables; explicit `--evidence-boost`/`--no-evidence-boost` beat it) | unset = OFF |
| `TORTOISE_LME_EVIDENCE_BOOST_VERBATIM` | verbatim/raw-chunk mark rank-offset multiplier (C2 #1745) | `1.5` |
| `TORTOISE_LME_EVIDENCE_BOOST_SOURCE` | source-session-only mark rank-offset multiplier (C2 #1745) | `1.15` |
| `TORTOISE_LME_RERANK` | R6 rerank gate (fail-safe OFF — only `1/true/yes/on` enables; explicit `--rerank`/`--no-rerank` beat it) | unset = OFF |
| `TORTOISE_LME_RERANK_MODEL` | cross-encoder model name (R6 #1545) | `cross-encoder/ms-marco-MiniLM-L6-v2` |
| `TORTOISE_LME_RERANK_POOL` | rerank pool depth (R6; the knob can only RAISE the depth — applied pool = `max(pool, baseline, max(k))` with baseline = `TORTOISE_LME_POOL_SIZE` when set (default 120), itself floored at `max(k)`; only read while rerank is on) | `40` |
| `TORTOISE_LME_RERANK_CAP` | per-session MMR cap (R6; ≥ 1) | `2` |
| `TORTOISE_LME_RERANK_LAMBDA` | MMR λ in [0,1] (R6; 1.0 = pure rerank, 0.0 = pure similarity; boundary values accepted) | `0.7` |

> **The OFFICIAL judge (external comparability) is a configuration, not the
> default.** `gpt-4o-2024-08-06` is the model the benchmark's own
> `evaluate_qa.py` baseline ran, and the model id is what makes a number
> comparable to a published figure — the SAME model is served by other
> configured providers, so it needs no OpenAI key. Name it explicitly:
> `export TORTOISE_LME_JUDGE_MODEL='openrouter:openai/gpt-4o-2024-08-06'`
> (provider resolution order: openrouter → deepseek → openai → gemini).
> The #8486 owner ruling of 2026-10-27 replaced it as the run's *default* —
> progress against ourselves, not comparability with vendors — and recorded
> the `OVERRIDES:` line; `judge.OFFICIAL_JUDGE_MODEL` keeps the identity
> named so this path cannot rot.

CLI flags: `--split s|m|oracle`, `--limit N`, `--data <local json/jsonl>`,
`--k 5,10,20`, `--top-k 20`, `--mock`, `--output <report.json>`,
`--cache-dir`, `--no-download`, `--work-dir`,
`--checkpoint <state.json>` (partial-results checkpoint + resume),
`--max-retries N` (per-question LLM-call retries with exponential backoff;
questions that still fail are recorded in `report['failures']` and the run
continues — one transient error never aborts the 500-Q run),
`--chunk-turns N`, `--context-cap N`, `--max-chunks-per-session N`,
`--context-items N` (C1 #1745), `--evidence-boost`/`--no-evidence-boost`
`--evidence-boost-verbatim F` `--evidence-boost-source F` (C2 #1745)
(R1/R1C knobs — env-first, CLI overrides, all validated ≥ 1; the C2 boost
is OFF by default in code, ON only for the re-validation run),
`--retrieval-only` (retrieval WITHOUT reader/judge: `accuracy: n/a
(retrieval-only)`, the official `recall_all@5` surface; needs **no
reader/judge provider key** since #8486 F3 — those calls are not made. It is
NOT a blanket "no credential" flag: with `--ingest-mode v2` the run still pays
for extraction, so the extractor key IS still required and IS still
pre-flighted),
`--hard-stop-usd USD` (#8486 F1 — see the section below),
`--integrity-threshold F` / `--integrity-justification <text>` (M7 #1527 +
#1747 census-class-aware: override the `integrity.valid` RATE criterion —
max allowed `invalid_rate` over questions with recoverable-class signals
(parse_error/truncated/truncated_parse_error/partial_parse/transient_*/s1_chunk_summary
census classes, reader/judge/ingest:retries_exhausted eval failures); hard-failure
questions (fatal_*/ingest/unknown census classes, non-census error strings
with an empty census, permanent eval failures, malformed inputs — present
non-bool `valid` / non-iterable or non-str `error_classes`) VETO at any
threshold — no override admits them; the override is recorded with its
justification, and a *violated* override still yields `valid=false`. NOTE:
the CLI default stays 0.0 (strict), but the run-protocol step-5 500-Q
baseline injects the justified default `JUSTIFIED_BASELINE_THRESHOLD`
(0.02) — see `run_protocol.py`; an operator override suppresses the
injected baseline justification (the recorded reason never claims the 0.02
baseline for a non-baseline threshold). NOTE (#1747 round-17): the
step-5 injection is SCOPED to step 5 — the step-8 (1k benchmark) and
step-9 (R6/E6 follow-up, a full 500-Q run) build commands carry the
strict 0.0 CLI default, so the owner must pass `--integrity-threshold F`
with an `--integrity-justification` for those runs (the #1747 failure
mode — `valid=true` unreachable at scale because any recoverable-class
blip pushes `invalid_rate > 0` — would otherwise silently recur on the
follow-up's ~24k session extractions; the step-5 pattern applies).

## Hard spend stop (`--hard-stop-usd`) — #8486 F1

`HARD_STOP_USD = 10.00` is pre-registered in
`docs/benchmarks/longmemeval-500q/run-report.md`. Until #8486 F1 it existed in
**no code path** — the report read as though a stop existed over a harness with
no ceiling at all. Now:

+ **Armed by default** at `spend_guard.HARD_STOP_USD` (10.00). `run_protocol`
  passes the same value into every run step, so the command it prints is the
  command that was capped.
+ **Checked BEFORE every paid call** (reader, judge, extractor session) and
  evaluated against spend **re-derived from raw token counts** through the
  versioned `costing.PRICING_MAP` — never against `usage.cost.usd`. That
  distinction is measured: on the 2026-10-25 pilot the meter reported
  `$0.008456` for a `$0.0620` run (87% blind) because `deepseek-flash` had no
  price entry. (That entry now exists — see `costing.py` — so today's meter and
  the ceiling agree.)
+ **An unpriced model REFUSES to run under an armed ceiling** instead of
  metering $0.00: at arm time for every lane the run declares (a
  `PRICING_MAP`-less model exits before the first call), and mid-run for any
  lane that becomes unpriced or returns no usage block. The residual is
  deliberate: unknown spend is never treated as zero.
+ **On abort it leaves a resumable artifact**: the completed questions plus a
  `spend_hard_stop` marker on `--checkpoint` (no report — a partial run is not
  a report). Raise the ceiling (`--hard-stop-usd N`) and re-run the SAME
  command to resume; the ceiling is deliberately not fingerprinted so raising
  it is the recovery path, and the resumed run's total includes what the
  abandoned process already spent.
+ `--hard-stop-usd 0` **disarms** it explicitly. That is recorded, not silent:
  `report["hard_stop"]` carries `armed`, `ceiling_usd`, the re-derived
  `spend_usd`, `calls` and any `unpriced_lanes`.

Scope: the ceiling covers the `run.py` lanes (reader, judge, v2 extractor).
`full_context.py` and `context_assembly_arms.py` are separate commands with
their own cost shape and are NOT capped by this flag.

**Belief layer (`--activate-beliefs`, #8486) — OFF by default, REQUIRED for
the official v2 configuration:**
`--activate-beliefs` (no env tri-state, no `--no-` form — the default IS
off). After each question's ingest, `tools/longmem_eval/ep_activation.py`
promotes the extraction's draft points/operators to `live` and runs a real
EP pass (`sdk.dream(mode="full")`), so claims carry **measured**
posteriors instead of the unmeasured `Beta(1,1)` 0.50 of #2598. It
**requires `--ingest-mode v2`** and is refused loudly otherwise
(`parser.error` on the CLI, `ValueError` in `run_evaluation`) — a
deterministic graph writes no operators to activate. `run_protocol`
injects it into every `run`-kind step (3, 5, 7, 8, 9 — never the
`full-context` cell: that is the option-5 `full-context` subcommand, which
rides on the step-3 pilot and on the step-5 500-Q run, and it is a
retrieval-only ceiling measurement with no ingest of its own). The run records the posture
(`methodology.measurement_posture`: `ingest_mode`, `beliefs_activated`,
`belief_layer` ∈ `inert`/`partial`/`activated`/`unknown`, plus the
`points_with_ep` / `points_unmeasured` cells the state is derived from),
and `w7_publish.validate_receipt` refuses a completed run whose receipt
does not disclose it. `activated` requires **positive measurement** for
every question (`questions_with_ep == questions`) — an EP pass that
returned without writing posteriors (no EP factors in the window, a
stale-run stand-down) reads `partial`, never `activated`.

**Contribution, not just coverage (#10137).** Arming the beliefs is
necessary and **not sufficient**: a question whose extraction mints no
IMPL/NAND (and no direct IMPL/NAND edge between claims) is EP-inert for ever,
and a graph of IMPL-only operators over the
no-source `Beta(1,1)` prior is a **fixed point** — every posterior is exactly
`0.50`, so coverage reads complete while the belief layer moved nothing.
Each per-question manifest therefore carries these cells, and the run
summary publishes the **populations** built from them:

| cell (per question) | reads | why it exists |
|---|---|---|
| `operators` | graph census of operator nodes, over the ENGINE's predicate (`is_operator` OR `op_type`) | a MEASURED `0` means no operator-shaped node exists — and, with `factor_edges` also `0`, nothing EP does can ever reach a claim (STRUCTURAL). ⚠️ the engine's predicate also admits a hybrid `create_point(op_type=…)` CLAIM, so one node can appear here AND in the claim censuses; `no_operators` therefore means "no operator-SHAPED node", and an edge-less hybrid lands on `no_ep_factors` (the non-structural, safe side) |
| `factor_edges` | census of DIRECT `IMPL`/`NAND` edges — claim → claim, operator-mediated edges (premise→op→conclusion) excluded | an edge between two claims with no operator node between them is still a factor (#888 W5), so a STRUCTURAL verdict needs BOTH to be a measured `0` |
| `points_off_neutral` | claims whose persisted posterior mean is not `0.50` (ε `1e-6`; computed from `read_confidence`, never re-implemented in Cypher) | the STATE census — an IMPL-only graph over uniform priors reads `0` while `points_with_ep` covers every claim |
| `points_moved_off_neutral` | claims that were NOT off-neutral before this pass and are after it | the CONTRIBUTION proper: a claim given a non-uniform baseline sits off the neutral mean with EP never having run, so a bare off-neutral count would credit the pass with a prior it did not create |
| `factors` | the operators THIS pass selected, from dream's `budget_used` (full mode) | the health surface's `operator_counts` is the Dreamer's `_last_operator_count`, written PER BATCH by a full pass — it holds the last batch, not the pass |
| `no_op_reason` | the SDK's own diagnosis (#3139): `no_ep_factors`, `stale_run_guard`, … | distinguishes a pass that wrote nothing from one that was never possible; `None` when the SDK cannot say (UNKNOWN, never invented) |

⚠️ **A census that could not be read is `null` (UNKNOWN), never `0`.** `0` is a
published finding here — it drives the STRUCTURAL verdict and the
`neutral_questions` population — so a failed query, an unreadable cell or an
older SDK that never reported the cell must not collapse into it. That applies
end to end: a manifested `null` is carried as `null` into the summary and never
summed as a zero, and every summed census cell publishes a `*_unread` count
beside it, so a partial sum can never read as a complete measurement. It also
covers the RESUMED case — a checkpoint written before #10137 re-runs with
`points_with_ep > 0` and no contribution cells, and that question is counted in
`questions_contribution_unknown`, **not** in `neutral_questions` ("the belief
layer ran and moved nothing" is a finding, and it requires a measurement).

The contribution cells are also `null` for a pass that did not run: they
describe what THAT pass did.

`methodology.measurement_posture.activation` then carries
`questions_off_neutral` / `points_off_neutral` / `points_moved_off_neutral`
and the graph census (`operators`, `factor_edges` — `null` when unread, with the
`*_unread` counts and `questions_contribution_unknown` beside them; the coverage
cells `points_with_ep` / `points_unmeasured` follow the same rule, each with its
own `*_unread` companion), the
enumerated `inert_questions` (`question_id`, `question_type`, `reason` ∈
`no_operators` / `no_ep_factors` / `stale_run_guard` / `activation_failed` /
`no_manifest` / `unmeasured`), the enumerated `neutral_questions` (measured,
and every posterior is the neutral mean), and `by_question_type` — the same
populations split by the benchmark's own question type, so *"single-session
questions are the common case"* is a measurement rather than an assertion.
The split RECONCILES with the run-level cells by construction, and its per-type
counter is `questions_measured` (the run-level `measured` counts manifests, a
different population). A `reason` outside the closed vocabulary still carries
the SDK's own `no_op_reason` on the enumerated entry, so a diagnosis is never
dropped just because the vocabulary cannot name it.

⚠️ **Residual, deliberately not fixed here:** `belief_layer_state`'s bar is
unchanged — `activated` means COVERED, so a fully covered run that
contributed nothing still reads `activated`. Re-cutting that bar is #8486's
recorded disclosure rule and an open owner decision, not a lane's call; the
contribution cells beside it are what make the shape visible.

**R6 rerank (issue #1545, epic #1509) — cross-encoder + MMR, OFF by default:**
`--rerank` / `--no-rerank` (tri-state; `--no-rerank` beats a leaked env),
`--rerank-pool N`, `--rerank-cap N`, `--rerank-lambda F`, `--rerank-model
<name>`. The layer is a **post-fusion stage in the eval retrieval layer only**
(`tools/longmem_eval/rerank.py`): the RRF-fused pool is deepened to the
rerank pool, re-scored by a sentence-transformers `CrossEncoder` (sigmoid
normalized), and greedily MMR-selected with a hard per-session cap — the
selected hits ARE the reader's context. **Off-path is byte-identical to the
V3 baseline** (no rerank keys, no extra queries, production
`search_engine.py`/`sdk.py` untouched). Failure semantics: a model load or
score failure degrades that question to rerank-off with a recorded reason
(never a run abort; transient load failures are TTL-cached ~1/min); the
degraded question falls back to the **baseline** pool. Knob sweeps (λ×cap)
are V5 — the run records the effective config + per-question
`rerank_pass` (moved/dropped/selected_count/max_session_chunks,
pool_recall@k) and the report's `rerank` block (applied_fraction,
degraded_n, max_session_chunks_max — E2E-10 assertable from the report
alone).

**Run hygiene (M7 #1527):** the runner refuses Python < 3.12 with a clear
message (pyproject `requires-python >=3.12`); checkpoints carry a code
fingerprint (git_sha + python + dataset hash + config + prompt hashes) and a
stale resume — different config, or a pre-fingerprint v1 checkpoint — is
refused with the differing fields named; concurrent run processes sharing
one checkpoint merge under an exclusive flock (no lost updates).

## Parse-error robustness (#1746) — census, readout, probe, JSON-mode parity

**Error census vocabulary (D1, extractor side — every class appends an
`errors` string AND bumps `error_census[class]`, 1:1 enforced):**

| Class | Meaning |
|---|---|
| `parse_error` | S2/S4 final parse failure, first parse-failing attempt `finish_reason != "length"` (sloppiness/contamination) |
| `truncated_parse_error` | S2/S4 final parse failure, first parse-failing attempt `finish_reason == "length"` (truncation) |
| `partial_parse` | schema-validated partial-accept applied (truncated tail dropped — the embed list is INCOMPLETE; `valid=false`) |
| `empty_embed_list` | no embed list produced (S2/S4 empty) |
| `s5_failed` | S5 (embed execution) exception |
| `entity_resolution_failed` | entity-resolution exception |
| `s1_chunk_summary` | the "N/M S1 chunks failed" summary line (one bump per summary event) |
| `reasoning_collapse` | **#14357, HARD — vetoes, never rate-limited.** `_complete`'s yield guard: `finish_reason == "length"` with EMPTY content — the output budget was consumed by hidden reasoning tokens, so the call produced no extraction at all. `_classify_error` decides it by TYPE (`_ReasoningCollapse`), not by status, so it sits OUTSIDE both the 9-class status set (#1524/#4959) and `report.RECOVERABLE_CENSUS_CLASSES`: the eval gate VETOES it (pinned by `tests/test_14357_fallback_thinking.py::test_reasoning_collapse_is_not_a_recoverable_census_class`). An empty answer with `finish_reason == "stop"` is NOT this class — a legitimate empty answer is still returned. |

The invariant `len(errors) == sum(error_census.values())` holds structurally
(criterion 2) — every `errors.append` site pairs exactly one census class.

⛔ This table names the classes the sections of THIS document introduce; it is
NOT the full vocabulary, and reading it as exhaustive is how `reasoning_collapse`
came to be missing here (its own review, #14362). The full set is the
`_bump_census_class` / `_bump_census` call sites in `tortoise/extractor_v2.py`,
which also emit stage-producer classes this table does not list
(`classify_error`, `s4_shape_error`, `gap_fill_shape_error`,
`classify_later_init_failed`, `entity_identity_held`,
`chain_enforcement_failed`, `chain_completeness_failed`, and every
`_classify_error` status class).

**Warning-only telemetry (D7 — NEVER error strings, NEVER in
`error_census`, `valid` unaffected):** `llm_calls` / `llm_retries` /
`llm_truncated` / `recovery` ride each outcome and the Layer-1 projection.
The report's `integrity.truncated_valid_qids` lists every question with
`llm_truncated > 0` AND no error classes — the silent-truncation success
class is now RECORDED (criterion 3 structural: no UNRECORDED truncation
with `valid=true`). `recovery` counts the parse-ladder's
`sanitize` / `sanitize_insufficient` / `repair` events.

**Recovery ladder (D4, extractor side):** S2/S4 output is parsed through a
bounded ladder — canonical `_parse_json` → string-aware sanitize (raw C0
control chars inside strings; H2) → bounded repair (≤8 closer appends +
bounded missing-comma rules, schema-gated; H3/H2 intersection) →
schema-validated partial-accept (longest valid prefix ≥ 1 non-empty embed
section; H3) → error-informed re-prompt. A first parse-failing attempt with
`finish_reason == "length"` SKIPS the deterministic same-prompt retry;
stop-class failures get ONE error-informed re-prompt carrying the bounded
parse-error block.

**JSON-mode parity (D6):** `DeepSeekDirectModel.complete` now sends
`response_format: {"type": "json_object"}` when `TORTOISE_JSON_MODE=1`
(the default, read at call time) AND the prompt requests JSON ("json"
present in the prompt text, case-insensitive — #1782) — mirroring
`OpenRouterModel`; the pilot's direct route previously ran WITHOUT JSON mode
(H1, the untested lever). DeepSeek returns HTTP 400 if the mode is set but
the prompt lacks the text "json", so non-JSON calls (the preflight
probe/ping) omit the mode. `TORTOISE_JSON_MODE=0` is the documented escape.
JSON mode does NOT fix truncation (it breaks at `max_tokens`) — the
recovery ladder is the truncation pairing; no cap raise in #1746.

**Pre-flight probe (D6):** before trusting JSON mode in a run, test the
provider for pennies:

```bash
uv run python -m tools.longmem_eval.probe_json_mode --n 10 \
  [--model deepseek/deepseek-v4-flash] [--out /tmp/probe.json] [--dry-run]
```

The verdict JSON (`verdict` ∈ {honored, ignored, rejected, inconclusive} +
per-mode malformed-rate/finish_reason blocks + `mode_delta`) lands in the
closing-run record (Task 5 of the #1746 plan). The closing-run record
should also cross-tabulate `recovery["repair"]` with `llm_truncated > 0`
per question, so truncation recovered as a content-complete repair is
visible alongside the `truncated_valid_qids` list. `rejected` (any HTTP
400/404) → abort the run pre-flight or re-run with `TORTOISE_JSON_MODE=0`;
`inconclusive` → re-probe at `--n 20`; `honored`/`ignored` → proceed with
the verdict noted. The probe exercises the PILOT's path (the same
`build_extractor_model` resolution the eval run uses).

### #1349 embedder-selection flags

- `--retriever {hybrid,vector}` (default `hybrid`) — the retrieval arm.
  `vector` is the #1349 gate arm: the query is encoded by the injected model
  and retrieval is `tortoise.search_engine.run_vector_query` ONLY (never
  `tortoise_fts_query`); the per-question outcome adds nDCG@10 (binary
  has_answer gains, log₂(i+2) discount, IDCG = all evidence turns first
  capped at 10, zero-evidence → 0.0) + P@10 (secondary) + P@5 (tertiary),
  plus `ranked_ids` + `evidence_turn_matches`.
- `--model <name>` — probe model short name (`minilm|arctic-xs|arctic-s|
  bge-small`); invokes `tools.embedder_probe.inject_model` BEFORE ingest and
  query encoding (the singleton is the candidate). HARD-FAIL semantics: a
  graph with zero embedding-bearing points aborts the run with
  MODEL_ENCODE_FAILED (exit 4) — empty recall is never reported as a result.
- `--query-prompt <name>` — threaded to `inject_model` (e.g. `query` for the
  snowflake-arctic vendor config re-validation).
- `--retrieval-only` — skips reader/judge entirely (same retrieval output as
  `--mock`, structurally immune to reader/judge contamination); the report's
  accuracy is `None` with a methodology note — no bogus accuracy from
  unset labels.
- `--db <uri>` — FalkorDB connection mode (`docker://|redis://|rediss://|
  bolt://`; also honors `$TORTOISE_DB_URI`). Replaces the per-question
  tempdir embedded db so the HNSW `queryNodes` branch is reachable
  (`_is_embedded=False`). **Per-RUN graph isolation:** each (question,
  model-run) gets a distinct graph name (`{model}__{prompt}__{qid}`) — the
  HNSW index is global per graph, so without this a winner-vs-control
  spot-check's second run would silently reuse the first model's vectors.
- `--spot-check` — named reproducible HNSW producer: runs `--model` (winner)
  AND control (`minilm`) in one pass over the question set, emitting ONE
  paired artifact at
  `docs/research/2026-08-17-1349-embedder-selection/hnsw-spotcheck-{winner}.json`
  (`{cleared, n, metric_deltas}`) for gate_1349.py's "HNSW artifact
  present+cleared" check.

Checkpoints are keyed per config
(`{surface}__{retriever}__{model}__{prompt}`, surface ∈ embedded|hnsw) in a
versioned format — a `--db` run never resumes against embedded-mode
brute-force checkpoints and stale #1144-era checkpoints are unreadable, not
misread. Writes are atomic (temp-file-then-rename); resume against a
truncated/corrupt record re-encodes just that question with a warning.
Breaker-open questions (vector arm) are marked `breaker_open` and routed
through the report's dropped-question accounting — excluded from means,
count surfaced (`report['dropped']`), never silently counted as recall 0.

Encode cache (`encode_cache.py`): model-keyed
(`sha256(model_id + prompt_name + text)`), disk-persisted, namespaced per
(model, prompt) under the cache dir. The haystack redundancy across a pass is
**measured** (#1779, `haystack_overlap.py`): **1.299×** — 371,095 encode units
over the 500-Q S split, 285,608 distinct, i.e. **23.0%** of units are hits in
one pass (the dataset-derivable units — turn Points + raw chunks; a `v2` run's
LLM-derived extraction texts are outside the census, which cannot see them)
— and the cache is what makes the 12-45h burn feasible (it also serves
REPEAT passes with the same `(model, prompt)` ~entirely, and survives a crash).
Active when `--model` is set. Concurrency model: **sequential workers** (one
question at a time) — the simplest correct choice; per-question isolated graphs
and the shared encode cache make parallelism a coordination cost with no
correctness benefit.

### Cross-question overlap — measured, and what it does NOT buy (#1779)

`python -m tools.longmem_eval.haystack_overlap` re-derives the census from the
dataset alone (no DB, no LLM, no keys) and reports the granularity verdict.
It **refuses with exit 2 and prints no census** when the read population has
nothing to measure — 0 instances, 0 session slots, or 0 encode units (sessions
present but carrying no turns). A verdict computed over zero units is not a
measurement: the empty-transcript identity repeats, so it would publish an
avenue as `REALIZABLE` on no text at all.

| avenue | reuse | realizable? |
|---|---|---|
| text→embedding (`encode_cache.py`, built) | **1.299×** (23.0% of units) | yes |
| session-level extraction reuse | **1.000×** | **no** |
| prompt-level response cache | **1.0002×** (27 of 124,345 S1 chunk prompts = 0.02%) | **no** |

The **23.0% is a HIT share, not a strictly cross-question rate** — both cells are published. Of the
85,487 repeat units, **1,064 repeat inside a single question's own haystack** (965 turn + 99 chunk),
so the strict cross-question reuse is **84,423 units = 22.75%**. Deriving that from the turn leg's
count alone would publish 22.78% and quietly count 99 chunk repeats as cross-question (#1779's own
question), so the split is a measured, pinned cell (`within_question_hit_slots` /
`cross_question_hit_slots`) rather than prose.

Cross-question *sessions* do repeat — 5,403 of 23,867 slots repeat another
slot's content (1.293×, and all 500 questions hold at least one repeat) — but
**0 of the 6,660 repeated pairs share a session date**. The date is
prompt-visible (`extractor_v2._date_anchor` injects "today is `<session_date>`"
into the S1/S2/S4 system prompt), so a session-level extraction cache has
nothing to hit.

The **response cache is a finer unit than the session**, and it is measured as
its own cell rather than inferred from the session one: `extract_session_v2`
splits a session into EDU chunks and calls `run_s1` **per chunk** with the
session date, so the identity is `(chunk text, session date)` — 124,318
distinct over 124,345 chunk prompts, **27 repeats**. `realizable` therefore
requires the reuse to be *material* (`MATERIAL_HIT_SHARE`, 1% of the avenue's
own unit population), not merely > 1.0: 27 of 124,345 is a rounding error of
the LLM work. The numbers are pinned by
`tests/test_haystack_overlap_1779.py::test_census_on_real_s_split`
(@slow; skipped in CI, which has no dataset), so a dataset refresh reds the pin
instead of silently re-basing them.

**Recorded residual — NOT reducible by dedup:** the chunk leg is 124,345 of the 371,095 encode
units (33.5%) and **no chunk text is ever a turn text** (`distinct` per leg sums to `distinct` for
the total: 189,522 + 96,086 = 285,608), because a chunk renders `_session_transcript(window)` while
its turn Points render `_turn_text` (`[role] content`). Those units therefore cannot be served from
the turn Points' cache entries. The cache still serves **28,259 of them** (22.7% of the leg — 33.1%
of every cross-unit cache hit in the corpus); what a cache cannot do is remove the **96,086 distinct
chunk texts**, which is a chunking/rendering decision (retrieval semantics — the `chunk_turns` knob
of #1540).

## Dataset

Official **`xiaowu0162/longmemeval-cleaned`** (the canonical cleaned
replacement for the deprecated `xiaowu0162/longmemeval`) — fetched on demand
via urllib into the cache dir, **never committed** (tens of MB). A local
path via `--data` skips the download. Split S = `longmemeval_s_cleaned.json`
(~40 sessions ≈ 115k tokens of history per question).

## Pipeline (per question, isolated fresh graph)

1. **Ingest** (`tools/longmem_eval/ingest.py`) — deterministic, no LLM keys:
   `:Session` nodes, episodic turn Points (`pointKind=event`, `[role] text`,
   `has_answer` stamped on evidence turns), and **turn-granular raw chunk
   Points** per session (`pointKind=session-transcript`, ids
   `lme:{qid}:s{si}:c{ci}` — non-overlapping verbatim windows of
   `chunk_turns` turns each; the union of chunks == the full session, so
   verbatim coverage is preserved; the whole-session `:raw` blob is
   retired). Chunks are written **unmarked** in deterministic mode (D3) and
   **containment-marked** in v2 mode (D5, written BEFORE extraction so an
   extractor failure never loses the verbatim leg). Idempotent re-runs
   (MERGE + existence guards).
2. **Retrieve** (`retrieve.py`) — production hybrid search
   (`TortoiseSDK.tortoise_fts_query`: RRF fusion of FTS + vector +
   structural with the TF-IDF degradation fallback; embedded/CI degrades
   automatically, Docker/HNSW uses the full stack). Candidates are fetched
   at `max(k)*3` depth (pool-depth headroom), the pool is deduped per-session
   to `max_chunks_per_session` raw chunks (E2E-1), and the reader's context
   is **budget-capped and rank-interleaved** (C1 #1745, replacing R1's
   points-first UX decision 3): extracted points and raw turn-granular
   chunks render in true RRF rank order, bounded by the token budget
   and the `context_item_cap`. Reports session-level recall@k (fraction of
   `answer_session_ids` in top-k), turn/evidence recall@k (extracted points
   only — the D5 denominator split), chunk-evidence recall@k (the raw-chunk
   containment view), and the exact context handed to the reader
   (`ret["context_points"]`; `context_tokens ==
   _estimate_tokens(render_context(context_points))`). Recall is measured
   over the **isolated per-question corpus** (each question's haystack in
   its own fresh graph), NOT the official full-corpus indexing — stated
   explicitly in the report's methodology so numbers are never misread as
   paper-comparable recall.

   **Optional R6 post-fusion stage (cross-encoder + MMR, off by default):**
   with `--rerank`, `hybrid_search` fetches the rerank pool (default 40,
   floored at the #1947 baseline — the effective applied pool is
   `max(pool, baseline, max(k))` with baseline =
   `TORTOISE_LME_POOL_SIZE` when set (default 120), itself floored at
   `max(k)`, so the knob can only RAISE the depth;
   the rerank-OFF pool-only arm stays `max(pool, max(k))`), `rerank.py` scores
   every (query, chunk) pair with the pinned cross-encoder (sigmoid → (0,1))
   and selects up to `top_k` via greedy MMR (`λ·rel − (1−λ)·max_sim`;
   `sim = (1+cos)/2` over the stored point `embedding` with a per-pair
   Jaccard fallback on missing/NaN/dimension-mismatched embeddings — scale-
   consistent so the λ tradeoff is not distorted), capped per-session
   (E2E-10: ≤ 1–2 chunks per session; empty `session_id` hits are exempt).
   The per-question result carries `rerank_pass` (applied / degrade_reason /
   pool_size / pool_recall@k / moved / dropped / selected_count /
   max_session_chunks) + `rerank_latency_ms`; the leg-mix `rerank` bucket
   counts the selection-loss (dropped), so `legs + dropped == pool_size`.
   Degraded (scorer-unavailable) questions fall back to the **baseline
   20/60 pool** truncated to `top_k` — never a 40-pool stand-in.
3. **Reader** (`reader.py`) — LLM answering from the top-k context via the
   repo's `OpenAICompatModel` provider wiring; `--mock` = deterministic
   evidence-turn reader. The context follows the official gen.py shape:
   a `Current Date: {question_date}` header + a per-session date annotation
   on every retrieved chunk (temporal-reasoning questions are structurally
   unanswerable without the dates), and the API call disables JSON mode
   (`response_format=None`) with `max_tokens=500` — the official call shape.
4. **Judge** (`judge.py`) — the official `get_anscheck_prompt` templates
   (verbatim from LongMemEval `evaluate_qa.py`: contains-answer, temporal
   off-by-one exemption, knowledge-update updated-answer, preference rubric,
   abstention), label = `'yes' in response.lower()`; default
   `deepseek-v4-flash` at temperature 0 (the #8486 owner ruling of 2026-10-27;
   `OFFICIAL_JUDGE_MODEL` = `openai:gpt-4o-2024-08-06` remains the named,
   servable comparability configuration). The judge API call replicates
   `evaluate_qa.py` exactly: a single user message (no system message),
   `n=1, temperature=0, max_tokens=10`, no `response_format` (JSON mode
   would deviate from the official protocol). ⚠️ ONE deliberate deviation
   under the shipped default: the judge shares the reader's transport
   declaration (`judge.py` → `disables_thinking = api_key_env in
   reader.THINKING_BY_DEFAULT_KEY_ENVS`), so a `deepseek:` spec — which is
   what the default is — adds a top-level `thinking: {"type": "disabled"}`
   to each grading call. Without it the 10-token budget is spent on hidden
   reasoning and `content` returns empty, which the label rule grades as
   "no". It is **always absent for the OFFICIAL judge**, whose request stays
   byte-identical to `evaluate_qa.py`. `--mock` = containment/
   abstention keyword judge.
5. **Report** (`report.py`) — overall + task-averaged accuracy, the five
   paper categories (Information Extraction, Multi-Session Reasoning,
   Temporal Reasoning, Knowledge Updates, Abstention) + six raw types,
   retrieval recall@k (incl. paper-aligned `_paper@k` keys over non-_abs
   questions, M7), context-token means, latency (retrieval/reader/judge/
   **ingest** per question, mean/p50/p95 — M7 isolates the write-path
   cost), the **integrity block** (valid / invalid_rate / per-question
   error census — printed BEFORE the score), **leg-mix / pool-size /
   evidence written-·retrieved aggregates** (M7), and the methodology
   provenance (dataset id, split, reader/judge models, judge rule,
   extraction approach, k values, token estimator, git sha, **python
   version, workers, dataset fingerprint, the dataset recall-semantics
   audit record**, run timestamp).

## Report contract (M7 #1527)

The report is self-explanatory: every run prints and persists

- **`integrity`** — `valid` (#1747 census-class-aware:
  `valid = (n_hard_invalid == 0) AND (n_excluded_hard == 0) AND
  (invalid_rate ≤ threshold) AND (outcome-derived attempted set non-
  empty whenever any entry was excluded or dropped — a fully
  excluded/dropped run never certifies; failures do not count as
  attempts for this guard)` — fatal_*/ingest/unknown/non-census-error-string
  (empty-census)/permanent-eval-failure questions, and malformed inputs
  (present non-bool `valid`, non-iterable, non-str, or falsy-but-present
  NON-CONTAINER `error_classes` — 0 / "" / False / a PRESENT null;
  empty dict/list are the legitimate no-census shapes and grade clean)
  fail closed to hard and veto at any threshold; an
  EXCLUDED outcome (shape-broken dict, or a breaker_open vector-arm drop)
  still vetoes when it carries a hard census class — malformed shapes
  cannot launder a fatal class out of the gate (`n_excluded_hard`), and a
  run whose entire outcome set was excluded OR dropped (e.g. a vector-arm
  outage that breaker-tripped every question) never certifies valid (a
  truly
  empty report stays vacuously valid)),
  `n_attempted` / `n_valid` / `n_invalid`, `invalid_rate` (invalid = a
  failed question OR a completed question with error-class/extraction-error
  signals; recoverable classes — parse_error/truncated/
  truncated_parse_error/partial_parse/transient_*/s1_chunk_summary, plus
  reader/judge/ingest:retries_exhausted eval failures — are rate-limited, not
  vetoed), the #1747 breakdown `n_hard_invalid` /
  `n_recoverable_invalid` / `recoverable_invalid_rate` /
  `n_excluded_hard`,
  `n_excluded` (entries dropped by the entry shape filter — malformed
  checkpoint JSON in outcomes OR failures; the denominator shrink is
  observable, never silent),
  `error_census`
  (site-prefixed P2-aligned error classes: `reader:retries_exhausted`,
  `judge:fatal`, …), `error_census_malformed` (non-int counts recorded
  verbatim per class; non-str legacy flat-list junk under the
  `<legacy-list>` sentinel key; a PRESENT malformed top-level
  `error_classes` shape under `<malformed-top-level>` — no malformed
  evidence vanishes at any level), `criterion` (the applied gate rule,
  human-readable), `checks`
  (python guard, dataset audited, audit present, fingerprint matched,
  census computed). The integrity block prints BEFORE the score; the
  additive breakdown fields (`n_hard_invalid` / `n_excluded` / `criterion`
  / …) ride the persisted report JSON. NOTE: a failure entry WITHOUT an
  `error_class` (e.g. the full-context cell producer) grades hard —
  fail-closed — until the #1746 lane wires site-prefixed classes.
- **`leg_mix`** — per-leg `match_source` counts over the top_k context the
  reader saw (embedded → `tfidf`; real → `rrf`; never empty).
- **`pool_size`** — live per-question graph point count (mean/p50/p95) =
  the retrieval-pool denominator.
- **`evidence`** — `evidence_written` (ingest's evidence turns/points) vs
  `evidence_retrieved@k` (the turn_recall numerator), with vacuity over
  **evidence-bearing questions only** (`evidence_written > 0`;
  evidence-absent abstentions are counted separately, never dragged into
  the denominator).
- **`methodology.dataset_semantics_audit`** — the dataset recall-semantics
  audit (E2E-3 Precondition 2): coverage/consistency/roles/abstentions
  census + recorded paper divergences + verdict. **Publication gate (no
  opt-out):** `build_report` raises without it, and a `not-trusted`
  verdict serializes every recall key to `null` — no `turn_recall` /
  `evidence_recall` number is published until the dataset is re-audited.
  Paper-aligned `retrieval.*_paper@k` keys (non-_abs only) are reported
  alongside the legacy keys.

Per-question outcomes (the Layer-1 payload) carry `valid`, `error_classes`,
`leg_mix`, `leg_mix@k`, `pool_size`, `evidence_written`,
`evidence_retrieved@k`, `ingest_latency_ms`.

On a rerank run the outcomes additionally carry `rerank_pass`
(applied / degrade_reason / pool_size / pool_recall@k / moved / dropped /
selected_count / max_session_chunks) and `rerank_latency_ms`, and the
report's `rerank` block records the effective config (enabled / model /
lambda_ / per_session_cap / pool_size / model_load_ms / prewarmed) + the
aggregates (applied_fraction / degraded_n / sample_reasons / mean_moved /
mean_dropped / mean_selected_count / **max_session_chunks_max** — the
E2E-10 cap assertion — / pool_recall_mean@k). Baseline reports carry **zero**
rerank keys.

## LLM token usage + cost (#2185)

Every real LLM call in the eval pipeline (reader, judge, extractor_v2) is
metered through an additive `usage_sink` seam on the chat transports
(`OpenRouterModel` / `DeepSeekDirectModel` / `VeniceModel` /
`OpenAICompatModel` / the eval's `OfficialJudgeModel` — all no-op by
default) and collected per question by the harness collector
(`tools/longmem_eval/usage.py`). Mock runs call no LLM → **zero usage
keys** anywhere (reports stay byte-identical to pre-#2185, pinned).

**Per-question outcomes** (completed questions only) conditionally carry
`llm_usage` — an envelope bucketed by `(stage, provider, model)` with
`by_stage` + a flat `total` (`prompt_tokens` / `completion_tokens` /
`calls`); the projection emits the key ONLY when present (the `rerank_pass`
conditional pattern — never a null). Cache/reasoning detail keys ride the
per-lane buckets when the provider reports them.

**The report's conditional top-level `usage` block** appears iff ≥1
completed outcome carries `llm_usage` OR overhead rows exist (breaker-open
/failed-question / preflight spend). Schema:

- `per_question` — `{qid: {prompt_tokens, completion_tokens, calls,
  cost_usd, priced, estimated}}` over the completed outcomes;
- `totals` — Σ per-question + overhead tokens/calls;
- `overhead` — ONLY when rows exist: breaker-open drops, failed questions,
  preflight/keyless spend (tokens/calls/cost + per-lane `lanes`). Never
double-counted: per-question usage lives on the outcomes; everything else
rides the drained collector envelope (replicas on failure entries are the
kill-9-safe durability copy, folded shortfall-only on resume — A4);
- `cost` — `usd` run total, `priced`, `estimated`, and the per-data-point
  USD over the evidence-bearing WITH-usage subset
  (`evidence_written > 0` and envelope present):
  `data_point_usd` / `data_point_n` / `data_point_priced`;
- `coverage` — `evidence_bearing` / `with_usage` counts; the `partial`
  marker is emitted when `0 < with_usage < evidence_bearing` (a mixed
  report — e.g. resumed pre-#2185 outcomes — is disclosed, never silent);
- `priced` — False when ANY lane was unpriced (unknown model OR a
  `usage_present=False` lane), with the offending lanes listed in the
  cost breakdown — loud, never a silent $0;
- `pricing` — snapshot: `map_version` / `git_sha` / `verified_on` (also
  recorded in `methodology.usage_pricing`).

**Pricing map** (`tools/longmem_eval/costing.py`): versioned
per-(provider, model) USD-per-1M table (`PRICING_MAP_VERSION`), computed
at report time from the RAW envelopes (outcome `llm_usage` is never
mutated — a map correction can reprice any future report from the same
raw tokens, but an already-published report's block is a fixed snapshot →
COGS corrections are FORWARD-ONLY for published artifacts). Provenance
discipline per entry: `source` (URL/page) + `verified_on` + `estimated`
(True = single-source or cross-check-conflicting — surfaced in the
breakdown, never silently asserted). Cache-hit input tokens price at the
reduced `cache_read_per_1m` rate ONLY where the map entry carries a
verified rate; otherwise full-priced with a `cache_discount_unpriced`
flag. Out-of-map lanes never crash and never guess: `priced=False` with a
reason.

**Out-of-coverage producers**: producers that run a real LLM OUTSIDE the
runner pipeline (e.g. `tools/longmem_eval/full_context.py`
`--limit` cells, the product spot-check `tools/ask_spotcheck.py` judge
lane) do not register a collector — their reports carry no `usage` block
until a collector registers them. Only the `run_main`/`run_evaluation`
pipeline records usage today; retrieval-only runs never call the reader/
judge → no usage keys.

**Bounded-loss windows** (round-2 code-review, PR #2250 — same status as
the documented post-drain late-fire bound above):

- A kill-9 between a SUCCESS question's usage drain and the trailing
  checkpoint write loses that envelope (no replica exists on the success
  path); on resume the question re-runs and re-bills, so the report counts
  the re-run's spend only. Window is the drain→save gap under flock.
- Failure/breaker-open spend is protected by the A4 replica (kill-9-safe
  failure-entry usage); the replica is the CUMULATIVE qid envelope
  (payload + drained rows), so a `--retry-failed` re-attempt that burns
  fewer tokens than the persisted payload still folds its exact un-saved
  delta on the next resume.

```bash
# offline smoke (--mock mocks reader+judge only — the extractor is real,
# so the post-#2185 smoke report GAINS exactly one top-level key: "usage").
# cmd_smoke passes --skip-preflight itself when --mock is set (#4718): this is
# a wiring check, not a measurement.
uv run python -m tools.longmem_eval.run_protocol smoke --mock
```

## Full run prerequisites

- The dataset (~tens of MB; auto-downloaded to the cache dir — needs
  network) and
- provider keys. **A default run needs `DEEPSEEK_API_KEY` and nothing else** —
  the reader (`READER_MODEL`) and the judge (`DEFAULT_JUDGE_MODEL`) are both
  `deepseek-v4-flash` under the #8486 ruling. An override needs its OWN
  provider's key (`OPENROUTER_API_KEY`, `OPENAI_API_KEY`, …), and
  `OPENAI_API_KEY` alone selects nothing: name `OFFICIAL_JUDGE_MODEL`
  explicitly to grade with the official judge.

The full 500-question run is `@pytest.mark.slow` (never in CI); the
committed mini fixture + `--mock --skip-preflight` exercises the entire
pipeline offline in CI (`tests/test_longmem_runner.py` — `--mock` alone is not
enough since #4718; the suite's harness invocations carry the waiver).

## R6 follow-up run (epic #1509 run protocol step 9)

The R6 layer is **measured post-baseline** — the V3 baseline report must
exist first, and the follow-up compares **shared qids** against it (never
unpaired aggregates). Protocol for the follow-up:

1. **Fresh checkpoint** — the R6 arm never resumes a V3-baseline
   checkpoint: `run.py` records the effective rerank config in the
   checkpoint fingerprint and refuses any config-mismatched resume
   (baseline↔rerank, or a pool change with rerank off).
2. **Pre-warm the model once** before the run (the runner pre-warms at
   start — `model_load_ms` recorded — but the first-ever load needs a
   network download into the HF cache, so pre-warm the env, e.g.
   `uv run python -c "from sentence_transformers import CrossEncoder; "
   "CrossEncoder('cross-encoder/ms-marco-MiniLM-L6-v2')"`).
3. **Baseline env must be clean** — `TORTOISE_LME_RERANK` UNSET (or the
   run's effective config recorded) so the baseline cannot silently become
   a rerank-on run.
4. **Latency comparability** — the R6 arm's `retrieval_latency_ms`
   includes `rerank_ms`; the delta vs baseline must subtract
   `rerank_latency_ms` (reported separately) or state the confound.

## Granularity sweep (run protocol step 2, R1 #1540)

The 3-point micro-test that SELECTS the granularity knob before the pilot:

```bash
# offline smoke (deterministic ingest implied by --mock).
# --skip-preflight WAIVES the dense leg exactly as for `run.py` above (#4718):
# the sweep now runs the same pre-flight, so without it a host with no embedder
# stops before the dataset load. Drop the flag to REQUIRE the real leg.
#
# The waiver is not itself the label — what ran is, and which label you get
# depends on the MODE, not only on the host:
#   * this `--mock` smoke is a DETERMINISTIC (view-only) run: `_select_winner`
#     returns None by definition (D2 — the selection metric is knob-insensitive
#     there), so it prints "Deterministic mode ... no winner", never SELECTED,
#     and exits 0 on ANY host — no embedder or an embedder present alike.
#   * a v2 sweep (the command below) is the only one that can SELECT. On a host
#     with no embedder its waiver records `vector_strategy="unavailable"`,
#     `embedding_coverage=0.0` and prints NOT MEASURED. Taken on a host where
#     the embedder DOES load, the same waiver is a no-op: the cells record
#     `enabled`, it is a real measurement, and it prints SELECTED.
#   * third case, distinct from both: a cell that loads the embedder but embeds
#     0 of N points (the write itself degraded) reads NOT MEASURED however the
#     run was invoked — the dense leg did not actually run.
#   * fourth case, distinct from all three (#10355 P3): the embedder
#     reported available for every cell and no cell published a
#     zero-coverage receipt, but a cell's CENSUS refused a record — the
#     producer reported a points value that cannot be true (`points_embedded >
#     points_total`, a bool, a negative, or a lone half that is itself
#     impossible) — so that cell reads NOT MEASURED as well.
#     The `dense leg:` line shows `records_refused=[...]` beside the verdict.
#     The remedy is the census PRODUCER, not the embedder. ⚠️ The two absent
#     causes above are a PRE-FLIGHT answer, not a write-time witness (a
#     refused cell publishes no ratio at all, or one computed over the
#     population its record was removed from), so treat that cell's recall as
#     unmeasured; re-running reproduces the same verdict byte for byte.
python -m tools.longmem_eval.sweep_granularity --data tests/fixtures/longmemeval_mini.json \
    --limit 5 --mock --skip-preflight

# real v2 sweep (needs the embedder + provider keys / --extractor-model):
python -m tools.longmem_eval.sweep_granularity --split s --limit 20
```

Runs `chunk_turns ∈ {1, 2, 4}` with all other knobs fixed, prints a
comparison table (evidence / chunk-evidence / session / turn recall@10,
context_tokens_mean, context_point_count_mean) and selects the winner per
D2: **v2 mode** maximizes `evidence_recall@10` subject to
`context_tokens_mean ≤ context_token_cap`, tie-break → smaller `chunk_turns`;
the deterministic cell is a context-token/underfill view only. The chosen
value feeds the pilot and the 500-Q run; the report's methodology records it
(`chunk_turns` in the methodology).

The `dense leg:` line printed ABOVE the table carries the posture the table's
numbers are read against — `vector_strategy`, `embedding_coverage`, and, when
any cell's census refused a record, `records_refused=[...]` — so "why did this
sweep say NOT MEASURED?" is answered on the artifact instead of guessed from
the host (see the fourth case above; the winner line names the cause that
actually fired).

## Ingest cost profile (#8486 finding 3) — measured, not assumed

The 10-question smoke (`--limit 10 --retrieval-only`) measured **ingest: mean
870 s/question** (p50 757 s, p95 1,365 s) against **retrieval: 2.0 s mean** —
ingest dominates by ~400×, so it is the term that decides whether the
escalation ladder is affordable. `tools/longmem_eval/ingest_profile.py` answers
where it goes, without downloading the dataset (it builds a LongMemEval-SHAPED
synthetic haystack calibrated to the one measured scale constant — the
`haystack_overlap` census of **371,095 encode units / 500 questions ≈ 742
points per question** = 742.19, built here as ~500 turns + ~250 two-turn raw
chunks, which is **750** points — 1.1 % over the target, and the table below
reports the shape actually built rather than the target):

```bash
uv run python -m tools.longmem_eval.ingest_profile --db docker://:falkordb@localhost:6379/tortoise
```

Measured (private lane, idle box, CPU embedder = the pinned bge-small):

| shape | turns | chunks | points | fixed setup | ingest | s/point |
|---|---|---|---|---|---|---|
| 1×4 | 4 | 2 | 6 | 0.11 s | 2.24 s | 0.374 |
| 5×20 | 100 | 50 | 150 | 0.06 s | 32.10 s | 0.214 |
| 10×20 | 200 | 100 | 300 | 0.04 s | 63.74 s | 0.213 |
| 25×20 | 500 | 250 | 750 | 0.04 s | 158.55 s | 0.211 |

+ **It is per-question work, not a fixed setup cost.** The fixed per-question
  setup (SDK construct + fresh graph + first touch) is **0.04–0.11 s**, i.e.
  ~0.03 % of the question's ingest at the real size; the marginal cost is a
  flat **0.211–0.214 s per point** from 150 points up, so the cost is
  proportional to (turns + chunks). ⚠️ Not flat at EVERY size: the 6-point
  rung measures **0.374 s/point**, 77 % above the plateau — at that size the
  size-independent excess is a large share of the row: `0.374 − 0.211` =
  0.163 s/point × 6 = **0.98 s**, i.e. **44 %** of that rung's 2.24 s ingest
  (the fixed-setup column itself is only 0.11 s, ~5 %). That is the point of
  the row: extrapolating from the smallest rung would over-state the real cost,
  and the cause is the per-run overhead around a tiny graph, not the setup
  probe measured in the first column.
  The calibration target is **742** points/question (371,095 encode units /
  500 questions = 742.19); the headline rung builds **750** (500 turns + 250
  chunks), 1.1 % over it, and the table reports the shape actually built.
+ **The dominant term is the write-time embed: 141.7 s of a 182.8 s run
  (77.5 %)**, from **776 single-text `encode_for_store` calls** (one per point,
  plus events) in `cProfile` (`tools/longmem_eval/ingest_profile.py`). The
  second term is the Cypher fan-out: **12,333 queries for 750 points = 16.4
  round trips per point** (34.9 s, 19 %), of which the `cypher_guard`
  numeric-literal scan alone is **19.5 s (10.7 %)** — 61,665 calls to
  `_numeric_literal_reason` over the same query text.
+ **Projection to the real split:** 742 points × 0.211 s = **~157 s/question
  ⇒ ~22 h for 500 questions** on an idle box; at the smoke's contended rate
  (870 s) it is **~5 days**. The shape is the same — the smoke's number is
  this cost inflated by host load (~5.4×), not a different code path.

⛔ This is a DIAGNOSTIC module: it writes throwaway graphs, produces no report
and no published number depends on it. The cost levers it identifies are
filed, not applied here: the batched write-time encode is #13717, the per-point
query fan-out + the `cypher_guard` literal-scan memo is #13718, and arming the
existing `encode_cache` for a normal run (so the ladder's repeat passes stop
re-embedding) is #13719.

## Ingest cache + fast-cycle protocol (#2080)

The per-question v2 ingest (LLM extraction over long session histories) is
the wall-clock killer (~4.5 min/question → a 50-Q cycle ≈ 3.5-4 h). The
fast-cycle protocol makes **iteration** cheap: the first run ingests
(slow); subsequent runs over the SAME slice with an **unchanged extractor**
hit the per-question ingest cache and skip the LLM extraction entirely
(retrieval/reader/judge run against the persisted graph — minutes, not
hours). Extractor changes **auto-invalidate** the cache (no manual bust).

```bash
# first run over the slice — SLOW (ingests + persists every question's graph)
python -m tools.longmem_eval.run --split s --limit 50 --cache-ingest --db docker://:falkordb@localhost:6379/tortoise \
    --checkpoint /tmp/lme-50q.json --output /tmp/lme-50q-report.json

# second run, same slice, same extractor — FAST (cache hits; zero extractor calls)
python -m tools.longmem_eval.run --split s --limit 50 --cache-ingest --db docker://:falkordb@localhost:6379/tortoise \
    --checkpoint /tmp/lme-50q.json --output /tmp/lme-50q-report-v2.json
```

### Contract

- **Opt-in, fail-safe OFF.** `--cache-ingest` / `--no-cache-ingest` + env
  `TORTOISE_LME_CACHE_INGEST` (explicit flag > env > OFF). Without the
  explicit opt-in the runner is byte-identical to today (always ingest +
  always cleanup). Results-irrelevant by design — the mode is deliberately
  NOT part of the checkpoint fingerprint (a cache-mode run resumes a
  no-cache checkpoint and vice versa).
- **Requires** `--db` (the docker lane — per-question graphs persist under
  their namespace), `--ingest-mode v2` and a FRESH (non-resume) run;
  embedded tempdirs have no persistence surface, so the cache is inert
  there. A resume re-attempt keeps its presence-primary re-ingest
  contract.
- **Key.** Per-question INGEST fingerprint = sha256 over (extractor code
  version [content hash of `tortoise/extractor_v2.py` +
  `tools/longmem_eval/ingest_v2.py`] + extraction model id + extraction
  prompt mode + question id/content + `chunk_turns`). The model uses the
  SAME identity source as the outcome checkpoint (M7 #1739); any of those
  changing → fingerprint changes → automatic re-ingest.
- **Marker lifecycle.** After a clean ingest whose pre-retrieval integrity
  gate is green, a marker node (`:lme_ingest_cache`, carrying the
  fingerprint + the ingest's stats snapshot + a `belief_activated` flag)
  is written on the question's graph — ONLY after the ingest completes, so
  a partial/mid-write graph never carries a marker.
  `_cache_marker_activate` is the one path that touches a marker WITHOUT an
  ingest: on a cache HIT under `--activate-beliefs` it refreshes
  `belief_activated` (and only that flag — the fingerprint and snapshot
  keep describing the ingest that built the graph); a failed refresh
  DROPS the marker (a missing marker is a miss, the safe direction).
  Cache validity = matching marker AND graph content present AND
  `not (marker.belief_activated and this run is arm-OFF)` (#8486).
- **Semantics.** Cache hit → ingest (extractor calls) skipped; outcome
  records `ingest_cached: true`. Miss/stale → namespace wipe → ingest →
  marker (graph persists as the cache). The outcome checkpoint stays
  strict (arms/fingerprint refused on mismatch). The seam is no longer
  INGEST-level only (#8486): with `--activate-beliefs` it also gates on —
  and records — the belief layer, because an arm-OFF run must never reuse
  a graph a previous arm-ON run promoted and measured (its posture would
  then claim `inert` over a live/EP graph). The mirror direction stays a
  hit: an arm-ON run may reuse an inert graph and activate it
  (promotion + EP are idempotent).
- **Concurrency.** The existing marker-file peer guard still holds: a
  cache-mode miss under a LIVE foreign run marker never wipes the peer's
  in-flight graph AND never writes a cache marker (a graph another process
  is actively writing is never reused or cached). Reuse is read-only for
  retrieval, but NOT for the belief layer: a cache HIT under
  `--activate-beliefs` mutates the persisted graph in place (draft points/
  operators promoted to `live`, EP posteriors persisted, marker flag
  refreshed). That mutation is why the reuse gate and the HIT-path marker
  refresh exist (#8486).
- **Hygiene escape hatch.** `--sweep-cache` wipes the question's graph
  (content + marker) right after the question finishes so the eval DB never
  accumulates namespaces.

Each outcome carries `ingest_cached: true/false` on cache-mode runs; the
report records `chunk_turns`, the extraction approach, and (per question)
the gate health of the (possibly cached) graph it retrieved from.

## Reader pinning (M5, #1525)

The reader model + prompt are **pinned constants for the run**: the code
default (`READER_MODEL` in `tools/longmem_eval/reader.py`) is
`deepseek:deepseek-v4-flash` — the model the V2 runs actually used, on the
transport the #8486 ruling names — so a default-config run is a pinned run.
(#8486, 2026-11-07: the pin named `openrouter:deepseek/…`, and the box the
credential audit was taken on had no `OPENROUTER_API_KEY`, so the *default*
raised at the named-provider check before loading a question and a run there
needed an override — which records
`reader_pinned: false`. The model is unchanged; the transport moved, and with it
the request shape: the direct DeepSeek lane is served by
`_ThinkingDisabledTransport`, so every default request also carries
`thinking:{"type":"disabled"}`. ⛔ That is selected by the ROUTED PROVIDER'S KEY
ENV, not by the model id (`THINKING_BY_DEFAULT_KEY_ENVS = {"DEEPSEEK_API_KEY"}`):
re-pointing the SAME model at `openrouter:` drops the guard, so the request no
longer carries the field. Whether an empty answer follows depends on that route
reasoning by default — the starved-answer measurement (11,352 prompt tokens, 500
completion tokens, `content=''`, recorded `valid: True`, scored 0) is on
`api.deepseek.com`, NOT on OpenRouter, and that difference is exactly why this
pin names the transport as well as the model.)
The prompt constants
(`_SYSTEM_PROMPT`, `_TYPE_FRAGMENTS`) live in the same module. Every report
records the reader's resolved identity + the verbatim prompt in its
methodology (`reader_model_spec`, `reader_provider`, `reader_pinned`,
`reader_system_prompt`, `reader_type_fragments`) — cross-cell/cross-run
reader drift is visible, never silent.

Run cells must **not** override `TORTOISE_LME_READER_MODEL` (or set it
exactly to `READER_MODEL`); an override is recorded (`reader_pinned=false`)
and warned on stderr. Verify after each cell:

```bash
jq '.methodology | {reader_model_spec, reader_pinned, reader_system_prompt, reader_type_fragments}' <report>
```

shows `reader_pinned: true` and identical values across the three cell
reports (pilot → 500-Q → confirmation).

## Temporal/recency (R5, #1544)

Temporal-reasoning (TR) questions get a distinct retrieval path, default-ON
for the TR category and completely inert for every other question type
(non-TR path is byte-identical to pre-R5 — baseline isolation, M8):

* **Events in the TR pool** — the retrieval pool is the point + event
  union (E2E-4's "no point-only filter"): dated `:Event` nodes
  (eventKind `lmeHaystackSession`, one per dated haystack session,
  `startedAt == haystack_dates[si]`, `sessionId == dataset sid`) join the
  point hits, merged by RRF score with a deterministic id tiebreak. The
  v2 leg's payload events (core:occurrence etc.) ride the same union with
  `startedAt` from their payload/session date (E1 #1533 dependency —
  landed).
* **Recency date weight in RRF** — the engine's `rrf_fusion` caller
  (`tortoise_fts_query`) accepts an optional recency multiplier
  (`recency_field` / `recency_boost`): a rank-based percentile (newest
  → 1.0, oldest → 0.0, undated → 0.0 — parsed via the existing
  `_created_sort_key`, mixed ISO/epoch safe) multiplies each doc's RRF
  score by `(1 + boost × factor)`. Default-off → byte-identical for every
  pre-R5 caller. On the eval graph points carry `createdAt := session_date`
  (sentinel `1970-01-01T00:00:00Z` for undated sessions — deterministic-
  oldest, never the server default now), so the weight ranks by session
  date.
* **TR-constraint detection → time-window filter** — `detect_time_constraint`
  classifies the TR question text: `interval` ("between … and …", ISO or
  Month-day with the question's year) and `recency` ("N days/weeks/months
  ago", "last N …") produce a hard window filter on the annotated
  session_dates BEFORE truncation — session_recall@k measures the
  in-window pool. `ordering` ("how many days", "how long", "when did",
  bare "ago" with no bound) applies no filter — the question needs the
  full dated set. Defensive rule: when the filter would empty the dated
  pool, the unfiltered pool is kept (the reader is never starved into
  abstention), recorded per question as `tr_window_fallback`.
* **Time-ascending rendering** — the TR reader context renders dated hits
  in ascending session_date order (dated first, undated last; stable
  within a date). Recall metrics keep retrieval order — they measure
  retrieval, not rendering.
* **TR top_k cap (20→12)** — TR context items are capped at `tr_top_k`
  (the transcript-flood control; R1's per-session chunk cap is the
  complementary flood control).

Knobs (recorded in the report methodology — same provenance as `top_k` /
`ks`):

| Flag | Default | Meaning |
|---|---|---|
| `--tr-top-k` | 12 | TR context item cap (20→12) |
| `--tr-date-weight` | 0.5 | RRF recency multiplier strength (0.0 off) |
| `--no-tr-events` | off | exclude the events timeline from the TR pool |

Per-question outcomes carry `tr_constraint` (the detected kind, TR only)
and `tr_window_fallback` (whether the window filter fell back). The run
protocol step-2/6 knob sweeps should cover `tr_date_weight ∈ {0.0, 0.5,
1.0}` and `tr_top_k ∈ {8, 12, 16}` on the TR subset.

> ⛔ **E1 dependency note**: the v2 leg's payload-event dating
> (`startedAt` on core:occurrence events) requires the E1 (#1533)
> `session_date` kwarg on `extract_session_v2` — landed; without it, v2
> events keep the server default and the dated timeline surface is
> exercised via the deterministic leg's `lmeHaystackSession` events only.
