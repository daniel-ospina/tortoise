## Cannot land yet: the rail refuses on a base-owned red, and the repair is split across PRs such that none can go green

I ran the land rail at the live head `92b95287d1dad4c149b5f98a6f0c2873e390062d`. It refused, and the
refusal is correct. Recording the measurement so the next actor does not have to re-derive it.

### `admin-merge.sh 15564` — the verdict

```
RED — 2 code-measuring check(s) FAIL on '92b95287d1dad4c149b5f98a6f0c2873e390062d' (of 57 measured, pending 0)
   • test (f) — workflow 'Python CI' — event 'pull_request' — failure
   • docs     — workflow 'CI'         — event 'pull_request' — failure
BASE CONTEXT: RED — 8 code-measuring check(s) FAIL on 'main' (261feb04116f…) (of 78 measured, pending 3)
No evidence was posted and no merge attempted.
```

Both reds reproduce locally in this worktree and both are base-owned:

- `uv run python tools/bridge_table.py` → `UNMAPPED registry tool (no destination recorded): tortoise_choices`, exit 1
- `uv run pytest tests/test_tool_risk_tiers.py` → `3 failed, 28 passed` — every failure is
  `'tortoise_choices'` missing from the hard-coded census (`assert 55 == 54`)

This PR's diff is still 4 files, all under `docs/benchmarks/` and `docs/evidence/`. Nothing here can
produce either red.

### Why "just fix it here" is not available

The two reds are not independent edits. Adding the `tortoise_choices` `DESTINATION` row to
`tools/bridge_table.py` regenerates `docs/product/bridge-table.md`, which the row-shaped pins in
`tests/test_bridge_table.py` (`test_part_b_line_numbers_point_at_the_right_tool`,
`test_part_d_rendered_cells_are_pinned_to_the_recomputation`, …) and `tests/test_surface_manifest.py`
re-assert by line number. That is why every PR that carries the row is ~23 files, not 2. Making this
docs PR's tree green therefore means importing the whole surface repair — which is another lane's
work, not this one's.

### The stronger finding: no single open PR's tree can be green

Current main (`261feb04`) is red across **seven** test files, in **four independent pin families**.
Coverage of those families by the open repair PRs:

| PR | bridge_table | mcp_rename | surface_manifest | 11609_door | 13036_capstone | docs/bridge-table.md | risk_tiers | session_schema |
|---|---|---|---|---|---|---|---|---|
| #15565 | X | X | X | X | X | X | · | · |
| #15554 | X | X | X | X | X | X | · | · |
| #15544 | X | X | X | X | X | X | · | · |
| #15520 | · | X | X | X | X | X | X | · |
| #15514 | X | X | X | X | X | X | · | · |
| #15566 | X | · | X | · | · | X | · | · |
| #15567 | · | · | X | · | · | · | X | · |
| #15572 | · | · | · | · | X | · | · | · |
| #15561 | · | · | · | · | · | · | · | X |

No row is complete. Six separate PRs carry the same 6-of-8 surface repair (that duplication is itself
worth a look), and **`tests/test_session_schema_3554.py` is touched by only #15561/#15527, neither of
which touches any surface pin** — so a surface-repair PR keeps the `session_schema` red from the base,
and the `session_schema` PR keeps every surface red from the base. The rail requires *this PR's tree*
to be green (`admin-merge: ✗ BLOCK — THE TREE THIS PR PRODUCES IS RED`), so **the set has no valid
landing order**.

### What actually unblocks this PR

My tree fails **only** `docs` and `test (f)`. Once main carries the bridge-table row and the
`tortoise_choices` risk-tier census, this PR's own checks go green on a re-run and the rail passes.

So the unblock is: someone lands the surface repair (#15565 / #15554 / #15514 carry it) **and** the
risk-tier census (#15567) on main. `#15514` currently has no failing code check (only
`ai-review-gate`, which clears by recording) and is the closest candidate.

I am deliberately **not** adding an eighth copy of the surface repair here: #15556 is the recorded
incident for exactly that, and a seventh overlapping diff would collide with six in-flight ones.
