---
title: "#15170 — the record store HAS been written; the 0-row reading is a silent empty read"
type: evidence
domain: platform
doc_status: final
created: 2026-12-04
subjects.team: epistemic-team
aboutSubjects: Tortoise record store, Tortoise memory graph, tenancy boundary
aboutObjects: "#15170, #15176, the Postgres record, the tenancy boundary/RLS, `record_write_failures`, `write_failed`, `tortoise_record_app`, the `/health` `.record` payload, `durability: lost`"
---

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
| 2 | The record **is** losing writes — `write_failed: 161`, all `durability: "lost"` (they reached **neither** the journal nor the record), `status: "degraded"`, `refusing` — and has been for at least 8 days across two different causes. | **Real P0**, live, unreported |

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

*Elided keys:* this excerpt keeps the fields cited below and drops the rest of the block
(`cache_leg_failures`, `counters_error`, `refusal_error`, `tenancy_error`, `armed_but_uncut`,
`armed_but_halted`, `fetched_at`, …). It is **abridged, not filtered** — nothing was removed to change
a reading, and §4 cites two of the elided keys from the same response.

**`record_writes_applied: 3099`, and `record_last_write_at` is the instant of the request.** The
process that answered has committed 3,099 record writes. `record_non_journal_skips: {}` rules out
one specific skip shape — the journal-less lane (`sdk._record_write_without_journal`,
`tortoise/sdk.py:16883`) — **but on its own it does NOT establish that no pre-socket skip occurred**,
and a first draft of this record claimed it did. Four other tokens in `LIVE_WRITE_REFUSALS`
(`tortoise/record_writer.py:2766-2769`: `malformed_dsn`, `no_tenant`, `no_tenant_carried`,
`circuit_open`) are refused before any socket and are counted in `record_write_failures`, **not** in
`record_non_journal_skips`. A deployment carrying `circuit_open: 40` prints
`record_non_journal_skips: {}` and that argument would still read green.

The datum that actually carries the claim is the **reason breakdown**: `record_write_failures` is
`{"write_failed": 161}` and nothing else, so no pre-socket refusal fired in the window. §4 is where
those 161 are explained. This correction is #15176 review P2.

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

**(b) The GUC is set ONLY by `scope_connection()`, and only transaction-locally.**
`TENANT_GUC_SQL = "SELECT set_config('app.current_org_id', %s, true)"`
(`tortoise/record_projection.py:365`) is the ONE spelling of that statement in production code, and
it is executed in exactly one place — `_apply_tenant_scope` (`:8010`), reached only through
`scope_connection()`. That function has many callers (`replay()` `:9119`, `journal_coverage()`
`:8748`, `record_serve._read_row()` `:1133`, `cache_projection.read_lifecycle_events()` `:3356`,
`cache_projection.read_record_view()` `:3839`, and the `record_read`/`record_vector`/`event_record`/`record_text`
doors): it is the record's single scoping SEAM, not a two-door special case. **What carries the
argument is the converse, and it holds: an
ad-hoc `psql "$TORTOISE_RECORD_DSN" -c 'select count(*) from point'` reaches NONE of them**, so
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

or, preferably, use a door that already does this — `python -m tortoise record-reconcile --db <falkordb
URI> --org <org_id> --graph <graph_id>` (read door; all three are REQUIRED arguments — `--journal` is an
additional optional leg, not the command) or `tools/record_runner.py status`. ⛔ **Do not "fix" the read
side into an error:**
the policies are pinned precisely so that changing this signature is a red test, not a surprise at
cutover (`20261025000001_record_tenancy_role_and_guc.sql`, item 4, final sentence).

---

## 3. The other three "oddities" are a tracked coverage gap, not emptiness

`#15170` reads `residency: "not-hot"`, `servedFrom: "cache"`, `fallbackReason:
"record-label-not-served"` as one more proof the record is empty. They are not. That reason token is
about **coverage**, and `tortoise/record_serve.py:1896-1917` says so:

> `_miss_reason()` — "the name for `the record answered no row among the served labels` … `⛔ COVERAGE
> DECIDES THE NAME` … a plain `record-miss` … makes the empty answer an ESTABLISHED ABSENCE … `FALSE`
> here while `entity_coverage_complete()` is `False` — a TWO-fact gap … `Event` and `Source` BOTH lack
> parity (`#9721`), and `Source` is additionally unaddressable by a bare id (`#13351`)."

`residency: "not-hot"` is emitted by `entity_absent_wire` from **the same predicate**
(`record_serve.py:1619-1673`). So all three fields are the documented `#9721`/`#13351` coverage gap; the
record may hold every row and the by-id entity union still answers this way.

---

## 4. The real P0 the false alarm buried: the record IS losing writes

`write_failed: 161`, every one with `durability: "lost"` — and `lost` means **NEITHER store holds
the record**. The cut-over arm set `journal_skipped`: the caller never appended, so there is no
journal line for any replay to find and nothing can heal it (`tortoise/monitoring.py:813-819`;
`_count_write_failure(..., lost=journal_skipped)`, documented at
`tortoise/record_writer.py:2668-2682` and CALLED with that shape at `:4571`;
`journal_skipped` ≡ *"the CALLER did not append at all"*, `tortoise/record_writer.py:4444-4446` — the
family is split by exactly that fact in `record_write_failures_durability`, `#14860`). `lagging` is
the OTHER class — *the journal holds the record and a replay heals it* — and `lagging` is **empty**
here.

⚠️ **A first draft of this record said the opposite** — that `lost` meant "the journal holds the line
and the record does not". That is `lagging`'s definition, and the inversion was material twice over
(#15176 review P0):

1. **It understated the defect.** 161 records that reached neither store are GONE, not merely
   behind. That is precisely the conflation `#14860` split the label to end.
2. **It pointed the remedy at an instrument that is blind to them.** The journal-vs-record
   comparisons (`journal_coverage`, `record-reconcile`) enumerate `journal_event`
   (`record_projection._COVERAGE_SQL`, `:8525-8532`) — and a `lost` write has no `journal_event` row
   to enumerate.

The deployment is `status: "degraded"`, `record.ok: false`, and `refusing` fired 76.8 s before the read.

This is **not** a new observation, and it is **not** fixed: `#14746` (merged) found the identical
signature on 2026-11-26 on the same app and fixed one cause — a Mapping-valued `quote`/`search_keys`
raising `RecordProjectionError` and taking the whole record write with it:

> *"Live evidence (2026-11-26, hosted `tortoise-y4mjjq`, `/health`): `status: degraded`;
> `record.degraded_reasons.write_failed` `0 → 34 → 46 → 182` in ~24 h; `record_writes_applied = 3190`"*

Eight days later, on a newer head, the same counter is `161` with `record_writes_applied = 3099`. **The
rate is the same order; the cause is not necessarily the same one.** `#14746` fixed a *producer* refusal;
the door's remaining `write_failed` arms are: the allocator (`seeded`/`halted`/absent cursor ⇒
`write_failed` with an `_allocator_refusal_cause` warning), `position_divergence`, and a genuine
record-write failure. ⛔ `plan_refused` and `journal_collision` ride the SAME counter under their OWN
labels and are **NOT** `write_failed` arms — the code says so in as many words:
*"not the same fact as `write_failed`, and counted apart since"* (`tortoise/record_writer.py:4906-4916`;
call site `:4848`) and *"⛔ This is NOT `write_failed`: no statement was executed"* (`:4969-4971`).
⛔ **`refusal` CANNOT distinguish them** — the door's own docstring records
that all allocator refusals deliberately stay one bucket (`record_writer.write_live_record`, "⛔ THE
DIFFERENCE IS **NOT** VISIBLE IN ``refusal``"). Reading which one it is needs the WARNING lines, which
is the signal §5 adds.

⚠️ `TORTOISE_RECORD_ALLOCATE = '1'` is armed on this deployment, and an **armed** write on a graph whose
`record_cursor` row is `seeded`/`halted`/absent is refused `write_failed` **before any statement** — the
first thing to rule out, and `armed_but_uncut: 0` / `armed_but_halted: 0` do **not** rule it out (they
count the distinct uncut/halted **GRAPHS** this process has seen — `len(_UNCUT_GRAPHS)` /
`len(_UNCUT_HALTED)`, capped and retracted graph by graph by a repair — not the refusal itself, and
NOT the lifetime OBSERVATION counts, which are separate `…_observations` keys; reading these as
observations *"would size an incident wrongly"*, `tortoise/record_writer.py:3215-3218`, `:3167-3174`.
Both keys ride the same `/health` response but are elided from the §1 excerpt above, which is
**abridged**).

---

## 5. The signal that would have caught this

The deployment already had **a** record health surface, and it was **red** the whole time
(`ok: false`, `degraded: true`). What was missing is the distinction between "the record is empty" and
"your query could not see it", plus any *per-tenant* emptiness test. Three gaps, in order of what they
would have saved:

1. **No alert on `record.ok`.** The product-wide status was `degraded` and nothing paged. The counter
   moved (`0 → 34 → 46 → 182` in 24 h on 2026-11-26; `161` today) with no reader.
2. **No per-`(org_id, graph_id)` emptiness test over the node tables.** Every existing signal is
   either a process-wide counter (`record_write_failures`, `record_writes_applied`) or a
   journal-vs-record comparison (`journal_coverage`, `record-reconcile`). `journal_coverage` IS a
   per-tenant presence reading — but for `journal_event` alone (`record_projection.py:8708`,
   `_COVERAGE_SQL` `:8525-8532`), so it answers the question for the JOURNAL and not for the record,
   and it cannot see a `lost` write at all (§4). Nothing answers *"is there at least one row for this
   tenant, whose graph is non-empty, across the node tables?"* — which is the question `#15170`
   believed it had answered, and the only one that detects a whole-tenant record gap.
3. **No guard against the unscoped count.** The single command an operator reaches for — `count(*)` on
   the app DSN — returns a truthful-looking `0` by design. `tools/record_tenant_count.py` (added by this
   change) is that guard: it sets the GUC through `scope_connection()`, refuses to report a bare
   unscoped number as if it were a population, and prints the tenant it measured.

   It measures **both** counts on one connection in one transaction and prints the pair, so the artifact
   is not merely avoided — it is *shown*: `scoped rows: 2  (data rows, all data tables: 2  unscoped
   rows: 0  identity rows: 1)` on a populated record is the `#15170` reading beside its correction.
   `--graph-resident N` turns the count
   into a verdict: `RECORD-GAP` (exit `3`) when the graph has rows for the tenant and the record's
   **data** tables have none (a `record_cursor` or feed row does not count — see §6),
   `EMPTY-SCOPE-UNJUDGED` (exit `5`, deliberately not `0` — an exit status a runner acts on must never
   mean "not measured") when no residency was supplied — because a count is a fact about
   one store and emptiness is a fact about two (`#13082`'s shape, literally). Verified against a real
   PostgreSQL 16 with these migrations: `RECORD-PRESENT` on a seeded row, `RECORD-GAP` after deleting
   it (`reproduction.md` §§4-5).

## 6. ⛔ What this does NOT unblock: eviction stays off

It would be easy to read "the record is being written" as "the record is a complete copy, so `#13989`'s
eviction can be armed". **It is not, and it must not be.**

`record_write_failures.write_failed: 161`, every one with `durability: "lost"` — 161 writes that
reached **neither** store: no journal line and no record row (`record_write_failures_durability`
splits the family by exactly that fact, `#14860`). Against `record_writes_applied: 3099` that is
roughly one in twenty. Evicting a node "to Postgres" while one write in twenty reached no store at
all is still deletion — and worse than the rate suggests, because those 161 records are
unrecoverable rather than merely behind (§4). The fraction is smaller than `#15170` assumed and it is
not zero.

So the two conclusions do not move:

- **`#13989`'s eviction stays UNARMED** until `record_write_failures` is flat at zero with
  `durability: "lost"` empty, and `tools/record_tenant_count.py` reports `RECORD-PRESENT` for every
  tenant whose graph is over the cap. That verdict is decided on the **data** tables only
  (`node_identity`, `relation`, and `record_projection.NODE_TABLES`) — never on `record_cursor` or a
  derived feed, because the allocator's own row exists on any armed deployment, and a deletion guard
  that a bookkeeping row satisfies is not a guard (#15176 review P1). (`journal_event` is excluded
  for a different reason from `graph_event`: it is the journal's own record copy — the thing
  `replay()` materialises nodes FROM — and a journal-only record has projected no nodes. The verdict
  asks whether the tenant's NODE data reached the record.)
  ⛔ **`RECORD-PRESENT` is a FLOOR, not a reconciliation.** It states "this tenant's record holds at
  least one DATA row", so a graph of 10,000 nodes whose record kept a single `point` row satisfies it.
  It is therefore a **necessary** condition on arming eviction and never a sufficient one: arming still
  requires a reconciliation of the record's population against the graph's. The tool prints the one
  comparison that is dimensionally sound — the `node_identity` row count (one row per **(label, key)
  the projection FILED** under one of the six labels that index records — Point, Event, Subject,
  Object, Source, Session — which is **not** "one row per node": a node of those six the record
  never filed has ZERO rows, which is this tool's own premise, and a node filed under two of them
  has two) beside `--graph-resident`, which must be stated on that SAME axis — how many identity
  rows the graph's nodes would file under those same six — and warns when the record holds FEWER of
  those rows than the graph has. ⛔ A six-label NODE COUNT is a FLOOR, not that number, and its
  error runs in the direction that HIDES a shortfall: a bare `:Document` is projected as a `Source`,
  so the record files a row for it while a node count scores 0, and every such omission makes the
  count smaller — `row count < resident` stays silent over a real gap. ⛔ Both halves of that axis
  are load-bearing and neither is "every node":
  `node_identity.node_label` is CHECK-restricted to those six
  (`supabase/migrations/20261012000001_record_event_stream.sql:55`) and a graph also holds labels that
  get NO identity row — `:Tag` has no `tag` table in `NODE_TABLES`, so "the record holds no
  `(Tag, key)` identity" (`tortoise/record_projection.py:5578-5581`, again at `:5755`). A
  `MATCH (n:Point)` operand grades Point rows only: over a COMPLETE record the warning can
  never fire on it (six labels' worth of rows never fall below a Point count), and over a
  short record it fires only if the missing rows take the total below that count — weaker
  than it looks, in the direction that hides a shortfall; an all-labels `MATCH (n)` operand
  makes it **false** (it fires on a complete record); both
  were measured against `_render` by the post-merge review, and this is an eviction precondition. Its
  **absence is not proof of completeness**: it fires only on a shortfall in that one reading, and
  nothing here reconciles edges, payloads or per-label populations (#15176 review P2).
- **No graph data may be deleted** on the assumption that the record holds it.

The only thing `#15170`'s correction changes is *which* problem to fix first: not "build the record",
which is built, but **"stop it losing one write in twenty"** — §4 — and **"stop measuring it with an
instrument that returns zero by design"** — §2/§5.

---

⚠️ The health surface is `GET /health` → `.record` (built by `hosted_api._record_health()`,
`tortoise/hosted_api.py:8594`, fed by the `monitoring` counters — ☑ **not** a key of
`monitoring.metrics()`, which carries those counters TOP-LEVEL and has no `record` key at all). It is
fetched here anonymously; `docs/infra-runbook.md` §9 is "Restore a lost cache graph from the record",
and the record's connecting role is documented under `### The record's connecting role`
(`docs/infra-runbook.md:5800`) — ⛔ not `## Secrets Matrix`, which is the table of secret NAMES at
`:4743`. Step 1 there (`:5827`) grants the role `LOGIN` (`ALTER ROLE … LOGIN` at `:5844`), which the
migrations deliberately do not do.

### The signal, run

```bash
# `--graph-resident` is supplied BY THE CALLER: the tool counts the RECORD and has no
# graph handle, by design (one instrument, one store). Supply the figure on the RECORD's
# axis — how many identity rows the graph's nodes would file under those same six labels
# (`node_identity`'s CHECK: Point, Event, Subject, Object, Source, Session).
# ⚠️ A six-label NODE COUNT is a FLOOR, not that number, and the error runs in the
# direction that HIDES a shortfall: a bare `:Document` node is projected as a `Source`,
# so the record files one row for it while the node count scores `0` (its label is
# neither `Source` nor one of the other five), and every such omission makes the count
# smaller — so `row count < resident` stays SILENT over a real gap. That is why the
# comparison is a FLOOR and not a reconciliation — `--graph-resident`'s help says so in
# those words. (The warning line itself attaches FLOOR to the VERDICT — "PRESENT is a
# FLOOR" — and names the operand's axis separately; it does not call the operand a floor.)
# ⚠️ A `MATCH (n:Point)` count is the WRONG dimension: it grades ONE label, so a
# Point-only residency is satisfied while Event/Session/Source rows are missing — the
# shortfall warning goes silent — and a tenant with no Point at all yields `0`, which reads
# as "the graph is empty too". `:GraphEvent` is absent from `node_identity` by design
# (`tortoise/event_record.py:38`), so a label-agnostic `MATCH (n)` over-counts instead.
# ⛔ AND THERE IS NO EXACT CYPHER FOR IT, which is why none is prescribed. `node_identity`
# is keyed `(org_id, graph_id, node_label, node_key)`, so it holds one row per (label, key)
# the PROJECTION FILED, under that write's single label: a `:Tag` node has NO row (no
# `tag` table in `NODE_TABLES`), a `:Document` DOES have one — under `Source`
# (`record_projection.py:1821-1826`). So neither `labels(n)[0] IN (…)` nor a per-label SUM is
# the same operand: the first silently drops a bare `:Document` node the record counts,
# and label ORDER is not guaranteed by the engine (this repo removed a position-keyed
# rule for that reason — `hosted_api.py:16405-16419`, #14593); the second counts a
# multi-label node once per matching label, and multi-label nodes are REAL rather than a
# lone raw-Cypher artifact — `cache_eviction.py:954-956` measures three (`(n:Point:Object)`,
# `(e:Object:Event)`, `(n:Document:Source)`) and `hosted_api.py:16394-16397` names four more
# (`(:Point:Source)`, `(:Object:Source)`, `(:Event:Source)`, `(:Subject:Source)`) — while the
# identity insert is emitted ONCE per journal record under that record's single
# `node.label` (`record_projection.py:4174-4196`). `cache_eviction.py:956-980` names
# `sum(resident_counts().values())` as the mistake to avoid.
# Supply it and the count becomes a verdict (`RECORD-GAP` when the graph has rows and the
# record has none); omit it and an empty record stays UNJUDGED rather than being called
# healthy. Either way the comparison is a FLOOR and not a reconciliation — the wording is
# `--graph-resident`'s help, which states it exactly; the printed warning says "PRESENT is
# a FLOOR" and, in the SAME line, that the operand is ROWS on the record's axis. (The
# warning line that follows carries the six labels and the `node_identity` keying, not
# that clause.)
uv run python tools/record_tenant_count.py \
    --org-id "$ORG_ID" --graph-id "$GRAPH_ID" \
    --graph-resident 120   # ← the graph's IDENTITY-ROW count on those six labels (a
                           #    six-label NODE count is smaller and silences the warning;
                           #    an ALL-labels one can exceed the record instead)
# exit 0 RECORD-PRESENT · 5 EMPTY-SCOPE-UNJUDGED · 3 RECORD-GAP · 4 RECORD-NOT-ARMED · 2 usage · 1 unreadable
# each census statement is bounded transaction-locally by `--statement-timeout`
# (default `DEFAULT_STATEMENT_TIMEOUT_MS`, 30 s): the connect bound does not bound a scan.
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

- `tools/record_tenant_count.py`'s `raw` / `scoped` pair is the **shape** the recommended instrument
  asks for ("compare authorized and bypass-RLS counts"), with one honest difference: `raw` is the
  authorized count with the GUC UNSET, taken on the same non-bypassing role — it is not a bypass-RLS
  count, and `scope_connection()` would refuse a bypassing role outright
  (`record_projection.py:7992-8055`). So the pair shows the boundary's effect (`raw 0 / scoped N`),
  which is what `#15170` needed; it does not and cannot supply the instrument's privileged second leg.
  The same source's **per-tenant** framing is the part that transfers, and it is what §5 item 2 asks
  for.
- The alert condition the standard names — per-tenant watermark age **and** per-tenant count divergence —
  is the one `§5` item 2 asks for and this deployment does not have. What it has is a process-wide
  counter that was already red.

⚠️ Single external source (one search, one engine) — recorded as **single-source** per the research
skill's confidence tiers. It is corroboration of an argument already closed from this repo's own
migration, policy and test, not the basis of it.
