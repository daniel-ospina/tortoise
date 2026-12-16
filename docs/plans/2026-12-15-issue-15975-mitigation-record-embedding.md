<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/15975#issuecomment-7749363923 -->
<!-- plan-review: cycles=0, status=deferred-lane-no-task-tool, version=2.3.0 -->

# #15975 — a `PointRevised` content edit must leave the record's point vector equal to the graph's

## Confirmed problem

`update_point(content=…)` re-encodes the graph vector (#4208) and deliberately
strips that derived vector from the `PointRevised` journal record
(`tortoise/sdk.py:27282`), while `record_writer.derived_embedding_columns` has no
rule for `PointRevised` (`tortoise/record_writer.py:2038`). A `[MITIGATION]` point
is created vectorless in both stores (the #5004/#5037 resolution), then its
idempotent re-mitigation branch calls `_update_point(mid, content=f"[MITIGATION] …")`
(`tortoise/sdk.py:33918`), which gives the graph a vector and leaves
`public.point.embedding` NULL — the exact GRAPH-ONLY population reported in #15975.
The same gap leaves every content-revised point with a NULL or stale record vector.

**Falsifier** (from the research comment): if a re-mitigation did not change
`p.embedding IS NOT NULL` in the graph, the record-side derivation would be the
wrong store. Measured `[[True]]` after re-mitigation at `cc7c960aa1`.

## Alternatives considered

1. **Journal the derived vector on `PointRevised`** (reverse the #4208 strip).
   Rejected: #4208 and `docs/durability-posture.md` R1 record that the journal's
   point vector is producer-owned and that replay restores verbatim; a
   content-derived vector has no producer identity to attest and would re-open the
   #5046 presence-is-ownership conflict.
2. **Stop the graph re-encoding on `update_point(content=…)`.** Rejected: #4208
   is a closed fix — a stale graph vector ranks by text the node no longer holds.
3. **Derive the record column at the record write seam (chosen).** This is the
   pattern #13220/#13447 already established for every other label whose graph
   fold derives a vector the journal does not carry: one text rule
   (`derived_embedding.TEXT_PARTS_BY_RECORD_TYPE`), one encode seam
   (`embeddings.encode_for_row`, bounded=False to match the graph's unbounded
   revise encode), bound into the record column after the split, never into the
   journal payload. It does not reverse any recorded decision.

## Complexity + domains

`complexity:standard` (label). Surfaces: `tortoise/derived_embedding.py`,
`tortoise/record_writer.py`, `tortoise/record_projection.py`, `tortoise/sdk.py`
(`_update_point` one-encode scope), plus tests.

## Integration Surface Map

| Surface | Consumer | Test layer |
|---|---|---|
| `derived_embedding_columns({"type": "PointRevised", ...})` | `RecordWriter.write` (live) | unit (DB-free, `test_13220_record_label_embeddings.py`) |
| `record_projection.mutations_for` NodePatch + `derived` | `record_projection.replay_plan`, `record_writer.RecordWriter.write` | unit plan assertion (DB-free) |
| `_update_point` live write + journal | `mitigate_operator` re-mitigation branch, MCP `tortoise_update_point` | integration on embedded FalkorDB (`test_5048_mitigated_by_replay.py`) |

⚠️ **Not covered by this change:** the existing NULL `public.point.embedding`
population. `tools/record_vector_backfill.py` declares surfaces for
`object`/`subject`/`event`/`source` only — there is no `point` surface and
`_derive` never builds a `PointRevised` payload — so it does NOT consume this
rule. For points the graph already holds a vector,
`tools/entity_vector_backfill.py` copies it into the record; mitigation points
created vectorless in both stores stay vectorless until a later content revise
derives one.

## Wiring

| Thing touched | Call sites / importers | What it does there |
|---|---|---|
| `derived_embedding.TEXT_PARTS_BY_RECORD_TYPE["PointRevised"]` | `derived_embedding.compose`, `record_writer._RECORD_EMBEDDING_TEXT` (alias), `derived_embedding_columns` | composes `new_content` — the same raw text `_revise_point` / `_update_point` encode |
| `record_writer.derived_embedding_columns` `PointRevised` arm | `RecordWriter.write` (live write seam) | skips carried vectors, non-content revisions and store-unwritable `new_content`; returns `{embedding: None}` where the graph wipes |
| `record_projection._declared_mutations` NodePatch derived binding | `record_projection.mutations_for`, `replay_plan`, `RecordWriter.write` | binds a derived column into a point patch's `col_values` |
| `sdk.TortoiseSDK._update_point` `@derived_embedding.one_encode_scope` + `derived_embedding.encode` | `mitigate_operator`, `update_point`, `set_point_baseline`, `_stamp_authored_word` callers | the graph encode and the record derive share one model call through the memo |

## Implementation steps

1. `derived_embedding.py`: add the `PointRevised` text rule (`new_content`).
2. `record_writer.py`: add the `PointRevised` skip/wipe arms in
   `derived_embedding_columns`, and pass `bounded=False` for this record type so a
   cold window cannot decline the record vector while the unbounded graph write
   stores one.
3. `record_projection.py`: bind `derived` columns in the `NodePatch` branch of
   `_declared_mutations` (same guard as the `NodeSnapshot` branch).
4. `sdk.py`: decorate `_update_point` with `derived_embedding.one_encode_scope`.
5. Tests: derivation/wipe/skip arms and the patch-plan binding in
   `tests/test_13220_record_label_embeddings.py` (DB-free carve-out); a live
   parity test around a re-mitigated `[MITIGATION]` point in the existing
   embedded-capable mitigation suite.

## Rounds

**Rounds:** 0 (verifiers: 0, class: code) — DEFERRED: this lane has no `task` tool
and review dispatch is bypassed for the lane; the harness reviewer
(`merge-one.sh`) reviews the final pushed head before the rail.
