# Reproduction transcript — #15170, executed 2026-12-04

Real PostgreSQL 16, carrying **the repo's own record migrations in order** (applied with
`psql -f` from `supabase/migrations/`, so the tables, the constraints, the tenancy role and the
`*_app_tenant` RLS policies are the shipped ones — none hand-written here). The role's **credential** is
the one thing that is not: the migration ships the role `NOLOGIN` and provisioning its `LOGIN` is
an operator act — disclosed as (4) below, because a reader replaying this on a migrations-only
database hits `FATAL: role … is not permitted to log in` before the artifact appears.

⚠️ **Five elisions, disclosed so this reads as a transcript rather than as a command you can paste**
(#15176 review P2):

1. **Redactions.** `org_aaa…` and the DSN's password are elided with `…`; the tool echoes `--org-id`
   verbatim, so the output lines below show the unredacted org id while the invocation shows the
   redacted one. Nothing else differs between the invocation and what ran.
2. **Parent rows, seeded before step 1 and not shown.** Every record row reaches those two
   parents, but only ONE holds both FKs directly: `node_identity` references
   `public.organizations(id)` and `public.graphs(org_id, id)`
   (`supabase/migrations/20261012000001_record_event_stream.sql:53,70`), while the node tables
   reach them THROUGH it (`20261012000003_record_epistemic.sql:119-120` for `point`) and the rest
   FK `public.graphs` directly (`:183`; `20261012000001_record_event_stream.sql:91`), so the
   scratch database carried those two parent rows already. They are omitted because they are
   uninteresting, **not** because they were absent — the inserts in step 1 below would abort with
   `23503` without them. No migration seeds a `graphs` row
   for a hand-picked `g_<hex>` (`20261028000001_graphs_default_row_stable_id.sql:133-146` inserts only
   `g_<random hex>` for orgs carrying a `graph_name`), so a reader replaying this on a fresh database
   must create the `organizations` and `graphs` rows **first**. The repo's own posture test seeds both
   for the same reason (`supabase/tests/20261022000001_record_tenancy_posture.sql:58,62`).
3. **The command prefix in §5 is abbreviated**, and it is the one elision here that changes the
   INVOCATION rather than the output: `$ … tools/record_tenant_count.py …` stands for the same
   `TORTOISE_RECORD_DSN=… uv run python` prefix §4 spells in full (`…` is the DSN password, item 1).
   It is abbreviated because §5 is about the verdict, not the invocation — §4 is where the
   invocation is the subject.
4. **The app role's `LOGIN` and password, provisioned out of band and not shown.** This is the
   second prerequisite a replaying reader cannot infer (item 2, the parent rows, is the first — the
   other items are an abbreviation, a redaction and an output omission, none of them a
   precondition), and it is disclosed here because it fails on a database carrying
   ONLY the migrations. The migration creates the role passwordless and `NOLOGIN`
   on purpose — `CREATE ROLE tortoise_record_app NOLOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB
   NOCREATEROLE` (`supabase/migrations/20261025000001_record_tenancy_role_and_guc.sql:113-114`) — and
   says why: *"Granting the role `LOGIN` and setting its password is an OPERATOR act, done once"*
   (`:76-78`), recorded in `docs/infra-runbook.md` → `### The record's connecting role`
   (`:5800`), whose step 1 — "Give the role a login credential, once, out of band" (`:5827`) — runs
   `ALTER ROLE tortoise_record_app LOGIN` at `:5844`; that box's role was
   granted it on 2026-10-26, `#9548`. ⛔ Not `## Secrets Matrix` (`:4743`): that heading is the
   table of secret NAMES, and the procedure is a `###` SUBSECTION of that SAME section, not a
   separate top-level one — `### The record's connecting role` (`:5800`), 1,057 lines below
   `:4743` — and the migration's own decision text names that same section. So step 2's
   `psql -U tortoise_record_app` and step 4's DSN are only reachable **after** that one operator
   step — on a migrations-only database the first fails with
   `FATAL: role "tortoise_record_app" is not permitted to log in`. The tables, constraints, role and
   policies above really are the shipped ones; the CREDENTIAL is not, and cannot be, since a password
   in a migration is a credential in git (#15170 post-merge review, P2).
5. **§5's per-table census rows are omitted.** `_render` appends one
   `<table> scoped=… raw=…` line (the render pads the columns) for EVERY counted table on every
   verdict except `RECORD-NOT-ARMED` (`tools/record_tenant_count.py:700-703`), so §5's real output
   carries twelve of them between the `scoped rows:` summary and `exit 3` — all `0`, since the two
   `DELETE`s above empty the only two tables that held a row. They are quoted in full in §4 and
   dropped here because §5 is about the verdict, not the census. ⛔ Nothing else is dropped from
   either block: item 1 covers the redactions, items 2 and 4 the prerequisites, item 3 the
   invocation's prefix, and this item the one output omission (#15208 review, P1).

```sql
postgres=# select policyname, cmd, qual from pg_policies where tablename='point';
 point_read_org   | SELECT | (org_id = current_setting('app.current_org_id'::text, true))
 point_service_role_all | ALL | true
 point_app_tenant | ALL    | (org_id = current_setting('app.current_org_id'::text, true))

postgres=# select rolname, rolbypassrls, rolsuper from pg_roles
             where rolname in ('tortoise_record_app','postgres');
 postgres            | t | t      <- the owner; NOT the record's DSN (§ item 2 of
 tortoise_record_app | f | f         migration 20261025000001 — the app role)
```

## 1. A row exists — as the owner

```sql
postgres=# insert into public.node_identity (org_id, graph_id, node_label, node_key)
           values ('org_aaa…','g_2b7e4c9d1a6f8035','Point','p_1');
postgres=# insert into public.point (org_id, graph_id, node_key, id, content)
           values ('org_aaa…','g_2b7e4c9d1a6f8035','p_1','p_1','a real point');
postgres=# select 'point rows='||count(*) from public.point;
 point rows=1
```

## 2. The operator's LITERAL command, as the app role — `#15170`'s measurement, reproduced

```console
$ psql -U tortoise_record_app -d rec -c "select 'point='||count(*) from public.point"
 point=0
$ psql -U tortoise_record_app -d rec -c "select 'distinct orgs='||count(distinct org_id) from public.point"
 distinct orgs=0
```

**`point=0`, `distinct orgs=0`, and no error** — over a table that provably holds 1 row (step 1) and
that the owner still reads as 1 (step 3). This is `#15170`'s exact `(rows, distinct orgs)` pair.

## 3. The same row, as the owner

```console
$ psql -U postgres -d rec -c "select 'point='||count(*) from public.point"
 point=1
```

## 4. `tools/record_tenant_count.py` — scoped, it answers

```console
$ TORTOISE_RECORD_DSN=postgresql://tortoise_record_app:…@127.0.0.1:15432/rec \
  uv run python tools/record_tenant_count.py --org-id org_aaa… --graph-id g_2b7e4c9d1a6f8035 \
      --graph-resident 1
RECORD-PRESENT — org_id=org_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa graph_id=g_2b7e4c9d1a6f8035
  scoped rows: 2  (unscoped rows: 0)
  ⚠️ the unscoped count is 0 while the scoped count is not — this IS the #15170 artifact:
     the tenant GUC is the difference, and an ad-hoc `psql` on this DSN cannot see the rows.
  event              scoped=0        raw=0
  graph_event        scoped=0        raw=0
  journal_event      scoped=0        raw=0
  node_identity      scoped=1        raw=0
  object             scoped=0        raw=0
  point              scoped=1        raw=0
  record_cursor      scoped=0        raw=0
  relation           scoped=0        raw=0
  session            scoped=0        raw=0
  session_narrative  scoped=0        raw=0
  source             scoped=0        raw=0
  subject            scoped=0        raw=0
exit 0
```

⚠️ **`record_cursor scoped=0` above is a property of THIS scratch database, not of the
production one.** Nothing here armed the allocator, so no cursor row was ever inserted. On the
deployment this tool is for — `TORTOISE_RECORD_ALLOCATE=1`, writes applying — the allocator row
exists (`record_allocator.SEED_SQL`), and it is the reason the verdict is decided on the DATA
tables rather than on the whole census: counting the cursor would have answered `RECORD-PRESENT`
over a record with every node table empty, and `RECORD-GAP` could never have fired (#15176 review
P1). The transcript above is left exactly as it ran; this note is commentary, not part of it. The
tool's render line has since gained the decisive readings — it now prints
`scoped rows: N  (data rows, all data tables: D  unscoped rows: R  identity rows: I  graph
resident: G)` (the `identity rows` and `graph resident` fields only when the census scoped
`node_identity` / `--graph-resident` was supplied, both of which the invocations in §4 and §5 do), so a
reader who runs the tool today sees **three** more fields than the `scoped rows: 2  (unscoped rows:
0)` line above and than the `scoped rows: 0  (unscoped rows: 0)` line in §5. `identity rows` is the one
reading comparable to `graph resident` — `node_identity` holds one row per **(label, key) the
projection FILED**, which is **not** "one row per node of the six": a node of those labels the
record never filed has zero rows, and a node filed under two of them has two (its CHECK,
`supabase/migrations/20261012000001_record_event_stream.sql:55`) — while
`data rows, all data tables` sums ≈2 rows per node plus one per edge, which is why the shortfall
warning is keyed on the former and the latter is labelled as a row sum (#15176 review P3).

## 5. The tool also detects a REAL gap (so it is a signal, not a rubber stamp)

```console
$ psql -U postgres -d rec -c "DELETE FROM public.point; DELETE FROM public.node_identity;"
$ … tools/record_tenant_count.py --org-id org_aaa… --graph-id g_2b7e4c9d1a6f8035 --graph-resident 1
RECORD-GAP — org_id=org_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa graph_id=g_2b7e4c9d1a6f8035
  scoped rows: 0  (unscoped rows: 0)
exit 3
```

`--graph-resident 1` is the IDENTITY-ROW count the CALLER takes from the graph, over the six labels
`node_identity` indexes (see `README.md` §6 for what that figure can and cannot be) — ⛔ and a
six-label NODE count is NOT it: it is smaller, so it silences the warning rather than tightening it. ⛔ Not "the graph's node
count": an all-labels count over-states this reading, because the record's identity rows exist only
for those six (`:Tag` has none at all — `record_projection.py:5578-5581`). ⛔ And not a
tidy per-label sum either, nor `labels(n)[0]`: `node_identity` is keyed
`(org_id, graph_id, node_label, node_key)`, so its rows are one per (label, key) the PROJECTION
filed, under that write's single label — a `:Document` gets one under `Source`
(`record_projection.py:1821-1826`), and label ORDER is not guaranteed by the engine
(`hosted_api.py:16405-16419`). A per-label SUM is not this figure either: it counts a
multi-label node once per matching label, and multi-label nodes are real —
`cache_eviction.py:954-956` measures three and `hosted_api.py:16394-16397` names four more —
while the identity insert is emitted once per NODE the plan writes, under that node's single
`node.label` (`record_projection.py:4174-4196`) — so a `TurnsRecorded` record, whose payload is a
`turns` LIST (`:6606-6608`), emits ONE insert PER TURN, still all under `Point` (`:6644-6659`).
So the **comparison** is a **FLOOR**, not a reconciliation — `--graph-resident`'s help states
it in those words — and the printed warning attaches FLOOR to the VERDICT ("PRESENT is a
FLOOR") while naming the operand's axis separately; neither surface calls the *operand* a
floor. Without it the same empty record is
`EMPTY-SCOPE-UNJUDGED` (exit 5) — a count is a fact about one store; emptiness is a fact about two.

## What this proves, and what it does not

**Proves:** (a) an unscoped `count(*)` on the record's own app-role DSN returns `(0, 0)` for every
record table over a populated record, with no error — `#15170`'s measurement is that artifact;
(b) a scoped count through `record_projection.scope_connection()` returns the population;
(c) the two counts on one connection, in one transaction, are the difference the boundary makes.

**Does not prove:** that every row `#15170` expected is present in production. That needs the scoped
count run against the production DSN (`tools/record_tenant_count.py --org-id … --graph-id …
--graph-resident …`), which this lane has no credential for. The evidence that the production write
path is live is separate and is the `/health` counter in the README (`record_writes_applied: 3099`,
`record_last_write_at` = instant of the read).
