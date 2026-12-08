## Evidence: this is not one `docs` row — main is red on 7 test files across 4 pin families, and **no single repair PR can go green**

Adding measurement from a docs lane (`fix/15537`, PR #15564) that tried to land on this base. The
`docs` row in the issue body is the *first* pin this un-carried door broke, not the only one.

### Main at `261feb04116f` — the actual failing set

From the failing Python CI run on main, [`47969504683`](https://github.com/daniel-ospina/tortoise/actions/runs/47969504683)
(head `261feb04`, `push`, conclusion `failure`) — failing tests, grouped by file:

| file | fails | sample |
|---|---|---|
| `tests/test_bridge_table.py` | 19 | `test_destination_map_matches_registry`, `test_part_b_line_numbers_point_at_the_right_tool` |
| `tests/test_mcp_rename_table.py` | 6 | `test_part_a_covers_exactly_the_registry` |
| `tests/test_session_schema_3554.py` | 9 | `test_the_citation_scope_docstring_states_the_measured_count` |
| `tests/test_surface_manifest.py` | 3 | `test_the_live_surface_is_the_baseline_the_guard_froze` |
| `tests/test_tool_risk_tiers.py` | 3 | `assert 55 == 54` — `'tortoise_choices'` absent from the census |
| `tests/test_11609_door_retirement.py` | 1 | `live surface is 28, not 27` |
| `tests/test_13036_capstone_v2.py` | 2 | `live tool(s) with no V2 payload case: ['tortoise_choices']` |

`admin-merge.sh` reports main as **8 code-measuring checks FAIL** of 78 measured.

### The part that needs a decision: the repair PRs cannot be ordered into a landing sequence

`admin-merge.sh` refuses unless **the PR's own tree** is green
(`✗ BLOCK — THE TREE THIS PR PRODUCES IS RED`). A PR's tree is head merged into main, so a repair PR
inherits every base red it does not itself fix. Coverage of the four families across open PRs:

| PR | bridge_table + mcp_rename + surface_manifest + 11609 + 13036 + docs | risk_tiers | session_schema |
|---|---|---|---|
| #15565, #15554, #15544, #15514 | all six | · | · |
| #15520 | mcp_rename, surface_manifest, 11609, 13036, docs | X | · |
| #15567 | surface_manifest | X | · |
| #15561, #15527 | · | · | X |

- Six PRs carry the **same** 6-of-8 surface repair (a duplication issue in its own right).
- `tests/test_session_schema_3554.py` is touched by **only** #15561/#15527, and neither touches a
  surface pin → every surface PR keeps that red; the session-schema PR keeps all surface reds.
- `risk_tiers` is touched by only #15567/#15520.

So no row is complete, and **no ordering of the current set produces a PR whose tree is green**. This
is a deadlock, not a queue.

### Two ways out, for whoever owns the call

1. **One PR carries the union**: one of the 6-of-8 surface PRs also takes #15567's census and
   #15561's session-schema change. That makes exactly one green tree and the rest fall in behind.
2. **The audited override on the widest repair** (`AGENT_ADMIN_MERGE_OVERRIDE=1`), accepting that
   main stays red on the families it does not carry, then iterating. This is the deliberately-red-tree
   path the rail names — a consequence decision, not a lane's to take.

Closest to green today: **#15514** (no failing code check; only `ai-review-gate`, which clears by
recording a review).

I did not add another copy of the repair — #15556 is the recorded incident for exactly that, and there
are already six overlapping diffs in flight.
