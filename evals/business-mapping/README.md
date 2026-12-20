# biz — evaluating how a BUSINESS is mapped into the graph

An evaluation suite for the step before reasoning: turning statements about a business into
**entities**, **declared relations**, and **business-logic constraints** — and then deciding when two
statements about the same business cannot both be true.

This directory IS the committed fixture. The suite is a set of JSON files with
hand-written labels and a stated rationale per label; the mechanisms are separate, swappable scripts
that read them. Nothing here writes to the checkout it reads.

⛔ **WHAT THIS SUITE MEASURES, AND WHAT IT DOES NOT.** It measures the BUSINESS MAPPING — the
entities, the declared relations with direction and cardinality, and the labels' stated sources of
truth. It does **not** measure the shipped arithmetic: `run_constraints.py` re-implements the
capacity/sumBound leg against its own period/currency regexes and imports nothing from `tortoise/`,
so a defect in `tortoise/constraint_incompatibility.py` cannot red here (`#14924` review F6).
`evals/claim-relations` is the suite that imports and calls the shipped `check_pair`.

```text
evals/                 the suite (the artefact of record — labels live here, nowhere else)
  01-entities.json       35 items  which KIND is this mention?
  02-relations.json      30 items  which declared relation, which way, how many?
  03-constraints.json    25 items  do two statements conflict under a declared business rule?
  04-weakening.json       8 items  which part of an argument does an attacker attack?
  05-spine-kind-precision.json  89 items  Business Spine kind hygiene (#16987)
run_entities.py        mechanism A (two legs)
run_relations.py       mechanism B (four legs)
run_constraints.py     mechanism C (three legs)
run_weaken.py          mechanism D (two legs)
common.py              one Jev call shape, one scorer, two failure classes
repeat.py              run the headline legs N times (Jev is not deterministic)
score_spine_kind_precision.py  offline scorer for 05 (deterministic, no Jev key)
score.py               aggregate table over everything under res/
res/                   a RUN's output (written by the runners, not committed)
```

## Running it

```bash
cd evals/business-mapping
python3 run_entities.py && python3 run_relations.py \
  && python3 run_constraints.py && python3 run_weaken.py && python3 score.py
python3 repeat.py 3          # variance, and which items flip
uv run python evals/business-mapping/score_spine_kind_precision.py
```

The `05` fixture and scorer are offline: they exercise
`tortoise.spine_kind_hygiene.apply_spine_kind_hygiene` directly (zero LLM calls,
zero keys) and exit 0 only when Business Spine false positives are 0% and
positive-entity recall is 100%. `--core-only` grades against the core-only
universe (the `dev` pack's `dev:code` is absent): code symbols must drop as
`code_symbol_no_declared_kind` — never minted into a Business Spine kind and
never into a kind the universe does not declare. The `session_phrase` items
carry `want_action: "defer"`: a deictic phrase (`"the pause fix"`) is a
semantic judgment the deterministic guard must not make (three review rounds
measured its over-drop), so they are excluded from this scorer's pass/fail and
kept in the fixture for #16175's extractor optimization loop / #15903.

Requires `~/.pi/agent/jev-config.json` (endpoint, model, key) and `PyYAML`. `run_relations.py` reads
`packs/*/manifest.yaml` from the Tortoise checkout — set `TORTOISE_REPO` to point it elsewhere.

## The eval-file contract

Every eval file carries, at the top level:

| key | what it must say |
|---|---|
| `title` | one line, human |
| `description` | what the items are and how they are shaped (wordings per case, bands, edge cases) |
| `question` | the one question the section answers, in one sentence |
| `failure_means` | what a wrong label costs downstream — the reason the section exists |
| `label_schema` | every legal label, with the meaning that makes it choosable |
| `source_of_truth` | **per label**, where the label comes from: an ontology section, a pack declaration, or an explicit statement that no declared home exists |
| `bands` | `clear` / `near` / `trap` / `arguable` — what each band promises about the label |

and per item: `id`, `case` (items sharing a case are different wordings of one thing), `band`,
the text (and the span, for entities), `want`, `why` (the one-sentence defence), and
`arguable`/`also` when two answers are defensible.

## Label discipline

1. **One sentence per label.** If the defence needs a paragraph, the label is not understood yet.
2. **A case is written 2–3 ways.** A mechanism cannot pass by matching one phrasing.
3. **The discriminating half is the non-conflict half.** Half the constraint items *must not* fire;
   several are the same pair with one number changed (`C-01` 20 seats / 25 people → conflict;
   `C-03` 30 seats / 25 people → nothing). A mechanism keyed on shape rather than on arithmetic
   fails exactly there.
4. **`arguable: true` means two defensible answers, both stated.** Such items are **excluded** from
   the false-assertion and false-abstention counts and reported separately — taking the other
   defensible answer is not an error, and scoring it as one is how a suite gets tuned to its author.
5. **A label whose declared home does not exist is marked as such in `source_of_truth`** rather than
   quietly mapped. `budgetCommitment` and `policyStandard` are the live cases — each item carries its
   own `source_of_truth`, so the marking travels with the label.
6. **The scorer counts two failure classes apart**, because they cost different things:
   *false assertion* (a positive decision where the label is `nothing` — the fragility cost) and
   *false abstention* (`nothing` where the label is a clear positive — the uselessness cost).
   A third count, *wrong label*, covers everything that is neither.

## Current measured state

Headline, over 2–5 passes per leg (`repeat.py`). ⛔ There is no committed report to point at: the
per-leg contrast and the variance come from RE-RUNNING `repeat.py` and reading the rows it writes to
`res/` (a run's output, not an artifact of this directory). The figures below are the committed
reading; re-derive them rather than trusting them.

| section | best leg | result | false assertion | false abstention |
|---|---|---|---|---|
| A entities | `plain` | 34/35 (97%) | 0 | 0 |
| B relations | `openD` | 28–29/30 (93–97%) predicate · direction **14/14** · combined 28–29/30 | 0 | 0 |
| C constraints | `decl` | 25/25 (100%) | 0 | 0 |
| D weakening | `struct` | 7/8 (88%) | 0 | 0 |

The two baselines that matter. On C, the same model asked for a verdict with **no** constraint
available scores **20–21/25** and misses the *same three arithmetic conflicts in every pass*; asked
with the constraint **in prose** it is no better (19–21/25) and additionally over-fires on the
non-conflict twins (`C-17` twice, `C-14` once over four passes). On B, letting the model decide the
direction of a relation scores **2–3/14** where resolving it from the declaration scores **14/14**,
taking the product metric (relation *and* direction right) from 50–53% to 93–97%.

## Production document extraction

Run from the repository root with the configured extractor provider and a new output folder.
The first invocation sends the 98 synthetic cases to the model and incurs usage charges.
Replay uses only saved outputs, the current fixtures and the local relation registry.

```bash
PYTHONPATH=. python evals/business-mapping/run_extractor.py --out .worktree-report/business-live
PYTHONPATH=. python evals/business-mapping/run_extractor.py --out .worktree-report/business-live --replay
```

Each case starts a fresh document with only its source sentences. The runner records the
final payload, validated relations, warnings, errors and usage. This isolates extraction
from existing graph context. It makes no claim about persistence or search. The summary
keeps all cases in the totals, separates explicit errors and lists expected predicates
missing from the current registry. An empty registry means every expected predicate is
missing. If the registry is unreadable, the runner marks that comparison incomplete and
still reports scores and metered cost. `positive hits` counts only scorable positive
labels — undeclared entity labels, value labels and `replace` are permanently unscored
and excluded from the denominator, while an errored scorable positive stays in it.
`metered USD` discloses when any case is unpriced (missing, null, or invalid `cost_usd`) or
partial (`cost_complete: false`), so the printed total is then a floor rather than a full
bill. Execution errors and incomplete comparisons cause a nonzero exit. A miss alone is
a measurement. Replay shows each result without changing
the saved files.

- Entity matches require the named span and its primary kind. Name matching folds case,
  whitespace and an initial “the”. The kind must match exactly, either bare or with its
  declared namespace. For a product, `product` and `product-strategy:product` both count.
  `core:product` is a miss. Values and the undeclared budget commitment are unscored.
  Alternate labels and paraphrases can miss. A negative hit means no matching named
  entity was emitted.
- Relation matches require the expected predicate between the named endpoints in the
  labeled direction. Symmetric and direction-inapplicable cases accept either order.
  A hit measures recall even if extra edges occur. Cardinality is declaration metadata
  and is outside this score. Negative hits measure absence of the tested edge.
- For constraints and weakening, a quote that exactly matches a full statement in the
  case after normalization identifies that point. Otherwise, the same point's claim
  content must match a full statement. A fragment alone earns no credit.
  A NAND between the two claims is evidence of conflict. For weakening,
  distinguish an attack on a premise or conclusion from MITIGATES on the inference.
  Replacement and absence of an anchored attack remain unscored. These measurements
  exclude injected rules, labels and gold facts. They do not certify the arithmetic
  or demonstrate that two claims are compatible.

For example, the sentence “Priya is a member of the platform team” can yield
two correct entities joined by a generic `related` edge. That is a relation miss.
