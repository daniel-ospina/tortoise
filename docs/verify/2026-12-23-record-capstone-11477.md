# #11477 — D3 DDL attribution isolation, D6 four-family fixture, D7 narrative reader

**Status: D3 / D6 / D7-narrative MEASURED on the local armed record; D9-pooler NOT MEASURED.**
No production path, ontology, SDK surface, or manifest was changed. The code change is confined to
`tests/test_9567_record_capstone.py`; this file is the dated evidence artifact.

| | |
|---|---|
| Issue | #11477 (carrier for #9567's residual items); Refs #7879 |
| Code head measured | `6221e531b5e` (`test/11477-capstone-d3-d6-d7`); later review commits `3bf40f44ced4` (D6 counts `print(...)` + this doc), `a79eab1f0247` and `9c06c271cf8c` (tightened the schema-DDL shape matcher, removed the 80-char statement truncation, extended the negative-control and instrument-tail assertions) and this final review commit did not re-run the Postgres suite; the DB-free D3 legs and `ruff` were re-run at `9c06c271cf8c` and at this final review commit |
| Record | local throwaway Docker `pgvector/pgvector:pg16`, PostgreSQL 16.16, `127.0.0.1:39327`; databases `record` and `scratch`; repo record migrations applied by `_ensure_record_schema`; writer connected as `tortoise_record_app` |
| Graph | SDK embedded graph (`TortoiseSDK(<tmp>/graph.db)`) |
| Env for every command below | `TEST_RECORD_DB_URI=postgresql://record:record@127.0.0.1:39327/record`, `TEST_RECORD_SCRATCH_URI=postgresql://record:record@127.0.0.1:39327/scratch`, `TORTOISE_TEST_CARVE_OUT=1` |

## 0. Which legs ran against Postgres, and what stayed unmeasured

The full file ran **25 passed, 0 skipped** against the local Postgres above, including the D8 restore
drill into the second database (`scratch`). All D1–D12 legs present in the file executed against
Postgres; nothing in the file skipped under this environment.

**Deliberately not measured / out of scope:**

- **D9-pooler — `NOT MEASURED`.** No `:6543` transaction-mode pooler DSN is available to this lane.
  `test_D9_a_cross_tenant_read_is_empty_and_a_cross_tenant_write_is_refused` ran on the **direct**
  connection and passed; that does not stand in for the pooler leg (G1: a D9 that passes on a direct
  connection is measuring the wrong thing).
- **D8 hosted leg — `NOT MEASURED`.** The D8 drill ran locally against the second Postgres; the hosted
  record (`TORTOISE_RECORD_BACKUP_DSN` + R2) needs credentials this lane does not have (#11193).

## 1. D3 — combined-suite DDL ordering isolation

Two independent causes were addressed in the D3 instrument (`tests/test_9567_record_capstone.py`),
without weakening the cache-only falsifier:

1. **Graph/scope attribution.** `_instrument(mp, entries, measured_projection=...)` now scopes CACHE
   door recording to the measured `FalkorProjection` identity (and its graph name). The wrapper stays
   installed on `_GuardedGraph.query` class-wide, so nothing becomes invisible; a peer SDK's
   `_ensure_indexes` burst is simply not attributed to the measured capture. Pinned by
   `test_D3_the_instrument_attributes_only_the_measured_projection`.
2. **Schema-DDL warm-up attribution.** The early-cache floor (`_early_cache_population`) excludes a
   cache statement only when **both** its declared lane is `schema-ddl` **and** its full normalized
   statement (not truncated) matches an exact schema-bootstrap shape (index/constraint DDL,
   `CALL db.idx.*`, the `:Meta` watermark `MERGE`/`DELETE`, or the `_ensure_indexes`
   `search_keys`/`quote` flatten). A pre-record DATA write — lane `None`, a non-DDL statement even
   under the schema lane, a compound or semicolon-separated statement that smuggles a data write
   behind a schema clause, or a write past the 80th character — remains an orphan and reds the leg.
   Pinned by `test_D3_the_early_cache_floor_excludes_only_declared_schema_ddl_warmup` and the
   tail-marker assertion in `test_D3_the_instrument_attributes_only_the_measured_projection`. The
   census prints `cache-schema-ddl-warmup=…`.

### 1.1 Baseline D3 run

```console
$ TEST_RECORD_DB_URI=… TEST_RECORD_SCRATCH_URI=… TORTOISE_TEST_CARVE_OUT=1 \
  .venv/bin/python -m pytest tests/test_9567_record_capstone.py -q -k D3 -s -p no:randomly
#9567 D3 write-order census: journal=15 record=15 fold=3 cache=52 cache-with-no-declared-lane=6 cache-schema-ddl-warmup=0
8 passed, 17 deselected in 52.81s
```

### 1.2 DDL warm-up attribution measured green

Temporary mutation (not committed; restored byte-exact with `git diff --exit-code` clean): inside the
measured window, before the capture, issue a schema-ddl index statement on the measured projection:

```python
with _graph_metadata_write_scope("schema-ddl"):
    try:
        measured_proj.g.query("CREATE INDEX FOR (n:Point) ON (n.id)")
    except Exception:
        pass
```

```console
$ … pytest tests/test_9567_record_capstone.py -q -k D3_order -s -p no:randomly
#9567 D3 write-order census: journal=15 record=15 fold=3 cache=53 cache-with-no-declared-lane=6 cache-schema-ddl-warmup=1
4 passed, 21 deselected in 9.58s
```

### 1.3 The real falsifier — injected cache-only data write — observed RED

Temporary mutation (restored byte-exact): at the top of the measured region, on the measured graph,
issue `measured_proj.g.query("CREATE (:X {id:'cache-only-11477'})")` (lane `None`, non-DDL).

```console
$ … pytest tests/test_9567_record_capstone.py -q \
  -k test_D3_order_no_cache_write_precedes_the_captures_first_journal_append_and_record -p no:randomly
#9567 D3 write-order census: journal=15 record=15 fold=3 cache=53 cache-with-no-declared-lane=7 cache-schema-ddl-warmup=0
E AssertionError: 1 mutating cache statement(s) ran with no journal append and no APPLIED record write behind them — the cache-only path D3 forbids (0 declared schema-ddl warm-up statement(s) excluded): [0] "CREATE (:X {id:'cache-only-11477'})" (lane=None, in_fold=None)
1 failed, 24 deselected
```

The injected write is **not** hidden by the DDL exclusion, and `lane="schema-ddl"` on a non-DDL data
statement is also kept in the orphan population by the committed negative-control test.

## 2. D6 — all four R5 edge families + `references`, same-run baseline

Added the module-scoped `edge_families` fixture and `_EDGE_FAMILY_PREDICATES`;
`test_D6_all_four_R5_edge_families_and_references_land_in_the_record` asserts one family at a time
against the tenant's own `public.relation` counts captured **before** the fixture writes:

| family | predicates required |
|---|---|
| `extractedFrom`/`about*` | `extractedFrom`, `aboutObject`, `aboutSubject`, `aboutEvent`, `aboutPoint`, `aboutAction`, `aboutSource` |
| `CONTAINS` | `CONTAINS` |
| operator `IMPL`/`NAND`/`INPUT` | `IMPL`, `NAND`, `INPUT` |
| structural | `ownedBy`, `hasPart`, `dependsOn`, `wasDerivedFrom` |
| `references` | `references` |

The fixture captures a session, registers a source, creates three points plus one subject, one
object and one event (the third point is the NAND pair's source), and emits every named family
through the production SDK doors with the record armed. Measured same-run counts:

```console
$ … pytest tests/test_9567_record_capstone.py -q -k test_D6_all_four -s -p no:randomly
#9567 D6 edge-family record relation counts (before -> after): extractedFrom/about*: extractedFrom 0->2, aboutObject 0->3, aboutSubject 0->1, aboutEvent 0->1, aboutPoint 0->1, aboutAction 0->1, aboutSource 0->1; CONTAINS: CONTAINS 0->2; operator IMPL/NAND/INPUT: IMPL 0->2, NAND 0->2, INPUT 0->4; structural ownedBy/hasPart/dependsOn/wasDerivedFrom: ownedBy 0->1, hasPart 0->1, dependsOn 0->1, wasDerivedFrom 0->1; references: references 0->2
1 passed, 24 deselected in 11.16s
```

**Falsifier observed RED.** Temporary mutation in `tortoise/projection/edges.py::create_edge`
(`if created and predicate != "dependsOn": self._record_structural_edges(...)`; restored
byte-exact):

```console
$ … pytest tests/test_9567_record_capstone.py -q -k test_D6_all_four -p no:randomly
E AssertionError: R5 edge family 'structural ownedBy/hasPart/dependsOn/wasDerivedFrom' is missing predicates in the record against this run's baseline: missing=['dependsOn']; before={'ownedBy': 0, 'hasPart': 0, 'dependsOn': 0, 'wasDerivedFrom': 0}; after={'ownedBy': 1, 'hasPart': 1, 'dependsOn': 0, 'wasDerivedFrom': 1}
1 failed, 24 deselected
```

A separate mutation skipping only the explicit `create_edge("references", …)` recorder stayed green
because the capture path itself emitted `references` in this run; the structural-family mutant above
is the observed red for the fixture.

## 3. D7 — narrative reader half, record only

`git merge-base --is-ancestor ba87797c4 HEAD` verified **yes** on the measured head. Added the
module-scoped `narrated` fixture and
`test_D7_the_narrative_reads_back_from_the_record_only`:

- captures a fresh tenant/session through `sdk._capture_session`;
- emits the production `SessionNarrated` carrier (`hosted_api._narrative_carrier(...)` →
  `sdk._emit_event(NARRATIVE_RECORD_TYPE, record_sink=...)`), asserting the record write is
  `APPLIED` with `statements >= 1`;
- closes the SDK before the fixture yields;
- reads through the app role with `record_text.scoped` and
  `record_read.session_text(...).narrative`, asserting the exact narrative (newline and quotes) and
  its summary round-trip.

```console
$ … pytest tests/test_9567_record_capstone.py -q -k 'D6 or D7' -p no:randomly
4 passed, 21 deselected in 13.84s
```

**Falsifier observed RED.** Temporary mutation in `tortoise/record_projection.py`:
`_NARRATIVE_KEY = "story_arc"` → `"story_arc_disabled_for_d7_falsifier"` (restored byte-exact):

```console
$ … pytest tests/test_9567_record_capstone.py -q -k test_D7_the_narrative_reads_back -p no:randomly
E AssertionError: the record APPLIED the narrative carrier but emitted zero statements
E assert 0 >= 1
1 failed, 24 deselected
```

With the narrative projection gone, the carrier emits no narrative statement and the leg reds; the
record-reader assertion is what proves `session_text(...).narrative` came from the record.

## 4. Final full-file run and lint

```console
$ TEST_RECORD_DB_URI=… TEST_RECORD_SCRATCH_URI=… TORTOISE_TEST_CARVE_OUT=1 \
  .venv/bin/python -m pytest tests/test_9567_record_capstone.py -q -p no:randomly
25 passed in 60.19s

$ .venv/bin/python -m ruff check tests/test_9567_record_capstone.py
All checks passed!
```

All production files temporarily mutated for the falsifiers were restored byte-exact
(`git diff --exit-code` clean after each); the committed diff touches only
`tests/test_9567_record_capstone.py` and this artifact.
