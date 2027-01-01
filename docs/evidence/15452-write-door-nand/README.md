---
title: "#15452 — the write door's NAND announcement, measured (probe + per-class rate)"
type: evidence
domain: platform
doc_status: live
created: 2026-12-06
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, write door, NAND operators, lexical contradiction rule
aboutObjects: "#15452, #14924, connections.stored.contradicts, docs/evidence/14911-nand-audit/nand-classification.json"
ownedBy: epistemic-team
---

# #15452 — the write door's NAND announcement, measured

Two numbers, two directions, one population. Everything here is a re-run of a
shipped rule — no model, no fixture, no new guard (the owner's ruling is against
enforcement bloat, so the proof is the probe and a re-measured rate).

## 1. The probe, through the door (the issue's own reproduction)

`probe.py` seeds four stored claims, two of which share a 4+ character token with
the probe (the other two are there so the scan is a real one, and neither is a
candidate) — one of the two (`"…was not written to the Postgres record"`) marked
negative — then writes the issue's probe, then writes a genuine stated opposition.

```bash
uri="$(uv run python tools/test_lane.py uri)" && eval "$uri"
uv run python docs/evidence/15452-write-door-nand/probe.py --namespace after-1
```

`--namespace` is load-bearing: the door scans `:Point` rows in the graph, so two
runs sharing a namespace scan each other's seeds and the second run's counts
describe a different population. Both legs below ran on a namespace of their own
(`rows_scanned=4` in both).

**Before** (`8af6e1845c` — the base `#15453` forked from: a tree that predates the
fix. ⛔ Cite the sha, never `HEAD~N` — the offset moves with every commit added
here, and after merge `HEAD~1` on `main` is an unrelated commit. `8af6e1845c` is
not THIS branch's fork point: this branch sits on `origin/main` and carries the
review commits, so `git merge-base HEAD origin/main` is later. The sha is named
because it is the last convenient pre-fix tree on `main`'s history — it IS an
ancestor of this head, which is why the `git worktree add` recipe below works):

```text
namespace=before-…  rows_scanned=4
PROBE responds with contradicts = [{"candidate": "1a24c59ac26-…", "score": 2,
  "matched_input": "written",
  "reason": "2 shared term(s) with 'written'; one side is marked negative and the other is not",
  "relation": "NAND"}]
PROBE supports = [["IMPL", "2 shared term(s) with 'written'"]]
STATED OPPOSITION contradicts = [{"candidate": "…", "score": 3,
  "reason": "3 shared term(s) with 'written'; one side is marked negative and the other is not",
  "relation": "NAND"}]
```

**After** (this tree):

```text
namespace=after-…  rows_scanned=4
PROBE responds with contradicts = []
PROBE supports = [["IMPL", "2 shared term(s) with 'written'; a shared-term candidate — IMPL is the default link to consider, neither side asserts it"], …]
STATED OPPOSITION contradicts = [{"candidate": "…", "score": 3,
  "reason": "3 shared term(s) with 'written'; one side refutes the other with the SAME remaining claim",
  "relation": "NAND"}]
```

The issue's hosted run reported **three** such rows because its graph held three
rows that happened to carry a marker; this reproduction holds one. The
mechanism, the reason string and the `relation: "NAND"` are the same.

## 2. The rate on #14924's population, per class

The audit population is `docs/evidence/14911-nand-audit/nand-classification.json`
(94 counted NAND operators, `source=dispatch`, both runs, carrying the audit's
own class per row). `replay_rate.py` feeds each row's `(a, b)` to
`TortoiseSDK._connection_report` with `b` as the stored row, and counts the rows
the door announces as `relation: NAND`:

```bash
uv run python docs/evidence/15452-write-door-nand/replay_rate.py
# and, from a checkout of the tree BEFORE this change (the sha, not HEAD~N):
#   git worktree add --detach /tmp/t15452-before 8af6e1845c
#   cd /tmp/t15452-before && uv run python \
#       /home/cmux/tortoise/.worktrees/15452-nand/docs/evidence/15452-write-door-nand/replay_rate.py \
#       --repo /tmp/t15452-before
```

| class | before | after |
|---|---|---|
| (a) stated alternative | 3 / 4 | 0 / 4 |
| (c) spurious | 49 / 90 | **0 / 90** |
| **total** | **52 / 94** | **0 / 94** |

Per tier, before → after: `T-mitigation` 9/10 → 0/10, `T-cross-document` 9/15 → 0/15,
`T-alias` 3/8 → 0/8, `T-cross-paragraph` 7/11 → 0/11, `T-portfolio-reuse` 4/5 → 0/5,
`T-same-name-different-parent` 4/6 → 0/6, `T-nand` 8/20 → 0/20, `T-easy` 2/3 → 0/3,
`T-cross-sentence` 3/6 → 0/6, `T-enrich` 3/9 → 0/9, `T-evidence-ordering` 0/1 → 0/1.

⛔ **The `0/4` on class (a) IS a loss this change makes for THIS arm, and it is
deliberate.** The three class-(a) announcements the door used to make came from
the marker XOR being removed — i.e. from the rule the owner's ruling outlaws — so
removing them is the ruling's cost, not an accident. For the SHIPPED SEAM the same
silence is pre-existing rather than introduced: `#14924` §0(b) replayed these same
94 rows through `main`'s triage arm (`question_scope` → `triage_pairs`) and got
`held` for **all 94**, including all 20 `T-nand` rows, because the model rung that
would decide them is landed **off** (`TORTOISE_S3_DISPATCH_JEV`).

⛔ And the door's rule is **not the seam's predicate** — do not read the two rates
as parity. The seam compares `answer` sets (`tokens − subject_vocab −
ANSWER_FILLER`), because a scope already knows both sides share a subject; the door
has no subject vocabulary and compares the FULL statements, so it is stricter.
Measured divergence: *"Renewal is replaceable"* / *"The Acme renewal is not
replaceable"* is `contradiction` inside a scope and `False` at the door. Two named
recall gaps are **left open rather than papered over** — the first follows from that
strictness, the second from the ordered comparison the door uses (`#17918`):

- a contest stated with extra content on one side (`…causes deadline slips in
  checkout` / `…does not cause deadline slips`) does not localise.
- a contest whose remainders hold the SAME tokens in a different order does not
  localise (`#17918`): the remainders are compared IN ORDER, because a token bag
  cannot see which side is the subject and which the object — *"Red is the right
  palette"* / *"The right palette is not red"* is `(False, frozenset())`. The
  ordered comparison is what stops a reversed-role pair (*"Alice does supervise
  Bob"* / *"Bob does not supervise Alice"*) from being announced as a NAND.

✅ The OTHER gap this section carried — contractions — is now CLOSED, and by the fix
this paragraph named rather than by a drive-by: `#15645` expands contractions in the
SHARED tokeniser (`CONTRACTIONS` + the general `n't` arm, applied by `_tokenise`, which
feeds `_content_tokens`), so `can't` is `can · not` for every cue consumer instead of
one opaque token. Measured at that head: `stated_opposition("the battery can't be
replaced", "the battery can be replaced")` is `(True, {'not'})` — it was
`(False, frozenset())`. The same holds for `isn't` / `hasn't` / `didn't` (measured) and
for the typographic apostrophe (`can’t`), which is folded to `'` before tokenising.

Recall for a contradiction stated with DIFFERENT vocabulary is the model leg's, and
it is landed off. That gap is recorded at `#14924`, and nothing here closes it.

The audit's classifier has no class `(d)` (`constraint_derived`) populated in this
artifact, so nothing here says anything about constraint-derived incompatibility —
that class is declared in `classify_nand.py` and waits on a corpus tier that
declares a constraint (`#14924` §7 Q6).
