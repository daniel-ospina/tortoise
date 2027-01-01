# #11477 — D3 / D6 / D7-narrative re-measured, D9-pooler measured on a real transaction-mode pooler

**Status: D3, D6, D7-narrative and D9-pooler are MEASURED with their named falsifiers observed red.**
The D9-pooler leg runs against a **real PgBouncer 1.26.2 in transaction mode** (`pool_mode=transaction`,
`default_pool_size=1`) that the test itself provisions when `TEST_RECORD_POOLER_URI` is unset, so the
leg runs instead of skipping. The **hosted** Supabase `:6543` endpoint was **not** observed: it needs
the deployment's pooler credential, which a lane cannot supply (recorded below as `hosted pooler
NEVER-RUN`, never counted as a green).

| | |
|---|---|
| Issue | #11477 (carrier for #9567's residual items) · Refs #7879 |
| Code change | `tests/test_9567_record_capstone.py` only (the D9-pooler leg + its pooler fixture; the D3/D6/D7 legs landed in #17198 and are re-measured here unchanged) |
| Record | live PostgreSQL 16 (`pgvector/pgvector:pg16`, container `pg-11477-test`, `127.0.0.1:15432`), databases `record` and `scratch`; the writer connects as the `tortoise_record_app` non-bypass role |
| Graph | embedded FalkorDB via `TORTOISE_TEST_CARVE_OUT=1` |
| Pooler | PgBouncer 1.26.2 (`mirror.gcr.io/edoburu/pgbouncer:v1.26.2-p0`), provisioned by the test on an ephemeral loopback port, removed at teardown |
| Python | `/home/cmux/tortoise/.venv/bin/python` with `psycopg2 2.9.13` copied from the uv cache into a disposable `/tmp` dir on `PYTHONPATH`, deleted in an `EXIT` trap |
| Env | `TEST_RECORD_DB_URI=postgresql://postgres:<pw>@127.0.0.1:15432/record`, `TEST_RECORD_SCRATCH_URI=…/scratch`, `TORTOISE_TEST_CARVE_OUT=1` (the password was read from the container env into the shell, never printed) |

No production path, ontology, MCP tool or public SDK method was changed. `tools/surface-guard.py`
and `tools/surface_manifest.py check` both exit 0 on this tree (commands in §6).

## 0. Summary — the four #9567 items on this head

| item | grade | command (this run) | falsifier observed red |
|---|---|---|---|
| **D3** | MEASURED (letter still unmet: the `_create_entity` fold-ahead deviations and the six undeclared capture writers are named residue carried on #11477) | `pytest tests/test_9567_record_capstone.py -q -k D3_order -s -p no:randomly` → `4 passed` | injected cache-only data write → `1 failed` naming the statement |
| **D6** | MEASURED | `pytest … -k test_D6_all_four -s` → `1 passed` | stop carrying `wasDerivedFrom` → `1 failed`, `missing=['wasDerivedFrom']` |
| **D7 (narrative)** | MEASURED | `pytest … -k test_D7_the_narrative_reads_back` → `1 passed` | rename `_NARRATIVE_KEY` → `1 failed`, `statements=0` |
| **D9 (pooler)** | MEASURED on a real transaction-mode pooler; **hosted `:6543` NOT MEASURED** | `pytest … -k D9_pooler` → `1 passed` (and `-k D9` → `2 passed`) | session-scoped `set_config` → `1 failed`, tenant GUC carried across pooled transactions; policy `USING (true)` → `1 failed`, cross-tenant read returned tenant B's row |

## 1. D3 — write order, re-measured at this head

Baseline census on the instrumented capture (counts printed by the run, never asserted against a
constant):

```console
$ TEST_RECORD_DB_URI=… TEST_RECORD_SCRATCH_URI=… TORTOISE_TEST_CARVE_OUT=1 \
  .venv/bin/python -m pytest tests/test_9567_record_capstone.py -q -k D3_order -s -p no:randomly
#9567 D3 write-order census: journal=16 record=16 fold=3 cache=50 cache-with-no-declared-lane=6 cache-schema-ddl-warmup=0
4 passed, 23 deselected in 9.99s
```

**Falsifier observed RED** (mutation on a disposable `/tmp` copy of the tree, restored byte-exact
afterwards): at the top of the measured region, on the measured graph,
`measured_proj.g.query("CREATE (:X {id:'cache-only-11477'})")` (lane `None`, non-DDL).

```console
$ … pytest tests/test_9567_record_capstone.py -q \
  -k test_D3_order_no_cache_write_precedes_the_captures_first_journal_append_and_record -p no:randomly
E   AssertionError: 1 mutating cache statement(s) ran with no journal append and no APPLIED record write behind them — the cache-only path D3 forbids (0 declared schema-ddl warm-up statement(s) excluded): [0] "CREATE (:X {id:'cache-only-11477'})" (lane=None, in_fold=None)
E   assert not [(0, Door(door='cache', event_type=None, event_id=None, lane=None, in_fold=None, statement="CREATE (:X {id:'cache-only-11477'})", outcome=None))]
#9567 D3 write-order census: journal=16 record=16 fold=3 cache=51 cache-with-no-declared-lane=7 cache-schema-ddl-warmup=0
1 failed, 26 deselected in 10.16s
```

**Combined-run check** (the conditions the 2026-12-14 note on `#16194` raised — the production writer
suite and the capstone suite in one run):

```console
$ … pytest tests/test_9078_record_written_by_production_path.py tests/test_9567_record_capstone.py -q -p no:randomly
171 passed in 211.67s (0:03:31)
```

**Residue (still #11477's, unchanged).** D3's letter is unmet for two recorded reasons: the two
`_create_entity` Object/Event fold-ahead deviations (pinned in `_KNOWN_AHEAD_DEVIATIONS`, module-top
KNOWN DEVIATIONS block in `tortoise/sdk.py`) and the six undeclared capture writers (#9124 part 1,
owed a record under #9350). Reordering the registration arms rides #2194/#2295/#2309 and its pinned
tests; it is not a mechanical reorder and was not attempted here.

## 2. D6 — all four R5 edge families + `references`, same-run baseline

```console
$ … pytest tests/test_9567_record_capstone.py -q -k test_D6_all_four -s -p no:randomly
#9567 D6 edge-family record relation counts (before -> after): extractedFrom/about*: extractedFrom 0->2, aboutObject 0->3, aboutSubject 0->1, aboutEvent 0->1, aboutPoint 0->1, aboutAction 0->1, aboutSource 0->1; CONTAINS: CONTAINS 0->3; operator IMPL/NAND/INPUT: IMPL 0->2, NAND 0->2, INPUT 0->4; structural ownedBy/hasPart/dependsOn/wasDerivedFrom: ownedBy 0->1, hasPart 0->1, dependsOn 0->1, wasDerivedFrom 0->1; references: references 0->2
1 passed, 26 deselected
```

**Falsifier observed RED** (mutation on a disposable `/tmp` copy of the tree, restored byte-exact):
in `tortoise/projection/edges.py`, skip the record carrier for `wasDerivedFrom`
(`if predicate != "wasDerivedFrom": self._record_structural_edges(...)`).

```console
$ … pytest tests/test_9567_record_capstone.py -q -k test_D6_all_four -p no:randomly
E   AssertionError: R5 edge family 'structural ownedBy/hasPart/dependsOn/wasDerivedFrom' is missing predicates in the record against this run's baseline: missing=['wasDerivedFrom']; before={'ownedBy': 0, 'hasPart': 0, 'dependsOn': 0, 'wasDerivedFrom': 0}; after={'ownedBy': 1, 'hasPart': 1, 'dependsOn': 1, 'wasDerivedFrom': 0}
1 failed, 26 deselected in 9.91s
```

## 3. D7 — narrative reader half, record only

```console
$ … pytest tests/test_9567_record_capstone.py -q -k test_D7_the_narrative_reads_back -p no:randomly
1 passed, 26 deselected in 9.07s
```

**Falsifier observed RED** (mutation on a disposable `/tmp` copy of the tree, restored byte-exact):
`_NARRATIVE_KEY = "story_arc"` → `"story_arc_disabled_for_d7_falsifier"` in
`tortoise/record_projection.py`.

```console
$ … pytest tests/test_9567_record_capstone.py -q \
  -k test_D7_the_narrative_reads_back_from_the_record_only -p no:randomly
E   AssertionError: the record APPLIED the narrative carrier but emitted zero statements
E   assert 0 >= 1
1 failed, 26 deselected in 9.56s
```

## 4. D9 — the POOLER leg on a real transaction-mode pooler

**External verification of the hazard (primary source).** `web_fetch` of
`https://www.pgbouncer.org/features.html` on 2027-01-01: the PgBouncer SQL-feature map lists
`SET`/`RESET` as **Yes** under session pooling and **Never** under transaction pooling, and states
that transaction pooling assigns a server connection to a client only for the duration of a
transaction. That is the mechanism G1 names (#9567, `#9554` G1): a session-scoped `SET` is lost (a
silent empty read) or carried onto the next tenant's transaction. The recorded posture
(`docs/epics/2026-10-10-7879-postgres-record/09-record-tenancy-decision.md`, #9554) is
`set_config('app.current_org_id', $1, true)` — transaction-local, mode-independent — and this leg is
what measures that on a pooler instead of on a direct connection.

**Harness.** `test_D9_pooler_a_cross_tenant_read_is_empty_and_a_cross_tenant_write_is_refused`
(module-scoped `armed` + function-scoped `pooler` fixture). With `TEST_RECORD_POOLER_URI` unset the
fixture starts a real PgBouncer in transaction mode against the armed record on an ephemeral loopback
port (`pool_mode=transaction`, `default_pool_size=1`, `auth_type=scram-sha-256`). The image is
resolved before the port is chosen, and a confirmed bind collision (PgBouncer `Address in use`) is
retried on a fresh port, bounded, instead of failing the leg — a free-port probe is not a reservation
on a shared runner (#6673). Each run creates
a separate non-bypassing login that inherits `tortoise_record_app` privileges and drops it during
teardown, along with the pooler container and temp dir. Concurrent runs use distinct credentials
without altering the shared application role. The credential files are `0600` in a `0700` dir and the container runs as the invoking uid (`--user`), so no
world-readable copy of the throwaway secret exists. With `TEST_RECORD_POOLER_URI` set it drives that
pooler instead and does not assert a pool mode it does not control; in BOTH branches it requires a
probe to land on the scoped transaction's `pg_backend_pid()` and FAILS if none does (a misconfigured
direct DSN, or a pool that never multiplexes, is a red, not a vacuous pass).

**Assertions** (measured green):

1. `SHOW CONFIG` on the pooler's admin console: `pool_mode=transaction`, `default_pool_size=1`.
2. Through the pooler, scope to tenant B and verify that its freshly seeded point is visible.
   Then scope to tenant A via the production `record_projection.scope_connection`:
   cross-tenant read of tenant B's point returns **0 rows** without error; tenant A sees its own
   rows (`>= 1`) — so the empty cross-tenant read is a boundary, not an empty table.
3. The scoped transaction **commits** (as production `replay()` does); a fresh client that installs
   **no** scope then lands on the same single pooled backend (same `pg_backend_pid()`),
   `current_setting('app.current_org_id', true)` is `None`/empty, and it reads **0** of tenant A's
   rows — the fail-closed direction, no stale tenant GUC across tenants.
4. On a fresh scoped transaction: own-tenant insert into `public.source_edit_binding` succeeds and
   reads back; a cross-tenant INSERT is refused with `pgcode=42501` by the policy's `WITH CHECK`
   (every FK target for B exists, so the policy is the only refusal).

```console
$ … pytest tests/test_9567_record_capstone.py -q -k D9 -p no:randomly
2 passed, 25 deselected in 15.27s
```

**Falsifier 1 observed RED — session-scoped tenant GUC** (mutation on a disposable `/tmp` copy,
restored byte-exact): `_TENANT_SET_SQL` `set_config('{TENANT_GUC}', %s, true)` → `false`.

```console
$ … pytest tests/test_9567_record_capstone.py -q -k D9_pooler -p no:randomly
E   AssertionError: the pooled backend carried a tenant GUC across transactions: app.current_org_id='org-9567-capstone-13a64595' on a client that installed no scope — a session SET, or a pooler that kept session state, would hand the next tenant the previous one's rows
E   assert 'org-9567-capstone-13a64595' in (None, '')
1 failed, 26 deselected in 8.93s
```

(Measured note: the scoped transaction must COMMIT for this falsifier to red. A session-level `SET`
is transactional and is reverted by `ROLLBACK`, so the first draft that rolled back was green under
the mutation; the committed shape matches production and reds. This is recorded because a rollback
in the leg would have made the pooler falsifier inert.)

**Falsifier 2 observed RED — the tenancy policy** (mutation on a disposable `/tmp` copy, restored
byte-exact): `public.point`'s `point_app_tenant` policy `USING (org_id = current_setting(...))` →
`USING (true)` (the `WITH CHECK` left intact).

```console
$ … pytest tests/test_9567_record_capstone.py -q -k D9_pooler -p no:randomly
E   AssertionError: through the pooler, tenant A read tenant B's point — the tenant predicate did not survive the pooler
E   assert 1 == 0
1 failed, 26 deselected in 7.58s
```

After Falsifier 2 the record database's policy was restored from the clean migration
(`_ensure_record_schema` re-applied; `pg_policies` qual reads
`(org_id = current_setting('app.current_org_id'::text, true))`).

**NOT MEASURED — the hosted Supabase `:6543` endpoint.** The assertions above ran against a real
PgBouncer transaction-mode pooler provisioned by the test, not against the deployment's Supabase
pooler (`:6543`), which needs an operator-supplied DSN (`TEST_RECORD_POOLER_URI`). That hosted
observation is the one remaining leg and is the reported measured gap on #11477 — the same class as
D8's hosted leg (#11193).

## 5. Full file

```console
$ TEST_RECORD_DB_URI=… TEST_RECORD_SCRATCH_URI=… TORTOISE_TEST_CARVE_OUT=1 \
  .venv/bin/python -m pytest tests/test_9567_record_capstone.py -q -p no:randomly
27 passed in 97.02s (0:01:37)
```

`0 skipped`: the D9-pooler leg does not skip — when no `TEST_RECORD_POOLER_URI` is supplied it
provisions the pooler, and a provisioning failure is a red, not a skip (the `test-record-postgres`
job's `record-postgres-leg-gate.py` reds on any skip anyway).

## 6. Lint and surface checks

```console
$ .venv/bin/python -m ruff check tests/test_9567_record_capstone.py
All checks passed!

$ env -u TORTOISE_API_KEY -u TORTOISE_API_URL -u TORTOISE_MCP_API_KEY \
  .venv/bin/python tools/surface-guard.py
OK — the declaration matches the FROZEN baseline: 8 MCP tools, 36 public SDK methods (0 exempt). …
rc=0

$ env -u TORTOISE_API_KEY -u TORTOISE_API_URL -u TORTOISE_MCP_API_KEY \
  .venv/bin/python tools/surface_manifest.py check
OK — 8 tool rows, 0 retired, thirteen properties hold (eleven structural, one derived-from-code, one declared-vs-approved); provenance NOT VERIFIED in this checkout
rc=0
```

Note for the reader: the ambient shell exports `TORTOISE_API_KEY`, which refuses a local stdio MCP
import and makes both checks exit 1 with "TORTOISE_API_KEY is the hosted/cloud key"; unsetting it for
the check is what the tools' own message prescribes. The system `python3` lacks `fastmcp` in this
box, so the venv interpreter was used.

## 7. Lookup limits and existing decisions (contradiction test)

- **Tortoise graph lookup UNAVAILABLE** on this box: `mcp_load tortoise` failed at spawn
  (`spawn tortoise-mcp-bridge ENOENT`). So "no applicable match" is **not** claimed for the graph;
  the lookup did not run.
- The governing recorded decision is in-repo:
  `docs/epics/2026-10-10-7879-postgres-record/09-record-tenancy-decision.md` (#9554, decided
  2026-10-22). It records the connecting role (`tortoise_record_app`, non-bypass), RLS as the
  boundary, `set_config(..., true)` as transaction-local and **pooler-mode independent**. This lane's
  measurement implements that decision and contradicts nothing in it.
