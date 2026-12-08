## The assigned failure is FIXED. The remaining red is base-owned, and no bounded fix exists — measured, not assumed.

### `docs` — FIXED ✅

The failure I was dispatched for was `tools/bridge_table.py --check` →
`UNMAPPED registry tool (no destination recorded): tortoise_choices`, reproduced byte-identically on
`origin/main@261feb0411`.

Adopting main forward fixed it: this head carries `#15530` (`de7606576380`), which records the 28th
door's bridge **and** rename destinations plus the interdependent surface docs. All seven `docs` legs
now pass, measured locally and then **in CI**:

```
bridge_table.py --check          PASS      mcp_rename_table.py --check      PASS
sdk_surface.py --check           PASS      substrate_map_check.py --check   PASS
problem_map_check.py --check     PASS      test_design_map_check.py         PASS
findings_ledger_check.py --check PASS
```

`docs` = **success** at `e4922523a91c`.

### `test (f)` — base-owned, and the repo's own instrument says so

`record-review.sh --check-carry 15564` returns **`red-base-owned`**:

> ⛔ (#3440) `e4922523a91c…` is RED, and **every red group ALSO reproduces on the base** `de7606576380…`
> — so this is **BASE-OWNED, not this PR's**. You are accepting: `github-actions|test (f)`.
> The record DOES cover the artifact that would merge … so nothing here is stale and no review is owed.

Its content is `tests/test_tool_risk_tiers.py` ×3 (`54 vs 55`, `109 vs 110`, and `tortoise_choices`
appearing in the write set). This diff touches zero files the census reads.

### Why no bounded repair was added here — the measurement

I tried the obvious bounded fix and **measured that it does not exist**, so I reverted it rather than
add a duplicate (#15556 is the recorded anti-duplication incident; a sixth copy of this fix is the
failure mode, not the fix):

- Adopting `#15567`'s two **fast-file** changes (`tortoise/tool_registry.py`, the census test) makes
  `tests/test_tool_risk_tiers.py` pass **completely** — verified.
- But touching `tests/` makes the selector run `test-slow (a..e)`, which a docs-only diff skips. Those
  are red on the **`#15554` target re-cut**, not on anything here:

  ```
  AssertionError: canonical-mcp-tools.md says the surface is NOW 27 advertised tools;
                  config/surface-manifest.yml derives counts.tools = 28          assert [27] == [28]
  AssertionError: the live surface is 28 MCP / 40 SDK, not the approved 27 / 40  assert (28, 40) == (27, 40)
  ```

  So the "fix" trades **one** base red for **five**. Reverted; the branch is back at the reviewed head.

### What actually unblocks this — and the fleet

Main's red cluster is one root: **the owner-approved 28th door (`#15540`, 2026-12-07) was registered in
`TOOL_REGISTRY` but the canonical doc's recorded target was never re-cut 27 → 28.** The rail cannot be
walked around — it exempts base-owned reds only on workflows no PR can run (`TREE_REDS_BASEOWNED`), and
`test (f)`/`test-slow` are PR-triggered. So **the PR that lands must be the complete repair.**

The designated vehicle is **#15554**. I did **not** take it over, deliberately:

- it is 18 files / 10 commits and **CONFLICTING** on 4 files (`#15530` already re-did the bridge/rename
  bookkeeping, so its version of those is superseded);
- its worktree `/home/cmux/tortoise/.worktrees/prd-15554` holds **another lane's uncommitted work**
  (2 dirty files) — the ON RESUME rule forbids absorbing or discarding it;
- it edits the **owner-gated** canonical surface doc, where a wrong word is a P0.

### What I did push forward instead

**#15567** now carries `b6739e1`, which regenerates the two generated tables its risk-tier change made
stale (`docs/product/bridge-table.md`, `docs/product/mcp-rename-table.md`). That was its own `docs` red
and it is now green. It also has a cycle-1 fresh-context review verdict on record: the tier change is
**factually correct** (`retire` → `_delete_operators` → `sdk._delete_point` → `DETACH DELETE`), the
census deletion loses **no reachable coverage** (arrival is graded by `test_surface_manifest.py`'s
`live == counts`, `surface-guard.py`'s growth pin, and `test_the_retired_block_matches_the_declaration`
— each demonstrated by a mutant that reddens it), and the replacement assertion bites. It still needs
#15554 to land.

### State of this PR

| | |
|---|---|
| review | **valid at this head** — fresh-context `NO ISSUES FOUND`, evidence `comment:7511134578` |
| `docs` | **success** |
| `test (f)` | **base red**, certified base-owned by `record-review.sh` itself |
| merge | blocked by the rail on the base red, correctly, until the target re-cut lands |
