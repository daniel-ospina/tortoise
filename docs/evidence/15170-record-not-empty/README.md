# #15170 — the record store HAS been written; the 0-row reading is a silent empty read

**Measured:** 2026-12-04T03:53:51Z against the production app (`tortoise-y4mjjq`),
`GET https://api.premiselabs.co/health`, plus the tree at `e525e5995d`.

**Verdict:** the claim in `#15170` — *"0 rows in every table, for every org … nothing has ever landed
in them"* — is **not a measurement of the record**. It is a measurement of the **tenancy boundary**
doing exactly what it was designed to do. The record is being written, committed, and read.

Two findings, and the second is the real P0 that the first one buried:

| # | Finding | Class |
|---|---|---|
| 1 | The 0-row reading is a **silent empty read** through RLS: an unscoped `SELECT count(*)` on `tortoise_record_app` returns `0` for every table, with no error, over a populated record. | **Measurement artifact** (the premise of `#15170` is false) |
| 2 | The record **is** losing writes — `write_failed: 161`, all `durability: "lost"`, `status: "degraded"`, `refusing` — and has been for at least 8 days across two different causes. | **Real P0**, live, unreported |

---

## 1. The write path is NOT inert — the counter says so

The issue's central claim is that the write is never attempted. It is attempted, and it **applies**.

`record_write_applied` is counted *after the caller's own `commit()` returns* — not at
`RecordWriteOutcome.APPLIED`, which only means "the statements ran"
(`tortoise/monitoring.py:3371-3388`):

> `record_write_applied() → "Count one record write this process COMMITTED, and stamp its instant."`
> *"Single writer: `record_writer.write_live_record`, immediately after ITS OWN `commit()` returns — not
> at `RecordWriteOutcome.APPLIED`, which is 'the statements ran on the caller's connection' and precedes
> the commit."*

Live, 2026-12-04T03:53:51Z, `GET https://api.premiselabs.co/health` → `.record`:

```json
{
  "armed": true,
  "ok": false,
  "dsn": "adb0c38b",
  "single_tenant_declared": false,
  "record_write_failures": { "write_failed": 161 },
  "record_write_failures_durability": { "lost": { "write_failed": 161 }, "lagging": {}, "unstated": {} },
  "record_non_journal_skips": {},
  "record_position_unproven": 0,
  "record_writes_applied": 3099,
  "record_last_write_at": "2026-12-04T03:53:51.613415+00:00",
  "armed_but_uncut": 0,
  "degraded": true,
  "degraded_reasons": { "write_failed": 161 },
  "degraded_durability": "lost",
  "refusing": { "reason": "write_failed", "age_s": 76.8, "durability": "lost" }
}
```

**`record_writes_applied: 3099`, and `record_last_write_at` is the instant of the request.** The
process that answered has committed 3,099 record writes. `record_non_journal_skips: {}` also rules out
the other "never attempted" shape — the journal-less lane
(`sdk._record_write_without_journal`, `tortoise/sdk.py:16849`), which would be the only way the door
were skipped before any socket.

So the distinction the issue asks for is answered **against the issue**: this is neither
"never attempted" nor "attempted and silently dropped". It is attempted, committed, and **then measured
as zero**.

---

## 2. Why a `count(*)` on that DSN returns 0 for every table

The record's tenancy boundary is Row-Level Security (`#13082`/R6, epic `#7879`), and the migration that
installs it **records this failure signature in its own decision text**
(`supabase/migrations/20261025000001_record_tenancy_role_and_guc.sql`, item 4):

> **"4. THE FAILURE IS ASYMMETRIC, AND THAT IS THE POINT.** A missing GUC makes
> `current_setting(..., true)` return NULL, which the `USING` predicate treats as *"no rows"* — a
> silent empty read, indistinguishable from "no data". `WITH CHECK` treats the same NULL as a policy
> violation, so a WRITE raises."

Three facts, each verifiable in the tree, close the chain:

**(a) The production DSN *must* be a non-bypassing role.**
`record_projection._apply_tenant_scope` (`tortoise/record_projection.py:7992-8055`) runs on **both**
record doors and refuses the connection outright when `current_user` is a superuser, `BYPASSRLS`, a
member of such a role, or the owner of a record table:

> `"the record's connection runs as a role that BYPASSES RLS … refusing rather than applying a replay
> that cannot be scoped (#9600 review cycle 2)"`

The app has committed 3,099 writes, so it never took that refusal, so **the role in
`TORTOISE_RECORD_DSN` does not bypass RLS**. Whatever session the operator opened with that same DSN is
therefore subject to the same policies.

**(b) The GUC is set ONLY inside the two doors, and only transaction-locally.**
`TENANT_GUC_SQL = "SELECT set_config('app.current_org_id', %s, true)"`
(`tortoise/record_projection.py:365`) is issued by `scope_connection()`, which is called by
`replay()` (write door) and `cache_projection.read_record_view()` (read door) — **and by nothing else**.
An ad-hoc `psql "$TORTOISE_RECORD_DSN" -c 'select count(*) from point'` runs neither, so
`app.current_org_id` is unset.

**(c) Unset GUC ⇒ `USING` sees NULL ⇒ zero rows, no error.**
Pinned, with an anti-vacuity guard, at
`supabase/tests/20261022000001_record_tenancy_posture.sql:371-400` — the section is literally titled
*"the DOCUMENTED failure signature: a missing GUC reads as zero rows"*:

```sql
-- ANTI-VACUITY first: the unscoped tables must HAVE rows through a role that can see them,
-- or "zero rows" proves nothing.
SELECT tests.assert(
  (SELECT count(*) FROM public.point WHERE org_id IN ('org_r6_a','org_r6_b')) = 3,
  'R6: the seeded tenants are still present before the missing-GUC case …');
SET LOCAL ROLE tortoise_record_app;
DO $$ … FOREACH t IN ARRAY ARRAY['node_identity','journal_event','source','event','session',
                                 'object','subject','point','relation','session_narrative'] LOOP
    EXECUTE format('SELECT count(*) FROM public.%I', t) INTO visible;
    IF visible <> 0 THEN RAISE EXCEPTION 'R6: public.% returned % row(s) with NO tenant GUC set …';
```

⇒ **Three rows exist, the app role reads zero from all ten tables, and no error is raised.** That is the
`#15170` measurement, reproduced by a test that is green in CI **and** reproduced live on a real
PostgreSQL 16 carrying these same migrations — see
[`reproduction.md`](reproduction.md), where the operator's literal command answers `point=0` /
`distinct orgs=0` over a table that holds 1 row, and the scoped count through the door answers `1`.

### The reported shape matches the artifact exactly, not a partial one

- **Every** table read `0`, and **`0 distinct orgs`** — an RLS `USING` filter is uniform across tables; a
  store that had never been written would not be *uniformly* empty for the four labels the only served
  graph (`cache_write_targets` → `org_3326a01ea34ae595d84de5d8f9_g_2b7e4c9d1a6f8035`) has been writing.
- **No error, no warning.** The issue reports a count, not an exception — which is the signature item 4
  names.
- The seven tables listed include `graph_event`, added by `20261201000001_record_graph_event.sql` — a
  record table, so the list is a record-table list and the uniformity is the boundary's, not a query's.

### What the operator must run instead

Set the GUC on the same connection, in one transaction, exactly as the doors do:

```sql
BEGIN;
SELECT set_config('app.current_org_id', '<org_id>', true);
SELECT count(*) FROM public.point;      -- scoped: the real number
SELECT count(DISTINCT graph_id) FROM public.point;
COMMIT;
```

or, preferably, use a door that already does this — `python -m tortoise record-reconcile --journal
<path>` (read door) or `tools/record_runner.py status`. ⛔ **Do not "fix" the read side into an error:**
the policies are pinned precisely so that changing this signature is a red test, not a surprise at
cutover (`20261025000001_record_tenancy_role_and_guc.sql`, item 4, final sentence).

---

## 3. The other three "oddities" are a tracked coverage gap, not emptiness

`#15170` reads `residency: "not-hot"`, `servedFrom: "cache"`, `fallbackReason:
"record-label-not-served"` as one more proof the record is empty. They are not. That reason token is
about **coverage**, and `tortoise/record_serve.py:1939-1949` says so:

> `_miss_reason()` — "the name for `the record answered no row among the served labels` … `⛔ COVERAGE
> DECIDES THE NAME` … a plain `record-miss` … makes the empty answer an ESTABLISHED ABSENCE … `FALSE`
> here while `entity_coverage_complete()` is `False` — a TWO-fact gap … `Event` and `Source` BOTH lack
> parity (`#9721`), and `Source` is additionally unaddressable by a bare id (`#13351`)."

`residency: "not-hot"` is emitted by `entity_absent_wire` from **the same predicate**
(`record_serve.py:1949-1951`). So all three fields are the documented `#9721`/`#13351` coverage gap; the
record may hold every row and the by-id entity union still answers this way.

---

## 4. The real P0 the false alarm buried: the record IS losing writes

`write_failed: 161`, every one with `durability: "lost"` — i.e. **the journal holds the line and the
record does not** (`record_writer._count_write_failure(..., lost=journal_skipped)`, and
`record_write_failures_durability` splits the family by exactly that fact, `#14860`). The deployment is
`status: "degraded"`, `record.ok: false`, and `refusing` fired 76.8 s before the read.

This is **not** a new observation, and it is **not** fixed: `#14746` (merged) found the identical
signature on 2026-11-26 on the same app and fixed one cause — a Mapping-valued `quote`/`search_keys`
raising `RecordProjectionError` and taking the whole record write with it:

> *"Live evidence (2026-11-26, hosted `tortoise-y4mjjq`, `/health`): `status: degraded`;
> `record.degraded_reasons.write_failed` `0 → 34 → 46 → 182` in ~24 h; `record_writes_applied = 3190`"*

Eight days later, on a newer head, the same counter is `161` with `record_writes_applied = 3099`. **The
rate is the same order; the cause is not necessarily the same one.** `#14746` fixed a *producer* refusal;
the door's remaining `write_failed` arms are: the allocator (`seeded`/`halted`/absent cursor ⇒
`write_failed` with an `_allocator_refusal_cause` warning), `position_divergence`, a genuine record-write
failure, or `plan_refused`. ⛔ **`refusal` CANNOT distinguish them** — the door's own docstring records
that all allocator refusals deliberately stay one bucket (`record_writer.write_live_record`, "⛔ THE
DIFFERENCE IS **NOT** VISIBLE IN ``refusal``"). Reading which one it is needs the WARNING lines, which
is the signal §5 adds.

⚠️ `TORTOISE_RECORD_ALLOCATE = '1'` is armed on this deployment, and an **armed** write on a graph whose
`record_cursor` row is `seeded`/`halted`/absent is refused `write_failed` **before any statement** — the
first thing to rule out, and `armed_but_uncut: 0` / `armed_but_halted: 0` do **not** rule it out (they
count uncut/halted *observations* on graphs this process has seen, not the refusal itself).

---

## 5. The signal that would have caught this

The deployment already had **a** record health surface, and it was **red** the whole time
(`ok: false`, `degraded: true`). What was missing is the distinction between "the record is empty" and
"your query could not see it", plus any *per-tenant* emptiness test. Three gaps, in order of what they
would have saved:

1. **No alert on `record.ok`.** The product-wide status was `degraded` and nothing paged. The counter
   moved (`0 → 34 → 46 → 182` in 24 h on 2026-11-26; `161` today) with no reader.
2. **No per-`(org_id, graph_id)` emptiness test.** Every existing signal is a process-wide counter
   (`record_write_failures`, `record_writes_applied`) or a journal-vs-record comparison
   (`journal_coverage`, `record-reconcile`). None answers *"is there at least one row for this tenant
   whose graph is non-empty?"* — which is the question `#15170` believed it had answered, and the only
   one that detects a whole-tenant record gap.
3. **No guard against the unscoped count.** The single command an operator reaches for — `count(*)` on
   the app DSN — returns a truthful-looking `0` by design. `tools/record_tenant_count.py` (added by this
   change) is that guard: it sets the GUC through `scope_connection()`, refuses to report a bare
   unscoped number as if it were a population, and prints the tenant it measured.

   It measures **both** counts on one connection in one transaction and prints the pair, so the artifact
   is not merely avoided — it is *shown*: `scoped rows: 2 (unscoped rows: 0)` on a populated record is
   the `#15170` reading beside its correction. `--graph-resident N` turns the count into a verdict:
   `RECORD-GAP` (exit `3`) when the graph has rows for the tenant and the record has none,
   `EMPTY-SCOPE-UNJUDGED` (exit `0`) when no residency was supplied — because a count is a fact about
   one store and emptiness is a fact about two (`#13082`'s shape, literally). Verified against a real
   PostgreSQL 16 with these migrations: `RECORD-PRESENT` on a seeded row, `RECORD-GAP` after deleting
   it (`reproduction.md` §§4-5).

## 6. ⛔ What this does NOT unblock: eviction stays off

It would be easy to read "the record is being written" as "the record is a complete copy, so `#13989`'s
eviction can be armed". **It is not, and it must not be.**

`record_write_failures.write_failed: 161`, every one with `durability: "lost"` — 161 writes whose
journal line exists and whose record row does not (`record_write_failures_durability` splits the family
by exactly that fact, `#14860`). Against `record_writes_applied: 3099` that is roughly one in twenty.
Evicting a node "to Postgres" while one write in twenty never reached Postgres is still deletion — the
fraction is smaller than `#15170` assumed and it is not zero.

So the two conclusions do not move:

- **`#13989`'s eviction stays UNARMED** until `record_write_failures` is flat at zero with
  `durability: "lost"` empty, and `tools/record_tenant_count.py` reports `RECORD-PRESENT` for every
  tenant whose graph is over the cap.
- **No graph data may be deleted** on the assumption that the record holds it.

The only thing `#15170`'s correction changes is *which* problem to fix first: not "build the record",
which is built, but **"stop it losing one write in twenty"** — §4 — and **"stop measuring it with an
instrument that returns zero by design"** — §2/§5.

---

⚠️ The health surface is `GET /health` → `.record` (`monitoring.metrics()`'s record block). It is
fetched here anonymously; `docs/infra-runbook.md` §9 owns the operator procedure.

### The signal, run

```bash
# per-tenant, through the boundary — the question #15170 thought it had answered
uv run python tools/record_tenant_count.py \
    --org-id "$ORG_ID" --graph-id "$GRAPH_ID" \
    --graph-resident "$(<the graph's node count for this tenant>)"
# exit 0 RECORD-PRESENT / EMPTY-SCOPE-UNJUDGED · 3 RECORD-GAP · 4 RECORD-NOT-ARMED · 2 usage · 1 unreadable
```

Wiring it to an alert is deliberately NOT done here: the surface it hangs off (`/health` → `.record`)
already publishes `ok`, `degraded_reasons`, `record_last_write_at` and `record_writes_applied`, and
choosing the pager is an operational decision this lane does not own. What was missing was the
*question*, and it now has one executable answer.

---

## 7. External confirmation — this is a known failure mode, with a known instrument

One rung-2 search (`web_search`, `model="sonar"`; rung 1 unavailable — `Unknown MCP Server
'seo-intelligence'`) on how a durable-store + derived-projection pair is made observable. It returned,
independently of anything in this repo, both halves of the finding:

> *"**RLS trap:** `SELECT count(*)` is evaluated through the caller's row-level-security policy. If the
> role has no visible rows, it returns `0` even when rows physically exist; therefore a naive
> application-side count can falsely suggest an empty projection. Run reconciliation with a controlled
> privileged role or **explicitly compare authorized and bypass-RLS counts**."*

and the standard observables `§5` reached for:

> *"**Cursor/watermark:** expose the projection's last applied source offset per partition/tenant …
> alert when it stops advancing or exceeds an age threshold. **Row-count divergence:** compare source and
> projection counts over the same scope/time boundary, ideally also by partition or tenant … equal counts
> do not prove equal contents. **Row-level reconciliation:** periodically sample source IDs and verify
> projection presence."*

Two consequences for what this lane built:

- `tools/record_tenant_count.py`'s `raw` / `scoped` pair **is** the recommended instrument ("compare
  authorized and bypass-RLS counts"), measured on one connection so it cannot be two different databases.
- The alert condition the standard names — per-tenant watermark age **and** per-tenant count divergence —
  is the one `§5` item 2 asks for and this deployment does not have. What it has is a process-wide
  counter that was already red.

⚠️ Single external source (one search, one engine) — recorded as **single-source** per the research
skill's confidence tiers. It is corroboration of an argument already closed from this repo's own
migration, policy and test, not the basis of it.
