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
run_entities.py        mechanism A (two legs)
run_relations.py       mechanism B (four legs)
run_constraints.py     mechanism C (three legs)
run_weaken.py          mechanism D (two legs)
common.py              one Jev call shape, one scorer, two failure classes
repeat.py              run the headline legs N times (Jev is not deterministic)
score.py               aggregate table over everything under res/
res/                   a RUN's output (written by the runners, not committed)
```

## Running it

```bash
cd evals/business-mapping
python3 run_entities.py && python3 run_relations.py \
  && python3 run_constraints.py && python3 run_weaken.py && python3 score.py
python3 repeat.py 3          # variance, and which items flip
```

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
