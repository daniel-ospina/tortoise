---
title: "Capstone #11935 — Scored Reasoning-Loop Evidence (L1-L7)"
type: evidence
domain: platform
doc_status: active
created: 2026-12-12
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: tortoise-reasoning, tortoise-ep, tortoise-value-layer
aboutObjects: "#11934, #11935, #15988, #15985"
governingAgreement: "#11934"
---

# Capstone `#11935` — Scored Reasoning-Loop Evidence (`L1–L7`)

Scored end-to-end execution of the `#11935` reasoning-loop capstone (epic `#11934`) against `main` @ `57d4984fa66a049623c38b205d0c83dcf755616a` (strictly post-merge of pre-registration PR `#15988`).

- **Pre-registration SHA (`prereg_sha`):** `57d4984fa66a049623c38b205d0c83dcf755616a` (PR `#15988`)
- **Pre-registration document SHA-256:** `28bfb2ae72555daa69d52fbc682f68611bbad882d6e31f63f18e5b7670a92bce`
- **Scored run SHA (`run_sha`):** `57d4984fa66a049623c38b205d0c83dcf755616a`
- **Artifacts:** [`capstone-57d4984f.log`](./capstone-57d4984f.log) · [`capstone-57d4984f.json`](./capstone-57d4984f.json)
- **External network keys used:** `false` (hermetic throwaway embedded graph + JSONL event journal)
- **Overall verdict:** **7/7 GREEN** (`ordering: ORDERED`)

## Scored Verdict Table

| Criterion | Metric | Result | Bar | Verdict | Key Measured Output |
|---|---|---|---|---|---|
| **L1** | `impl_up_and_nand_down_delta` | `2/2` | `>= 0.1` | **GREEN** | `IMPL` `0.500 -> 0.650167` (`+0.150167`), `NAND` `0.500 -> 0.141501` (`-0.358499`) |
| **L2** | `decision_table_total_cells` | `576/576` | `== 576` | **GREEN** | `540` live + `36` abstract cells, `0` unhandled, `0` ambiguous |
| **L3** | `read_legs_excluding_retired` | `5/5` | `== 5` | **GREEN** | Search (`1`), retrieval (`latest`/`listed`/`live`), EP factors (`size=2`, live present), ranking (`new_rank=1`, superseded non-participating), audit (`naming_retired=0`, `issues=1` — see note) |
| **L4** | `cascade_and_honest_denominator_invariants` | `3/3` | `== 3` | **GREEN** | 4-level cascade (`met=0.507701`, `unmet=0.492288`), 6-level census (`graph_live_claims=7`, `ep_reachable_claims=7` at `max_hops=2`), retired exclusion (`2 -> 2`) |
| **L5** | `target_revision_invalidation_and_rederivation` | `3/3` | `== 3` | **GREEN** | Retracted under `target-revised`, re-derived `unmet` at `threshold=8.0` (`posterior=0.349833`) |
| **L6** | `rebuild_all_derived_prop_parity_rows` | `4/4` | `== 4` | **GREEN** | Exact byte-for-byte derived-property parity after `rebuild_all` on `L1`, `L3`, `L4`, `L5` (pre-existing `#15985` reported, not absorbed) |
| **L7** | `explain_surface_names_reading_target_comparison` | `4/4` | `== 4` | **GREEN** | `l1-green`, `l3-flipped`, `l5-rederived`, `l6-rebuilt` all name reading, target, and comparison |

`naming_retired=0` is the leg's bar (no read names the retired claim). The same
audit record also carries `issues=1`, which is **not** a retired-claim sighting
and does **not** enter the bar: it is a `severity="low"`, `legacy=True`
`missing_sourceKind` finding on the throwaway graph's synthetic L3 evidence point
(no point-level `sourceKind` and no `extractedFrom` provenance — the documented
pre-`#398` tier of that check, `tortoise/audit.py::_record("missing_sourceKind")`).
Stated because an unexplained non-zero in a published artifact is the one datum a
reader cannot adjudicate.

## Reproduction & Verification

Run locally with zero external network keys:

```bash
TORTOISE_TEST_CARVE_OUT=1 uv run pytest \
  tests/test_11935_capstone_prereg_contract.py \
  tests/test_11935_reasoning_loop_capstone.py -v -p no:cacheprovider

uv run python tools/capstone_reasoning_loop.py check \
  docs/evidence/11935-capstone/capstone-57d4984f.log \
  --require-green --check-ordering

# Pre-merge on the publishing branch, the scored log has no add-commit on
# `origin/main` yet, so point the ordering check at the head that carries it.
# (This is the form the publishing PR body used.)
uv run python tools/capstone_reasoning_loop.py check \
  docs/evidence/11935-capstone/capstone-57d4984f.log \
  --require-green --check-ordering --base-ref HEAD
```

A **shallow** clone — the fleet's linked worktrees are shallow — makes **both**
forms above print `ORDERING: UNPROVABLE` and exit `3`, changing nothing, because
the gate refuses to answer an ancestry question at all in that state
(`tools/capstone_reasoning_loop.py::_is_shallow`). The ancestry itself may well
be resolvable (`git merge-base --is-ancestor <prereg> HEAD` can exit `0`); the
refusal is a blanket guard, not a per-commit finding. Run
`git fetch --unshallow` and re-run. `UNPROVABLE` is not a pass.
