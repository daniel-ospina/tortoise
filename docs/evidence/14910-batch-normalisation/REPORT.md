# `#14910` stages 1 + 2 — acceptance, measured

**Branch:** `feat/14910-integration-12` · **Stages 3 and 4 are NOT in this
change** (type-dispatched connection search, and the admission test) — see the
PR body.

**Method.** Every number below is read back **from the graph** (or, for the
clustering question, from the stage-1 planner), by
`run_cases.py` in this directory. Each case gets its OWN temporary embedded
store, so no case can see another's nodes and `live-v5` is never opened. The run
is repeated against the **branch point** (`1d1debcf7a66`) with
`PYTHONPATH` pinned to a worktree of that commit, so the "before" column is a
measurement and not a recollection.

```bash
# after
uv run python docs/evidence/14910-batch-normalisation/run_cases.py

# before (a worktree of the parent commit + a copy of the same script)
PYTHONPATH=/tmp/pre14910 uv run python run_cases.py
```

⛔ **One honesty note about the "before" column.** The pre-fix tree has no
`tortoise/batch_normalise.py`, so an editable-install finder resolves that ONE
module from the new tree even under `PYTHONPATH=/tmp/pre14910`
(`tortoise`, `tortoise.sdk` and `tortoise.extractor_v2` all resolve from the pre
tree — verified). The `login_guard` case therefore reports **identical numbers
in both columns**, and that is not a measurement of a fix: there is no pre-fix
implementation of the guard to measure. Its row is marked accordingly.

| case | before (`1d1debcf7a66`) | after | verdict |
|---|---|---|---|
| **both-new**: "feature X belongs to product Y", neither exists | `Objects = ["Product Y", "login"]`, `hasPart = [["Product Y","hasPart","login"]]` | **identical** | ⚠️ **already correct before this change** — this acceptance case was never the defect, and the change must not (and does not) regress it |
| **alias**: `Acme` / `Acme Corp` in one document | `["Acme", "Acme Corp"]` → **2 nodes** | `["Acme Corp"]` → **1 node** | ✅ the defect, measured |
| **`login` guard**: two products, one `login` each | *(no stage-1 code existed; not measurable)* | same parent → **1** cluster; different parents → **2** clusters; store binding → `create` + `store_scope_refusals = 1` | ✅ parent-scoped, not global similarity |
| **NOOP** (same fact + same source) | n/a (no outcome vocabulary) | `outcome = "noop"`, `sources_attached = 0`, sources unchanged | ✅ nothing written |
| **source attach** (same fact, NEW source), node-count invariance | `Points = 1 → 1`, sources `= 1` — the second document's source **never reached the claim** | `Points = 1 → 1` (**unchanged**), sources `1 → 2`, `sources_attached = 1`, `outcome = "attach_source"` | ✅ the +0 nodes / +1 source acceptance |

Raw output: `post-run.json` / `pre-run.json` in this directory.

## What the guard actually protects against, in numbers

The pre-fix store-binding ladder matches on `(name, kind)` alone
(`extractor_v2._find_existing_entity`), so a batch mention of Product B's `login`
binds Product A's existing `login` node. Stage 1 compares the DECLARED container
first: with `store = [{id: obj_login_a, name: login, scope: [Product A]}]` and the
mention scoped to `Product B`, the candidate is **not offered**
(`store_scope_refusals = 1`) and the decision is `create` — so the two features
stay two entities.

An UNKNOWN container (the v2 lane's S3 entity rows are `{id, name, kind}` only)
refuses nothing, and the module says so rather than implying coverage it has not
got: a candidate's parent has to reach the row for the guard to bite there.
That is stage 3's candidate generation (it owns type/domain-range dispatch), and
it is recorded as a residual rather than papered over.

## The JEV band, and what escalates

Stage 1's store binding is `#14398`'s ladder, and every rung is named on the
record (`rung`):

1. **band** — evidence `>= 0.95` (folded-name equality, or an alias the merge
   RECORDED in `aliases[]`) → `reuse`; `< 0.50` → `create`. No model call.
2. **JEV closed choice** (`rung = "jev"`) — the ambiguous band, offered set =
   the bounded candidate ids **plus the literal `create`**, so the model cannot
   invent an id. Asked `CHOICE_ROUNDS = 3` times; `CHOICE_AGREE = 2` is required.
   This is `s2_decision_seam.classify_tail` — a consumer of the existing seam,
   not a second decision path.
3. **escalate** (`rung = "escalated"`) — no self-consistent answer → the caller's
   `escalate` callable. In the extractor this rung is **`resolve_entities` phase
   2** (D3), which already carries the bounded candidate table, the strict JSON
   contract and the validation; stage 1 therefore runs BEFORE D3 and leaves an
   ambiguous cluster **un-normalised** for it.
4. **AX outcome** — still nothing → the cluster is `held` and *reported*, never
   guessed. `held` in stage 1 means **not normalised**, never **not created**.

⛔ A legal-form match alone (`Acme` vs `Acme Corporation`, evidence `0.90`) is a
CANDIDATE, not a binding: the two can be different legal entities, so it lands in
the choice band. Without a decider the deterministic result is `held`, which
leaves D3 — the pass that owns the store binding — to decide. Making stage 1
bind on it would be a second decision path for D3's question, which the
`#14910` contradiction test forbids.
