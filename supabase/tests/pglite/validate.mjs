// PGlite harness — validate Supabase control-plane migrations + SQL assertion
// suites WITHOUT Docker (issue #770). Supabase-local bootstrap (roles,
// default privileges, auth schema with auth.uid()/auth.jwt() GUC shims),
// applies EVERY migration in supabase/migrations (version order), then runs ALL assertion suites
// (0006–0009 from #769, 0010 from #770, 2026 token suites, 20260827000001 blog CMS) with ON_ERROR_STOP semantics.
//
// Run:   npm install   (once, in this directory)
//        npm run validate
// Exit:  0 = all migrations applied + all assertions passed; 1 = any failure.
import { PGlite } from '@electric-sql/pglite';
import { pg_trgm } from '@electric-sql/pglite/contrib/pg_trgm';
import { deepStrictEqual } from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = join(HERE, '..', '..', '..');
const MIG_DIR = join(REPO_ROOT, 'supabase', 'migrations');
const TESTS_DIR = join(REPO_ROOT, 'supabase', 'tests');

// Migration files are immutable history. The C8 rollback drill below REPLAYS
// the C1 migration text, which predates the #3543 tenancy rename
// (teams→organizations, team_id→org_id, the tenant GUC, the graphs indexes) —
// so on the renamed schema its raw text no longer applies. Map only the
// executable vocabulary; the `team:manage` scope VALUE is deliberately NOT
// touched (renaming it would need an UPDATE of live rows — the forbidden
// data migration).
function applyPostRenameVocabulary(sql) {
  return sql
    .replace(/public\.teams\b/g, 'public.organizations')
    .replace(/\bidx_graphs_team_id\b/g, 'idx_graphs_org_id')
    .replace(/\buq_graphs_team_name_active\b/g, 'uq_graphs_org_name_active')
    .replace(/\bcurrent_team_id\b/g, 'current_org_id')
    .replace(/\bteam_id\b/g, 'org_id');
}

// ── Split a migration file into its TOP-LEVEL statements ────────────────────
// A per-statement apply (`psql -f`, autocommit per statement) executes them one
// at a time and can STOP between any two. The 20261023000002 drill reproduces
// that by replaying them one at a time and checking the trigger after EVERY
// prefix, so the splitter must be faithful: comments are carried with their
// statement, and a dollar-quoted `DO $$ … $$` body (which itself contains `;`)
// must count as ONE statement — that is the property the drill asserts.
function splitTopLevelStatements(sql) {
  const out = [];
  let buf = '';
  let i = 0;
  while (i < sql.length) {
    const ch = sql[i];
    const two = sql.slice(i, i + 2);
    if (two === '--') {
      const nl = sql.indexOf('\n', i);
      const end = nl === -1 ? sql.length : nl + 1;
      buf += sql.slice(i, end);
      i = end;
      continue;
    }
    if (two === '/*') {
      const close = sql.indexOf('*/', i + 2);
      const end = close === -1 ? sql.length : close + 2;
      buf += sql.slice(i, end);
      i = end;
      continue;
    }
    if (ch === "'") {
      // single-quoted literal — '' is an escaped quote, not a terminator
      let j = sql.indexOf("'", i + 1);
      if (j === -1) throw new Error('unterminated single-quoted literal');
      while (sql[j + 1] === "'") j = sql.indexOf("'", j + 2);
      if (j === -1) throw new Error('unterminated single-quoted literal');
      buf += sql.slice(i, j + 1);
      i = j + 1;
      continue;
    }
    if (ch === '"') {
      const close = sql.indexOf('"', i + 1);
      if (close === -1) throw new Error('unterminated quoted identifier');
      buf += sql.slice(i, close + 1);
      i = close + 1;
      continue;
    }
    if (ch === '$') {
      const m = /^\$[A-Za-z_0-9]*\$/.exec(sql.slice(i));
      if (m) {
        const tag = m[0];
        const close = sql.indexOf(tag, i + tag.length);
        if (close === -1) throw new Error(`unterminated dollar-quoted block ${tag}`);
        buf += sql.slice(i, close + tag.length);
        i = close + tag.length;
        continue;
      }
    }
    if (ch === ';') {
      out.push(buf);
      buf = '';
      i += 1;
      continue;
    }
    buf += ch;
    i += 1;
  }
  if (buf.trim()) out.push(buf);
  // A chunk of nothing but whitespace/comments is not a statement.
  return out.filter((chunk) =>
    chunk.replace(/--[^\n]*/g, '').replace(/\/\*[\s\S]*?\*\//g, '').trim().length > 0);
}

const db = new PGlite({ extensions: { pg_trgm } });

// ── Supabase-local bootstrap (roles, default privileges, auth schema) ──
// Shared with `.github/workflows/record-backup.yml`'s restore drill so the
// two cannot drift.
await db.exec(readFileSync(join(HERE, 'bootstrap.sql'), 'utf8'));

// ── Apply migrations 0001-20260813000005 in order ──
// NOTE (harness-local): 0014 ships metering_increment(text, text, integer);
// 20260813000002 replaces it with a 4-arg variant WITH defaults. CREATE
// OR REPLACE cannot match across different arg lists → an overload is
// created, and the migration's unqualified `GRANT ... ON FUNCTION
// metering_increment` becomes ambiguous ("function name is not unique").
// Real deployments hit the same path; the end state is the single 4-arg
// function. Drop the stale 3-arg overload before applying so the harness
// mirrors that end state exactly.
// ENUMERATED FROM DISK, in the APPLIER'S order — the VERSION substring compared
// as a string. (A name that does not match `^([0-9]+)_` falls back to the whole
// filename below, which is unreachable for an APPLIED migration: the CLI skips
// those, so they never hold a definition — the fallback only keeps the sort total.)
// `supabase db push` re-sorts local paths
// by the version before applying (`sortMigrationPathsByVersion` in
// `apps/cli/src/command-internal/migration-history.ts`, v2.122.1), so the replay
// below should use its key. The two orders agree UNLESS one version is a proper
// PREFIX of another (`2026111700_…` vs `20261117000003_…`: `'0'` < `'_'` sorts
// the older name last by filename, while the version compare puts the longer one
// last) — unequal WIDTH alone is not enough, and this tree has 72 fourteen-digit
// and 16 four-digit prefixes yet no prefix pair, so both orders are identical
// here today: this is a guard against a permitted shape, not a repair of today's
// replay. (`check-migration-append-only` accepts ANY digit count, so the shape
// is reachable by a future correction.)
// A hand-pinned array is what silently drifted: at #3543 it listed 31 of the
// 38 migrations on disk, so 20260817000001 / 20260829000001 / 20260830000001 /
// 20260907000001 / 2026090900000{1,2,3} were never applied by the harness,
// and a migration added later would be silently uncovered again. Enumerating
// the directory makes "every migration on disk is applied" a structural
// property — a new migration cannot ship uncovered.
const versionOf = (f) => (f.match(/^([0-9]+)_/) || [, f])[1];
const files = readdirSync(MIG_DIR)
  .filter((f) => f.endsWith('.sql'))
  .sort((a, b) => (versionOf(a) < versionOf(b) ? -1 : versionOf(a) > versionOf(b) ? 1 : 0));

// ── Extensions PGlite does not ship ─────────────────────────────────────────
// ⛔ A MIGRATION THAT NEEDS ONE CANNOT BE APPLIED HERE, AND SAYING SO IS THE
// POINT — this harness's contract is "every migration on disk is applied or
// NAMED", never "silently skipped". Measured on `@electric-sql/pglite` 0.5.4
// AND 0.5.16 (both `npm pack`ed and listed): the package ships 32 contrib
// extensions and `vector` (pgvector) is not among them, so
// `CREATE EXTENSION vector` raises and — because `process.exit(1)` is on the
// first failure — ONE such migration would red this drill for every lane.
//
// The compensating control is NOT a comment: `#11642` switched the
// `test-record-postgres` job's provisioner to the `pgvector/pgvector:pg16`
// image, so the record legs apply these same files against a REAL Postgres
// WITH pgvector. This list is the disclosure, that job is the coverage.
//
// ⛔ The coverage is `test-record-postgres` and the file it arms,
// `tests/test_11642_vector_move_live.py` — NOT `tools/embedding_residual_scan.py`,
// which an earlier draft of this sentence also credited. A residual scan READS a
// record that already has the migration applied and applies nothing; naming it
// beside the job made the disclosure read stronger than it was (#11660 review
// round 6, P3-9).
const PGLITE_MISSING_EXTENSIONS = {
  vector: 'pgvector — applied for real by the test-record-postgres job '
        + '(pgvector/pgvector:pg16, running tests/test_11642_vector_move_live.py)',
};
// ⛔ THE PROBE READS EXECUTABLE SQL, NEVER PROSE (#16015). A `CREATE EXTENSION
// vector` inside a `--` comment is not an extension requirement, and matching it
// SILENTLY dropped that migration from this drill — the file skipped, the run
// still exited 0, and a `CREATE POLICY … USING (org_id IN (SELECT
// public.user_org_ids()))` naming a function that does not exist anywhere in the
// tree was reported as covered. That is the fail-open shape this harness exists
// to prevent, so comments are stripped before the probe. String literals are
// preserved (a `'--'` inside a literal is data, not a comment), and over-stripping
// can only make this stricter: an extension the probe then misses is attempted
// and raises here (red), never skipped silently.
function stripSqlComments(sql) {
  let out = '';
  let i = 0;
  while (i < sql.length) {
    const ch = sql[i];
    if (ch === "'") {
      // Single-quoted literal, with '' as the escape — copy verbatim.
      out += ch;
      i += 1;
      while (i < sql.length) {
        out += sql[i];
        if (sql[i] === "'") {
          if (sql[i + 1] === "'") { out += sql[i + 1]; i += 2; continue; }
          i += 1;
          break;
        }
        i += 1;
      }
      continue;
    }
    if (ch === '-' && sql[i + 1] === '-') {
      while (i < sql.length && sql[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && sql[i + 1] === '*') {
      i += 2;
      while (i < sql.length && !(sql[i] === '*' && sql[i + 1] === '/')) i += 1;
      i += 2;
      // A newline keeps `--` line structure (and line numbers) intact.
      out += '\n';
      continue;
    }
    out += ch;
    i += 1;
  }
  return out;
}
const skipped = [];
for (const f of files) {
  const sql = readFileSync(`${MIG_DIR}/${f}`, 'utf8');
  const executable = stripSqlComments(sql);
  const needs = Object.keys(PGLITE_MISSING_EXTENSIONS).filter((ext) =>
    new RegExp(`CREATE\\s+EXTENSION\\s+(?:IF\\s+NOT\\s+EXISTS\\s+)?["']?${ext}\\b`, 'i')
      .test(executable));
  if (needs.length) {
    skipped.push(`${f} (needs ${needs.join(', ')})`);
    console.log(`⊘ migration ${f} SKIPPED — needs the \`${needs.join(', ')}\` `
      + `extension, which this harness cannot provide: ${PGLITE_MISSING_EXTENSIONS[needs[0]]}`);
    continue;
  }
  try {
    if (f === '20260813000002_metering_nodes_written.sql') {
      await db.exec('DROP FUNCTION IF EXISTS public.metering_increment(text, text, integer);');
    }
    if (f === '20261029000001_record_point_cache_tier.sql') {
      // #10017 R2 — seed the POISONED row this migration has to clean before its
      // constraint can validate existing rows. Before this file `cache_tier` was
      // not a column, not in `_META_KEYS` and not refused, so a caller-supplied
      // prop of that name went into the props tail. Without this seed the file is
      // applied to empty tables and its data path is exercised by nothing — while
      // on a real tenant ONE such row aborts the whole migration
      // (`check constraint … is violated by some row`), taking the column and the
      // index with it and leaving step 7 unable to deploy.
      await db.exec(`
        -- Its OWN tenant, not the #9881 block's: a future edit there must not be
        -- able to break this data path, and the errors would name the wrong file.
        INSERT INTO public.organizations (id, name, graph_name)
          VALUES ('10017-cache-tier-org', '10017-cache-tier-org',
                  'org_10017-cache-tier-org')
          ON CONFLICT DO NOTHING;
        INSERT INTO public.graphs (id, org_id, name, namespace)
          VALUES ('10017-cache-tier-graph', '10017-cache-tier-org',
                  '10017-cache-tier-graph',
                  'org_10017-cache-tier-org_10017-cache-tier-graph')
          ON CONFLICT DO NOTHING;
        INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
          VALUES ('10017-cache-tier-org','10017-cache-tier-graph','Point',
                  'cache-tier-poison')
          ON CONFLICT DO NOTHING;
        -- chk_point_node_key_is_contract_key requires node_key = id, and id is a
        -- COLUMN: the props tail cannot satisfy it. kept is the CONTROL: it is
        -- not the reserved name, so a backfill that wipes the tail must be seen.
        INSERT INTO public.point (org_id, graph_id, node_key, node_label, id, props)
          VALUES ('10017-cache-tier-org','10017-cache-tier-graph',
                  'cache-tier-poison','Point','cache-tier-poison',
                  '{"cache_tier": "record_only", "kept": "yes"}'::jsonb)
          ON CONFLICT DO NOTHING;
      `);
    }
    if (f === '20261027000001_record_semantic_id_key.sql') {
      // #9881 — seed the PRE-MOVE shape so this migration's RE-KEY runs on real
      // rows. Without it the file is applied to empty tables, and its whole data
      // path (identity parents, relation endpoints, node keys, orphan cleanup)
      // could be deleted with every suite still green — which is exactly how a
      // re-key that ABORTS on a populated table (the `node_key = name` CHECK
      // firing against `SET node_key = id`) stayed invisible to review. The
      // `#9881` leg below asserts the post-move state of these four rows.
      await db.exec(`
        INSERT INTO public.organizations (id, name, graph_name)
          VALUES ('9881-mig-org', '9881-mig-org', 'org_9881-mig-org')
          ON CONFLICT DO NOTHING;
        INSERT INTO public.graphs (id, org_id, name, namespace)
          VALUES ('9881-mig-graph', '9881-mig-org', '9881-mig-graph',
                  'org_9881-mig-org_9881-mig-graph')
          ON CONFLICT DO NOTHING;
        INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
          VALUES ('9881-mig-org','9881-mig-graph','Object','Acme'),
                 ('9881-mig-org','9881-mig-graph','Object','Beta'),
                 ('9881-mig-org','9881-mig-graph','Subject','team-x')
          ON CONFLICT DO NOTHING;
        INSERT INTO public.object (org_id, graph_id, node_key, id, name, object_kind)
          VALUES ('9881-mig-org','9881-mig-graph','Acme','obj-acme','Acme','org'),
                 ('9881-mig-org','9881-mig-graph','Beta','obj-beta','Beta','org')
          ON CONFLICT DO NOTHING;
        INSERT INTO public.subject (org_id, graph_id, node_key, id, name, subject_kind)
          VALUES ('9881-mig-org','9881-mig-graph','team-x','sub-team','team-x','team')
          ON CONFLICT DO NOTHING;
        -- BOTH endpoints are name-keyed, so the re-key has to move both halves
        -- of the edge (and neither endpoint is a Point, which the record-count
        -- assertions elsewhere in this harness own).
        INSERT INTO public.relation (org_id, graph_id, rel_type, src_label, src_key,
                                     tgt_label, tgt_key, idx)
          VALUES ('9881-mig-org','9881-mig-graph','ownedBy','Object','Acme',
                  'Subject','team-x',0)
          ON CONFLICT DO NOTHING;
      `);
    }
    if (f === '20260919000001_metering_period_end_repair.sql') {
      // #4216: seed a HALF-KNOWN subscription anchor so this migration's
      // DEPLOY-TIME one-time SELECT is exercised. The repair suites test the
      // FUNCTION, not the wiring — without this seed, deleting the migration's
      // trailing `SELECT public.metering_repair_period_bounds();` leaves the
      // whole harness green while every pre-existing half-written row stays
      // unmeterable (the symptom #4216 exists to remove).
      await db.exec(`INSERT INTO public.organizations
          (id, name, graph_name, subscription_id,
           current_period_start, current_period_end)
        VALUES ('4216-migrate-seed', '4216-migrate-seed',
                'org_4216-migrate-seed', 'sub_migrate_seed',
                '2026-11-15T00:00:00+00:00', NULL);`);
    }
    if (f === '20260925000001_oauth_referential_integrity.sql') {
      // #3036: seed a DIRTY pre-migration DB. The FKs do not exist yet, so a
      // dangling pointer is legal to insert here; only the migration's own
      // backfill UPDATE (step 1) can null it. Without this seed, deleting the
      // migration's repair statements leaves the whole harness green — the
      // suite's behaviour would still pass on a clean DB and the re-apply drill
      // runs on a DB with no dangling rows. This is the #4216 pattern applied
      // to #3036: put the dirty row BEFORE the migration so the migration text
      // is the thing under test.
      await db.exec(`
        INSERT INTO public.organizations (id, name, graph_name)
          VALUES ('3036-preseed-org', '3036-preseed-org', 'org_3036-preseed-org');
        INSERT INTO public.oauth_clients (id, client_name)
          VALUES ('3036-preseed-client', '3036-preseed-client');
        INSERT INTO public.oauth_access_tokens
          (id, token_hash, client_id, user_id, org_id, expires_at, refresh_token_id)
        VALUES ('3036-preseed-access', '3036-preseed-h', '3036-preseed-client',
                '3036-preseed-user', '3036-preseed-org',
                now() + interval '1 hour', '3036-preseed-missing-refresh');
        INSERT INTO public.oauth_refresh_tokens
          (id, token_hash, client_id, user_id, org_id, expires_at, rotated_from)
        VALUES ('3036-preseed-refresh', '3036-preseed-hr', '3036-preseed-client',
                '3036-preseed-user', '3036-preseed-org',
                now() + interval '1 hour', '3036-preseed-missing-ancestor');
        -- Valid links the repair must NOT touch: an access→refresh pair AND a
        -- refresh→ancestor CHAIN link. Without them the assertion only proves
        -- the DANGLING branch, and an over-broad predicate (the AND NOT EXISTS
        -- guard dropped from EITHER repair) would silently NULL valid
        -- provenance links and still pass. The chain link is what covers the
        -- SECOND repair statement (rotated_from).
        INSERT INTO public.oauth_refresh_tokens
          (id, token_hash, client_id, user_id, org_id, expires_at, rotated_from)
        VALUES ('3036-preseed-good-ancestor', '3036-preseed-hga2', '3036-preseed-client',
                '3036-preseed-user', '3036-preseed-org',
                now() + interval '1 hour', NULL);
        INSERT INTO public.oauth_refresh_tokens
          (id, token_hash, client_id, user_id, org_id, expires_at, rotated_from)
        VALUES ('3036-preseed-good-refresh', '3036-preseed-hgr', '3036-preseed-client',
                '3036-preseed-user', '3036-preseed-org',
                now() + interval '1 hour', '3036-preseed-good-ancestor');
        INSERT INTO public.oauth_access_tokens
          (id, token_hash, client_id, user_id, org_id, expires_at, refresh_token_id)
        VALUES ('3036-preseed-good-access', '3036-preseed-hga', '3036-preseed-client',
                '3036-preseed-user', '3036-preseed-org',
                now() + interval '1 hour', '3036-preseed-good-refresh');
      `);
    }
    if (f === '20260925000002_oauth_redemption_state.sql') {
      // #3027: seed a CONSUMED pre-migration code (the `redemption_state` column
      // does not exist yet). Only this migration's own backfill UPDATE can make
      // it terminal, so deleting the backfill reds here — the #4216/#3036 pattern.
      // A second row is left UNCONSUMED, so an over-broad backfill (one that
      // burns every row instead of `used_at IS NOT NULL`) reds too.
      await db.exec(`
        INSERT INTO public.organizations (id, name, graph_name)
          VALUES ('3027-preseed-org', '3027-preseed-org', 'org_3027-preseed-org');
        INSERT INTO public.oauth_clients (id, client_name)
          VALUES ('3027-preseed-client', '3027-preseed-client');
        INSERT INTO public.oauth_codes
          (code_hash, client_id, user_id, org_id, redirect_uri, code_challenge,
           expires_at, used_at)
        VALUES ('3027-preseed-used', '3027-preseed-client', '3027-preseed-user',
                '3027-preseed-org', 'https://app.example/cb', 'challenge',
                now() + interval '10 min', now());
        INSERT INTO public.oauth_codes
          (code_hash, client_id, user_id, org_id, redirect_uri, code_challenge,
           expires_at, used_at)
        VALUES ('3027-preseed-unused', '3027-preseed-client', '3027-preseed-user',
                '3027-preseed-org', 'https://app.example/cb', 'challenge',
                now() + interval '10 min', NULL);
      `);
    }
    if (f === '20261021000001_blog_author_identity.sql') {
      // #1383: seed the THREE rows the migration's deploy-time BACKFILL acts on.
      // A backfill is already history when a suite runs, so without this seed the
      // suite could only assert the column's shape and the whole backfill could
      // be deleted with the harness still green (the #4216/#3036/#3027 pattern).
      //
      //  * anon              — carries the RETIRED default 'Tortoise team', plus an
      //                        explicit updated_at and the three audit columns.
      //                        After the migration: author + image rewritten,
      //                        updated_at and the audit columns untouched (the
      //                        trigger is disabled around the UPDATE).
      //  * named             — a deliberately-set author. After the migration:
      //                        unchanged, so the backfill's guard cannot be
      //                        over-broad.
      //  * named-null-image  — ALREADY carries the real author but no avatar, so
      //                        only the SECOND pass can give it one (pass 1's guard
      //                        is `author = 'Tortoise team'`). Without this row,
      //                        deleting pass 2 left the whole harness green — the
      //                        first pass covered the anon row, and the suite's
      //                        post-migration INSERT row proves the opposite of what
      //                        pass 2 does.
      await db.exec(`
        INSERT INTO public.blog_posts
          (slug, title, author, status, created_at, updated_at, created_by, reviewed_by)
        VALUES ('1383-preseed-anon', '1383 preseed anon', 'Tortoise team', 'draft',
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z',
                'agent-seeded', 'owner-seeded');
        INSERT INTO public.blog_posts
          (slug, title, author, status, created_at, updated_at)
        VALUES ('1383-preseed-named', '1383 preseed named', 'Someone Else', 'draft',
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO public.blog_posts
          (slug, title, author, status, created_at, updated_at)
        VALUES ('1383-preseed-named-null-image', '1383 preseed named null image',
                'Daniel Ospina', 'draft',
                '2026-02-02T00:00:00Z', '2026-02-02T00:00:00Z');
      `);
    }
    if (f === '20261023000002_blog_author_backfill_atomic.sql') {
      // #1383 repair: the forward migration carries the SAME two backfill
      // passes, and on this database 20261021000001 already ran them — so
      // without this seed, deleting either pass from the repair leaves the
      // whole harness green and the repair's coverage is vacuous. Rows are
      // seeded AFTER 20261021000001 applied (this hook runs immediately before
      // this file), which is also the shape a real re-run sees.
      //
      //  * anon       — the RETIRED default plus its own updated_at and audit
      //                 columns: only this migration can rewrite it, and its
      //                 timestamp proves the trigger was disabled across the
      //                 rewrite;
      //  * null-image — already carries the real author with no avatar, which
      //                 ONLY pass 2 can fill (pass 1's guard is 'Tortoise team');
      //  * named      — a deliberately different author WITH an image, so an
      //                 over-broad AUTHOR guard (either pass) reds. It cannot
      //                 red on pass 2's image clause: its author is not
      //                 'Daniel Ospina', so the author conjunct excludes it
      //                 however the image clause is written;
      //  * custom-image — the SHIPPED author with a deliberately DIFFERENT
      //                 avatar. That is the only shape pass 2's
      //                 `AND author_image_url IS NULL` protects, and the only
      //                 row that reds if that conjunct is deleted.
      await db.exec(`
        INSERT INTO public.blog_posts
          (slug, title, author, status, created_at, updated_at, created_by, reviewed_by)
        VALUES ('1383b-preseed-anon', '1383b preseed anon', 'Tortoise team', 'draft',
                '2026-03-03T00:00:00Z', '2026-03-03T00:00:00Z',
                'agent-seeded', 'owner-seeded');
        INSERT INTO public.blog_posts
          (slug, title, author, author_image_url, status, created_at, updated_at)
        VALUES ('1383b-preseed-null-image', '1383b preseed null image',
                'Daniel Ospina', NULL, 'draft',
                '2026-04-04T00:00:00Z', '2026-04-04T00:00:00Z');
        INSERT INTO public.blog_posts
          (slug, title, author, author_image_url, status, created_at, updated_at)
        VALUES ('1383b-preseed-named', '1383b preseed named', 'Someone Else',
                'https://example.com/someone-else.jpg', 'draft',
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO public.blog_posts
          (slug, title, author, author_image_url, status, created_at, updated_at)
        VALUES ('1383b-preseed-custom-image', '1383b preseed custom image',
                'Daniel Ospina', 'https://example.com/custom.jpg', 'draft',
                '2026-06-06T00:00:00Z', '2026-06-06T00:00:00Z');
      `);
    }
    await db.exec(sql);
    console.log(`✓ migration ${f}`);
  } catch (e) {
    console.error(`✗ migration ${f} FAILED:\n  ${e.message.split('\n').slice(0,3).join('\n  ')}`);
    process.exit(1);
  }
}

if (skipped.length) {
  console.log(`\n⚠ ${skipped.length} migration(s) NOT applied by this harness: `
    + `${skipped.join('; ')}`);
  console.log('  Coverage for them is the test-record-postgres CI job '
    + '(pgvector/pgvector:pg16), not this drill — do not read a green run here '
    + 'as those files having been applied.');
}

// ── #4216: the migration's DEPLOY-TIME repair actually ran ──────────────────
// The seed above was inserted BEFORE `20260919000001`, so only the migration's
// own one-time `SELECT` can have completed it. Asserted HERE — before any
// suite — because the repair suite's own function call would otherwise mask a
// missing SELECT.
{
  const r = await db.query(
    "SELECT current_period_end FROM public.organizations WHERE id = '4216-migrate-seed'");
  const got = r.rows[0] ? r.rows[0].current_period_end : undefined;
  if (got === null || got === undefined) {
    console.error('✗ #4216: the migration did NOT repair the seeded NULL-end org — its deploy-time SELECT did not run');
    process.exit(1);
  }
  if (new Date(got).getTime() !== new Date('2026-12-15T00:00:00Z').getTime()) {
    console.error(`✗ #4216: deploy-time repair derived ${got}, expected 2026-12-15T00:00:00Z`);
    process.exit(1);
  }
  await db.exec("DELETE FROM public.organizations WHERE id = '4216-migrate-seed'");
  console.log('✓ #4216: the migration\'s deploy-time repair completed the seeded NULL-end org');
}

// ── #9881: the KEY MOVE's re-key actually ran, on PRE-MOVE rows ─────────────
// The seed above was inserted BEFORE `20261027000001`, so only that migration's
// own steps can have moved it: identity parents, both `relation` endpoints, the
// two node keys, and the cleanup of the abandoned name identities. Asserted
// HERE, against the rows themselves, because every other suite runs AFTER the
// migration and can only see its output — and because applying it to EMPTY
// tables (which is what "apply every migration in order" otherwise does) leaves
// the entire data path deletable with the harness still green.
//
// The measured failure this exists for: with the two `chk_*_node_key_is_contract_key`
// pins left in force, step 3's `SET node_key = id` violates the OLD
// `node_key = name` pin and the migration ABORTS on the first real row
// (`new row for relation "object" violates check constraint …`) — invisible to
// every empty-table application.
{
  const r = await db.query(
    `SELECT
       (SELECT node_key FROM public.object
          WHERE org_id = '9881-mig-org' AND graph_id = '9881-mig-graph'
            AND id = 'obj-acme')                                        AS object_key,
       (SELECT name FROM public.object
          WHERE org_id = '9881-mig-org' AND graph_id = '9881-mig-graph'
            AND id = 'obj-acme')                                        AS object_name,
       (SELECT node_key FROM public.subject
          WHERE org_id = '9881-mig-org' AND graph_id = '9881-mig-graph'
            AND id = 'sub-team')                                        AS subject_key,
       (SELECT src_key FROM public.relation
          WHERE org_id = '9881-mig-org' AND graph_id = '9881-mig-graph'
            AND rel_type = 'ownedBy')                                   AS edge_src_key,
       (SELECT tgt_key FROM public.relation
          WHERE org_id = '9881-mig-org' AND graph_id = '9881-mig-graph'
            AND rel_type = 'ownedBy')                                   AS edge_tgt_key,
       (SELECT count(*) FROM public.node_identity
          WHERE org_id = '9881-mig-org' AND graph_id = '9881-mig-graph'
            AND node_label = 'Object' AND node_key = 'Acme')             AS stale_identity,
       (SELECT count(*) FROM public.node_identity
          WHERE org_id = '9881-mig-org' AND graph_id = '9881-mig-graph'
            AND node_label = 'Object'
            AND node_key = 'obj-acme' AND key_property = 'id')           AS new_identity`);
  const m = r.rows[0];
  const bad = (msg) => {
    console.error(`✗ #9881 RE-KEY: ${msg}: ${JSON.stringify(m)}`);
    process.exit(1);
  };
  if (m.object_key !== 'obj-acme' || m.subject_key !== 'sub-team') {
    bad('a pre-move Object/Subject row is not keyed by its id — the re-key did '
      + 'not run, or it aborted against the old `node_key = name` CHECK');
  }
  if (m.object_name !== 'Acme') {
    bad('the re-key moved the NAME as well as the key');
  }
  if (m.edge_src_key !== 'obj-acme' || m.edge_tgt_key !== 'sub-team') {
    bad('an incident relation endpoint did not follow its node key — a rebuild '
      + 'would wire the edge to nodes that no longer exist');
  }
  if (Number(m.stale_identity) !== 0) {
    bad('the abandoned name identity survived the re-key');
  }
  if (Number(m.new_identity) !== 1) {
    bad('no node_identity row holds the new key with key_property = id');
  }
  await db.exec("DELETE FROM public.organizations WHERE id = '9881-mig-org'");
  console.log('✓ #9881: the key move re-keys pre-move Object/Subject rows onto their '
    + 'id, its relation endpoints follow, and the abandoned name identity is gone');
}

// ── #3036: the migration's DANGLING-POINTER repair actually ran ─────────────
// The dirty rows were seeded BEFORE `20260925000001` (the FKs did not exist
// yet). Only that migration's own step-1 UPDATEs can have nulled them, so this
// goes red if either repair statement is deleted, if its predicate is too
// narrow (dangling links left non-NULL), or if it is OVER-broad (the seeded
// VALID links below would be nulled too).
{
  const r = await db.query(`SELECT
    (SELECT refresh_token_id FROM public.oauth_access_tokens
       WHERE id = '3036-preseed-access') AS access_link,
    (SELECT count(*) FROM public.oauth_access_tokens
       WHERE id = '3036-preseed-access') AS access_rows,
    (SELECT rotated_from FROM public.oauth_refresh_tokens
       WHERE id = '3036-preseed-refresh') AS refresh_link,
    (SELECT count(*) FROM public.oauth_refresh_tokens
       WHERE id = '3036-preseed-refresh') AS refresh_rows,
    (SELECT refresh_token_id FROM public.oauth_access_tokens
       WHERE id = '3036-preseed-good-access') AS good_access_link,
    (SELECT count(*) FROM public.oauth_access_tokens
       WHERE id = '3036-preseed-good-access') AS good_access_rows,
    (SELECT rotated_from FROM public.oauth_refresh_tokens
       WHERE id = '3036-preseed-good-refresh') AS good_refresh_link,
    (SELECT count(*) FROM public.oauth_refresh_tokens
       WHERE id = '3036-preseed-good-refresh') AS good_refresh_rows,
    (SELECT count(*) FROM public.oauth_refresh_tokens
       WHERE id = '3036-preseed-good-ancestor') AS good_ancestor_rows`);
  const d = r.rows[0] || {};
  if (Number(d.access_rows) !== 1 || Number(d.refresh_rows) !== 1) {
    console.error(`✗ #3036: the repair must NULL the pointer, not delete the row (access_rows=${d.access_rows}, refresh_rows=${d.refresh_rows})`);
    process.exit(1);
  }
  if (d.access_link !== null || d.refresh_link !== null) {
    console.error(`✗ #3036: the migration did NOT repair the seeded dangling pointers (access=${d.access_link}, refresh=${d.refresh_link})`);
    process.exit(1);
  }
  if (Number(d.good_access_rows) !== 1 || Number(d.good_refresh_rows) !== 1) {
    console.error(`✗ #3036: the repair DELETED a valid preseed row (good_access_rows=${d.good_access_rows}, good_refresh_rows=${d.good_refresh_rows})`);
    process.exit(1);
  }
  if (d.good_access_link !== '3036-preseed-good-refresh') {
    console.error(`✗ #3036: the repair NULLed a VALID provenance link (got ${d.good_access_link}, want '3036-preseed-good-refresh') — its predicate is over-broad`);
    process.exit(1);
  }
  if (Number(d.good_ancestor_rows) !== 1) {
    console.error(`✗ #3036: the repair DELETED a valid chain ancestor (good_ancestor_rows=${d.good_ancestor_rows})`);
    process.exit(1);
  }
  if (d.good_refresh_link !== '3036-preseed-good-ancestor') {
    console.error(`✗ #3036: the repair NULLed a VALID rotation-chain link (got ${d.good_refresh_link}, want '3036-preseed-good-ancestor') — its predicate is over-broad`);
    process.exit(1);
  }
  await db.exec(`
    DELETE FROM public.oauth_access_tokens  WHERE id LIKE '3036-preseed-%';
    DELETE FROM public.oauth_refresh_tokens WHERE id LIKE '3036-preseed-%';
    DELETE FROM public.oauth_clients        WHERE id LIKE '3036-preseed-%';
    DELETE FROM public.organizations        WHERE id LIKE '3036-preseed-%';
  `);
  console.log('✓ #3036: the migration\'s own dangling-pointer repair nulled both seeded links');
}

// ── #3027: the migration's redemption-state BACKFILL actually ran ───────────
// The consumed row was seeded BEFORE `20260925000002` (its columns did not
// exist). Only that migration's own `UPDATE ... WHERE used_at IS NOT NULL` can
// have made it terminal, so this goes red if the backfill is deleted, if it is
// too NARROW (the consumed row stays 'unclaimed'), or if it is OVER-broad (the
// unconsumed row is burned too).
{
  const r = await db.query(`SELECT
    (SELECT redemption_state FROM public.oauth_codes
       WHERE code_hash = '3027-preseed-used') AS used_state,
    (SELECT redemption_settled_at FROM public.oauth_codes
       WHERE code_hash = '3027-preseed-used') AS used_settled,
    (SELECT redemption_note FROM public.oauth_codes
       WHERE code_hash = '3027-preseed-used') AS used_note,
    (SELECT redemption_state FROM public.oauth_codes
       WHERE code_hash = '3027-preseed-unused') AS unused_state,
    (SELECT redemption_settled_at FROM public.oauth_codes
       WHERE code_hash = '3027-preseed-unused') AS unused_settled`);
  const d = r.rows[0] || {};
  if (d.used_state !== 'burned') {
    console.error(`✗ #3027: the backfill did NOT burn the consumed pre-migration code (state=${d.used_state})`);
    process.exit(1);
  }
  if (d.used_settled === null || d.used_settled === undefined) {
    console.error('✗ #3027: the backfill did not record redemption_settled_at on the consumed code');
    process.exit(1);
  }
  if (d.used_note !== 'backfill') {
    console.error(`✗ #3027: the backfilled row must be marked 'backfill' (got ${d.used_note})`);
    process.exit(1);
  }
  if (d.unused_state !== 'unclaimed' || d.unused_settled !== null) {
    console.error(`✗ #3027: the backfill is OVER-broad — an unconsumed code was touched (state=${d.unused_state}, settled=${d.unused_settled})`);
    process.exit(1);
  }
  await db.exec(`
    DELETE FROM public.oauth_codes   WHERE code_hash LIKE '3027-preseed-%';
    DELETE FROM public.oauth_clients WHERE id LIKE '3027-preseed-%';
    DELETE FROM public.organizations WHERE id LIKE '3027-preseed-%';
  `);
  console.log('✓ #3027: the migration\'s own backfill burned the consumed code and left the unconsumed one alone');
}

// ── Run the assertion suites (0006–0009 from #769, 0010 from #770, then
// the 0010 suite's #1716 keyless sections against the post-keyless RPC) ──
const suites = [
  '0006-0009_schema_rls_constraints.sql',
  '0010_provisioning_rpcs.sql',
  '20260813000004_claim_membership.sql',
  '20260814000001_agent_signup_tokens.sql',
  '20260826000001_revoke_signup_token.sql',
  '20260827000001_blog_cms.sql',
  // #1383 — the blog author identity: `author_image_url`, the real author
  // default, and the one-time backfill (seeded before the migration applies).
  // NOTE: this list is EXPLICIT, not a glob — a suite file that is not named
  // here never runs, and "the suite exists" is then mistaken for "the suite
  // passes". Add the entry in the same commit as the file.
  '20261021000001_blog_author_identity.sql',
  // #1383 repair — the backfill re-landed FORWARD as ONE statement (the merged
  // 20261021000001 carries it as four top-level statements, where a
  // per-statement apply can commit the DISABLE and stop). Its rows are seeded
  // immediately before it applies; the ATOMICITY shape is drilled below.
  // NOTE: this list is EXPLICIT, not a glob — add the entry in the same commit
  // as the file.
  '20261023000002_blog_author_backfill_atomic.sql',
  '20260827000002_user_identity_profile.sql',
  '20260901000001_graphs_and_key_scopes.sql',  // C1 #2110
  '20260906000001_graphs_deleted_at.sql',  // #2304
  '20260919000001_metering_period_end_repair.sql',  // #4216
  '20260922000001_connectors.sql',  // #2636 connectors data model
  '20260925000001_oauth_referential_integrity.sql',  // #3036
  '20260925000002_oauth_redemption_state.sql',  // #3027
  // #5045 — the capture-token accumulator.
  // NOTE: this list is EXPLICIT, not a glob — a suite file that is not named
  // here never runs, and "the suite exists" is then mistaken for "the suite
  // passes". Add the entry in the same commit as the file. (The sibling #5331
  // branch adds its own entry to this same list, so the two will conflict
  // textually on merge; keep BOTH entries.)
  '20260926000001_metering_capture_tokens.sql',  // #5045
  '20260927000001_api_key_mint_serialization.sql',  // #1879
  '20260927000001_metering_unmetered_increments.sql',  // #4779
  // #5331 — the graph-storage gauge, asserted against the REAL SQL function.
  // NOTE: this list is EXPLICIT, not a glob — a suite file that is not named
  // here never runs, and "the suite exists" is then mistaken for "the suite
  // passes". Add the entry in the same commit as the file.
  '20260926000002_metering_set_graph_storage.sql',  // #5331
  // #4242 — the ledger WINDOW follows the authoritative bound on every
  // increment (the sticky-approximated-window defect). NOTE: this list is
  // EXPLICIT, not a glob — a suite file that is not named here never runs, and
  // "the suite exists" is then mistaken for "the suite passes". Add the entry
  // in the same commit as the file.
  '20261010000001_metering_period_end_refresh.sql',  // #4242
  // #7968 — the four-layer record schema (event stream / semantic / epistemic /
  // procedural), the (label, key) identity contract, the EP-scalar carve-out and
  // the RLS boundary. NOTE: this list is EXPLICIT, not a glob — a suite file that
  // is not named here never runs, and "the suite exists" is then mistaken for
  // "the suite passes". Add the entry in the same commit as the file.
  '20261012000001_record_schema.sql',  // #7968
  // #9554 (R6) — the record's TENANCY POSTURE: the application role's attributes
  // and grants, the `*_app_tenant` policies (USING **and** WITH CHECK), a
  // cross-tenant read returning 0 rows as that role, and the two documented
  // failure directions of a missing `app.current_org_id` (silent on read, loud
  // on write). Runs after the schema suite because it re-seeds its own tenants
  // and purges them through `purge_org_record` at the end. NOTE: this list is
  // EXPLICIT, not a glob — a suite file that is not named here never runs, and
  // "the suite exists" is then mistaken for "the suite passes". Add the entry in
  // the same commit as the file.
  '20261022000001_record_tenancy_posture.sql',  // #9554
  // #4550 — `recover_team_key`'s cap count AND revoke-target scan exclude
  // EXPIRED-but-unrevoked rows, driven against the REAL function. NOTE: this
  // list is EXPLICIT, not a glob — a suite file that is not named here never
  // runs, and "the suite exists" is then mistaken for "the suite passes".
  // Add the entry in the same commit as the file.
  '20261012000006_recover_team_key_expiry.sql',  // #4550
  // #3025 — the OAuth mint as ONE transaction (`redeem_oauth_code` /
  // `rotate_oauth_refresh`), including the two ATOMICITY DRILLS a functional-only
  // suite would miss: a failure mid-function leaves zero new rows and an unset
  // `used_at`. NOTE: this list is EXPLICIT, not a glob — a suite file that is not
  // named here never runs, and "the suite exists" is then mistaken for "the suite
  // passes". Add the entry in the same commit as the file.
  '20261013000002_oauth_mint_rpcs.sql',  // #3025
  // #3524 §9 step 1 — the consent token's single-use register. The claim is
  // decided BY THE PRIMARY KEY (`INSERT … ON CONFLICT DO NOTHING RETURNING`), and
  // that is unprovable from Python: the fake control plane is single-threaded and
  // its own comment says a SELECT-then-INSERT implementation would still pass it.
  // This suite is also the only place the REVOKE/RLS posture is executed — with
  // the public anon key able to DELETE a spent nonce, a captured consent token
  // replays into a second authorization code. NOTE: this list is EXPLICIT, not a
  // glob — a suite file that is not named here never runs, and "the suite exists"
  // is then mistaken for "the suite passes". Add the entry in the same commit as
  // the file.
  '20261030000001_oauth_consent_tickets.sql',  // #3524
  // #10025 — the default graph's stable-id row, and the ONE-live-default-row
  // invariant the singular `rows[0]` readers rely on: the partial unique index
  // is executed (a second live row is rejected, a tombstone beside an active one
  // is still legal) and the backfill's `ON CONFLICT DO NOTHING` is replayed
  // against a state the read guards cannot see, which is the shape that aborted
  // the whole migration transaction. NOTE: this list is EXPLICIT, not a glob — a
  // suite file that is not named here never runs, and "the suite exists" is then
  // mistaken for "the suite passes". Add the entry in the same commit as the
  // file.
  '20261028000001_graphs_default_row_stable_id.sql',  // #10025
  // #10180 — the verb that MOVES the default graph, driven against real
  // Postgres: the kind move, the org-namespace move that keeps
  // `graph_metadata`/the backup sweep naming the same graph as the record
  // tenant, the refusals (unknown/foreign/trashed/non-active) rolling the move
  // back, idempotence writing nothing, and the one-live-default index still
  // rejecting a second row after a promotion. NOTE: this list is EXPLICIT, not
  // a glob — a suite file that is not named here never runs, and "the suite
  // exists" is then mistaken for "the suite passes". Add the entry in the same
  // commit as the file.
  '20261102000001_graphs_promote_default.sql',  // #10180
  // #17316 — Wave 1A asymmetric key read_scope_mode/read_graph_ids schema,
  // mode/array/consistency constraints, and provision_api_key_v2's validation
  // + service_role-only grants. NOTE: this list is EXPLICIT, not a glob — add
  // the entry in the same commit as the file.
  '20261225000000_asymmetric_key_read_scope.sql',  // #17316
  // #12762 — per-org Postgres bytes measured from what we WRITE, plus the
  // TOAST-aware audit. This suite CARRIES THE FALSIFIER: it inserts a ~19 KB
  // incompressible payload (moved out of line), proves `pg_column_size` reports
  // its STORED size rather than the 18-byte pointer (falsifying the premise the
  // issue was filed on), and proves the naive write-time measure
  // `INSERT … RETURNING pg_column_size(payload)` OVER-counts the same row by
  // 3.4x while the stored-state read does not. NOTE: this list is EXPLICIT, not
  // a glob — a suite file that is not named here never runs, and "the suite
  // exists" is then mistaken for "the suite passes". Add the entry in the same
  // commit as the file.
  '20261114000001_per_org_postgres_bytes.sql',  // #12762
  // #17427 — capacity_census(): active orgs (7d), PK-probe 7d journal event
  // counts (cursor and uncut graphs), calibrated DEU (125000 events / 10 GiB,
  // NOT 1000/7d), cache hit ratio key, service_role-only grants and INDEX-scan
  // planner proof for the journal probes. NOTE: this list is EXPLICIT, not a
  // glob — add the entry in the same commit as the file.
  '20261226000000_capacity_census.sql',  // #17427
  // #17956 — capacity_census() material-active org calibration: raw touched
  // counts preserved, material_active_orgs_7d counts only >=100 journal
  // events/7d (boundary 99 vs 100), lifetime stored_bytes does not make an
  // idle org material but still contributes to deu_total, per-org material
  // flags, calibration constant, service_role-only grants and 2s timeout.
  // NOTE: this list is EXPLICIT, not a glob — add the entry in the same commit
  // as the file.
  '20261231235900_capacity_census_material_active.sql',  // #17956
  // #2639 — the durable connector sync job queue: enqueue -> SKIP LOCKED claim
  // -> lease expiry recovery -> retry/backoff -> dead-letter -> atomic cursor
  // completion, per-tenant isolation, fencing and health/lag metrics, driven
  // against the REAL SQL RPCs. NOTE: this list is EXPLICIT, not a glob — add
  // the entry in the same commit as the file.
  '20261229060000_connector_sync_jobs.sql',  // #2639
  '20261229070000_record_extraction_checkpoints.sql',  // #16215
  // #17642 (#16956) — durable memory-consolidation schedule + fenced expiring
  // per-graph claims: argument validation, graph listing/identity revalidation,
  // first-claim due, live-lease refusal, expired-lease takeover, stale-token
  // completion refusal, next-due/coalescing, outcome vs applied recording and
  // service_role-only grants. NOTE: this list is EXPLICIT, not a glob — add the
  // entry in the same commit as the file.
  '20261229000000_memory_consolidation_schedule.sql',  // #17642
  // #17644 (#16956) — accountable overdue flag: refusals (not scheduled,
  // identity, live lease, observed-in-window), durable owner/count and the
  // once-per-window throttle. NOTE: this list is EXPLICIT, not a glob.
  '20261229010000_memory_consolidation_overdue.sql',  // #17644
  // #17643/#17645 — durable fair-progress cursor: argument validation, first
  // insert, CAS advance, stale-expected cursor_moved refusal, unchanged no-op
  // and service_role-only grants + RLS. NOTE: this list is EXPLICIT, not a glob.
  '20261229020000_memory_consolidation_sweep_cursor.sql',  // #17643
  // #17644/#17645 — durable eligibility anchor for the overdue clock: first
  // anchor insert, repeat preserves first_seen_at, namespace identity refusal
  // and service_role-only grants + RLS. NOTE: this list is EXPLICIT, not a glob.
  '20261229030000_memory_consolidation_eligibility.sql',  // #17644
  // #17957 — independent daily observation deadline (separate from retry
  // backoff), overdue flag threshold/recovery/capped/lease/fallback parity.
  // NOTE: this list is EXPLICIT, not a glob — add the entry in the same commit.
  '20261231180000_memory_consolidation_overdue_deadline.sql',  // #17957
  // #17666 — atomic connected-agent grant PATCH/DELETE RPC and POST-body
  // OAuth client batch lookup RPC (least-privilege grants, field-scoped
  // ON CONFLICT preserving label/last_used_at/paused, atomic rollback on
  // missing/revoked api_key or oauth token, revoked-grant non-resurrection,
  // and 1,926-char CIMD URL lookup without client_secret_hash exposure).
  '20261229040000_connected_agent_rpcs.sql',  // #17666
  // #17700 — append-only redeem_oauth_code update clamping minted token scopes
  // against concurrently narrowed agent_grants (and burning on zero overlap).
  // NOTE: this list is EXPLICIT, not a glob.
  '20261229050000_redeem_oauth_code_grant_clamp.sql',  // #17700
  '20261229071703_oauth_signup_receipts.sql',  // #17703
  '20261229080000_org_credit_ledger.sql',  // #14245
  '20261231000000_signup_acquisition.sql',  // #17903
  // #4492 — the Postgres storage footprint + per-org analytics row growth,
  // driven against the REAL SQL functions. NOTE: this list is EXPLICIT, not a
  // glob — a suite file that is not named here never runs, and "the suite
  // exists" is then mistaken for "the suite passes". Add the entry in the same
  // commit as the file. Deliberately LAST: it seeds analytics_events rows it
  // cannot delete (the append-only trigger), so it must not run before a suite
  // whose counts those rows could move.
  '20261015000001_postgres_storage_footprint.sql',  // #4492
];

// ── Fail CLOSED on a stale `suites` entry (PR #9707 review ISSUE 1) ─────────
// The `readFileSync` in the loop below sits INSIDE the loop but OUTSIDE its
// `try`, so a single entry naming a file that does not exist throws ENOENT
// UNCAUGHT: the process exits on a node stack trace, every suite listed after
// the bad entry silently stops running, and the drill blocks further down this
// file never execute at all.
//
// Measured on the pre-fix tree at `c142e3318`: the entry
// `20261023000002_blog_author_backfill_atomic.sql` was added to this list while
// the suite FILE on disk was still `…0001_…`, so `schema-drill` died with
// `ENOENT … supabase/tests/20261023000002_blog_author_backfill_atomic.sql` and
// 16 existing suites plus both #1383 drills went dark behind that stack trace.
//
// A PATH assertion is the only check that can see this class: a content grep
// for the filename finds every reference EXCEPT the one encoded as a path —
// which is exactly the one that was wrong.
const missingSuites = suites.filter((s) => !existsSync(`${TESTS_DIR}/${s}`));
if (missingSuites.length > 0) {
  console.error(`✗ the explicit \`suites\` list names files that do not exist under ${TESTS_DIR}:`);
  for (const s of missingSuites) console.error(`    ${s}`);
  console.error('  (the list is EXPLICIT, not a glob — one stale name disables this suite AND every later one)');
  process.exit(1);
}

const listedSuites = new Set(suites);
const unregisteredSuites = readdirSync(TESTS_DIR)
  .filter((f) => f.endsWith('.sql') && !listedSuites.has(f))
  .sort();
if (unregisteredSuites.length > 0) {
  console.error(`✗ SQL files under ${TESTS_DIR} missing from the explicit suites list:`);
  for (const s of unregisteredSuites) console.error(`    ${s}`);
  process.exit(1);
}
if (listedSuites.size !== suites.length) {
  const duplicate = suites.find((s, i) => suites.indexOf(s) !== i);
  console.error(`✗ Duplicate SQL suite: ${duplicate}`);
  process.exit(1);
}

// ── #10017: the cache-tier backfill is SURGICAL, and the column defaults ──
// The seed above carries `cache_tier` (the reserved name, which this migration
// must remove from the tail) AND `kept` (a property it must NOT touch). Asserting
// only "the migration applied" would pass for `SET props = '{}'` — which wipes
// every other property of every affected row on every tenant.
//
// ⛔ And it runs BEFORE the suites, like the #4216 and #9881 legs: it seeds a
// half-built tenant (org + graph + one point, no default graph, no memberships),
// so a future suite that scans organizations would pick it up and report the
// failure against the wrong file.
{
  const t = await db.query(`SELECT props, cache_tier FROM public.point
     WHERE org_id = '10017-cache-tier-org' AND node_key = 'cache-tier-poison'`);
  const row = t.rows[0];
  if (!row) {
    console.error('✗ #10017: the seeded row is gone — this check verified nothing');
    process.exit(1);
  }
  if (JSON.stringify(row.props) !== JSON.stringify({ kept: 'yes' })) {
    console.error('✗ #10017: the backfill removed more than the reserved name '
      + `(props = ${JSON.stringify(row.props)}) — it destroys real properties`);
    process.exit(1);
  }
  if (row.cache_tier !== 'graph') {
    console.error('✗ #10017: the stripped row did not land the DEFAULT graph tier '
      + `(got ${JSON.stringify(row.cache_tier)}) — a tail value was promoted`);
    process.exit(1);
  }
  await db.exec(`DELETE FROM public.organizations
                  WHERE id = '10017-cache-tier-org'`);
  console.log('✓ #10017: the tier backfill strips ONLY the reserved name (its '
    + 'control property survives) and the column lands the default graph tier');
}

for (const suite of suites) {
  const sql = readFileSync(`${TESTS_DIR}/${suite}`, 'utf8');
  console.log(`\nRunning test suite ${suite}...`);
  try {
    await db.exec(sql);
    console.log(`✅ ${suite} PASSED (no exceptions)`);
  } catch (e) {
    console.error(`✗ ${suite} FAILED:\n  ${e.message.split('\n').slice(0,8).join('\n  ')}`);
    process.exit(1);
  }
}

// ── #10025 §2b: the stranded-org diagnostic EXECUTES, from the migration text ─
// §2b warns (rather than mends) for an organization whose only `kind='default'`
// row carries a status that is neither 'active' nor 'deleted': the backfill's
// guards test `status='active'` while `uq_graphs_org_default_active` tests
// `status <> 'deleted'`, so the insert collides and `ON CONFLICT DO NOTHING`
// skips the org — the permanently `no_tenant` state that migration exists to
// remove, arriving under a green deploy. A warning nobody asserts is
// indistinguishable from no warning, so this reads the block OUT OF THE
// MIGRATION FILE and runs it here, on the same database the suites just used:
//   · the stranded shape must produce ONE warning NAMING the org
//   · an org with an ACTIVE default row beside an archived one must stay silent
//   · a tombstone-only org must stay silent
// It executes the artifact, not a copy of its predicate (a copy goes green if
// the block is deleted or narrowed — the failure mode is the diagnostic itself
// disappearing), and a missing block fails this step by name.
{
  const STRAND_MIG = '20261028000001_graphs_default_row_stable_id.sql';
  const strandText = readFileSync(`${MIG_DIR}/${STRAND_MIG}`, 'utf8');
  const markerAt = strandText.indexOf('-- ── 2b.');
  const blockFrom = markerAt < 0 ? -1 : strandText.indexOf('DO $$', markerAt);
  const blockTo = blockFrom < 0 ? -1 : strandText.indexOf('END $$;', blockFrom);
  if (blockFrom < 0 || blockTo < 0) {
    console.error(`✗ ${STRAND_MIG}: §2b (the stranded-org diagnostic) is GONE — the only migration-time signal for an organization whose default row can never be minted`);
    process.exit(1);
  }
  const STRAND_BLOCK = strandText.slice(blockFrom, blockTo + 'END $$;'.length);

  const strandProbe = async (shapes) => {
    await db.exec(`DELETE FROM public.graphs WHERE org_id LIKE '10025-strand-%';`);
    await db.exec(`DELETE FROM public.organizations WHERE id LIKE '10025-strand-%';`);
    const orgs = new Map();
    for (const [org, graphName, status] of shapes) {
      orgs.set(org, [...(orgs.get(org) ?? []), [graphName, status]]);
    }
    let n = 0;
    for (const [org, graphs] of orgs) {
      await db.exec(`INSERT INTO public.organizations (id, name, graph_name) VALUES ('${org}', '${org}', 'org_${org}');`);
      for (const [graphName, status] of graphs) {
        n += 1;
        await db.exec(`INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES ('g_strand${n}', '${org}', '${graphName}', 'default', 'org_${org}', '${status}');`);
      }
    }
    const notices = [];
    await db.exec(STRAND_BLOCK, { onNotice: (msg) => notices.push(String(msg.message ?? msg)) });
    return notices;
  };

  // NOTE the "healed" fixture is an org with an ACTIVE default row only: an
  // active row BESIDE an archived one is not representable once §1's index
  // exists (§1 is what makes it impossible), so the diagnostic's silence is
  // asserted against the shapes the schema still permits.
  const stranded = await strandProbe([['10025-strand-a', 'old name', 'archived']]);
  const healed = await strandProbe([['10025-strand-b', 'default', 'active']]);
  const tombstoned = await strandProbe([['10025-strand-c', 'default', 'deleted']]);
  const twoStranded = await strandProbe([['10025-strand-d', 'x', 'archived'],
                                         ['10025-strand-e', 'y', 'paused']]);

  if (stranded.length !== 1 || !stranded.join(' ').includes('10025-strand-a')) {
    console.error(`✗ #10025 §2b: the stranded-org diagnostic did not name the org (notices: ${JSON.stringify(stranded)})`);
    process.exit(1);
  }
  if (healed.length !== 0 || tombstoned.length !== 0) {
    console.error(`✗ #10025 §2b: the diagnostic fired for a healthy org (healed: ${JSON.stringify(healed)}, tombstoned: ${JSON.stringify(tombstoned)})`);
    process.exit(1);
  }
  if (twoStranded.length !== 1
      || !twoStranded[0].includes('10025-strand-d')
      || !twoStranded[0].includes('10025-strand-e')) {
    console.error(`✗ #10025 §2b: two stranded orgs were not reported together (notices: ${JSON.stringify(twoStranded)})`);
    process.exit(1);
  }
  await db.exec(`DELETE FROM public.graphs WHERE org_id LIKE '10025-strand-%';
                 DELETE FROM public.organizations WHERE id LIKE '10025-strand-%';`);
  console.log('✓ #10025 §2b: the migration\'s stranded-org WARNING fires for the stranded shape and stays silent otherwise');
}

// ── #16821 / #2779: duplicate display names are allowed across orgs ──
// The global name unique index is gone: display names are free text and the
// physical namespace is org_{opaque_id}. Two orgs with distinct ids/namespaces
// must both insert cleanly even when their display name is identical.
try {
  await db.exec(`INSERT INTO public.organizations (id, name, graph_name)
                 VALUES ('dup-a', 'Personal', 'org_dup-a');`);
  await db.exec(`INSERT INTO public.organizations (id, name, graph_name)
                 VALUES ('dup-b', 'Personal', 'org_dup-b');`);
  const dupRows = await db.query(`SELECT count(*)::int AS n FROM public.organizations
                                  WHERE id IN ('dup-a', 'dup-b') AND name = 'Personal'`);
  if (dupRows.rows[0].n !== 2) {
    console.error(`✗ #16821: same display name did not insert twice (rows: ${dupRows.rows[0].n})`);
    process.exit(1);
  }
  console.log('✓ #16821: two orgs with the same display name insert cleanly');
} finally {
  await db.exec(`DELETE FROM public.organizations WHERE id IN ('dup-a', 'dup-b');`);
}

// ── #16821 / #2779: the replacement namespace guard rejects duplicate graph_name ──
try {
  await db.exec(`INSERT INTO public.organizations (id, name, graph_name)
                 VALUES ('dup-g1', 'First', 'org_dup-shared');`);
  let rejected = false;
  try {
    await db.exec(`INSERT INTO public.organizations (id, name, graph_name)
                   VALUES ('dup-g2', 'Second', 'org_dup-shared');`);
  } catch (e) {
    rejected = true;
  }
  if (!rejected) {
    console.error('✗ #16821: duplicate graph_name NOT rejected (uq_organizations_graph_name missing)');
    process.exit(1);
  }
  console.log('✓ #16821: duplicate graph_name rejected (uq_organizations_graph_name active)');
} finally {
  await db.exec(`DELETE FROM public.organizations WHERE id IN ('dup-g1', 'dup-g2');`);
}

// ── Post-verification spot checks (independent of the test files) ──
const checks = await db.query(`SELECT
  (SELECT count(*) FROM pg_proc WHERE proname='provision_team') AS provision_team,
  (SELECT count(*) FROM pg_proc WHERE proname='update_user_team') AS update_user_team,
  (SELECT count(*) FROM pg_proc WHERE proname='reveal_api_key') AS reveal_api_key,
  (SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND tablename='org_memberships'
     AND indexname='uq_member_identity_org') AS identity_anchor_index,
  (SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND tablename='organizations'
     AND indexname='uq_organizations_name') AS orgs_name_unique,
  (SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND tablename='organizations'
     AND indexname='uq_organizations_graph_name') AS orgs_graph_name_unique,
  (SELECT count(*) FROM public.organizations WHERE id LIKE '%-770' OR id LIKE '%-769' OR id LIKE 'dup-%' OR id LIKE '%-1709') AS leftover_test_orgs,
  (SELECT count(*) FROM public.org_memberships WHERE org_id LIKE '%-770' OR org_id LIKE '%-769' OR org_id LIKE '%-1709') AS leftover_test_memberships,
  (SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND tablename='agent_signup_tokens'
     AND indexname='uq_agent_signup_tokens_org') AS signup_tokens_org_unique,
  (SELECT count(*) FROM pg_proc WHERE proname='recover_team_key') AS recover_team_key,
  (SELECT count(*) FROM pg_proc WHERE proname='resolve_signup_token') AS resolve_signup_token,
  (SELECT count(*) FROM pg_proc WHERE proname='provision_team_with_token') AS provision_team_with_token,
  (SELECT count(*) FROM pg_proc WHERE proname='revoke_signup_token') AS revoke_signup_token;
`);
console.log('spot checks:', JSON.stringify(checks.rows[0]));

const r = checks.rows[0];
if (!(r.provision_team === 1 && r.update_user_team === 0 && r.reveal_api_key === 1
      && r.identity_anchor_index === 1 && r.orgs_name_unique === 0
      && r.orgs_graph_name_unique === 1
      && r.leftover_test_orgs === 0
      && r.leftover_test_memberships === 0
      && r.signup_tokens_org_unique === 1 && r.recover_team_key === 1
      && r.resolve_signup_token === 1 && r.provision_team_with_token === 1
      && r.revoke_signup_token === 1)) {
  console.error('✗ spot checks failed — see JSON above');
  process.exit(1);
}
// ── #17582 (Perm-W2): permission-v2 tables, policy epoch, Space pre-filter ──
try {
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('17582-org', '17582-org', 'org_17582-org')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('17582-graph', '17582-org', '17582-graph',
              'org_17582-org_17582-graph')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.org_permission_spaces (org_id, scope_id, preset)
      VALUES ('17582-org', 'space-a', 'org_open'),
             ('17582-org', 'space-b', 'org_open')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
      VALUES ('17582-org', '17582-graph', 'Point', 'p-allowed'),
             ('17582-org', '17582-graph', 'Point', 'p-hidden')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.point (org_id, graph_id, node_key, node_label, id, content, point_kind)
      VALUES ('17582-org', '17582-graph', 'p-allowed', 'Point', 'p-allowed',
              'needle alpha', 'statement'),
             ('17582-org', '17582-graph', 'p-hidden', 'Point', 'p-hidden',
              'needle needle needle secret', 'statement')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.org_item_scopes (org_id, graph_namespace, item_id, scope_id)
      VALUES ('17582-org', 'org_17582-org_17582-graph', 'p-allowed', 'space-a'),
             ('17582-org', 'org_17582-org_17582-graph', 'p-hidden', 'space-b')
      ON CONFLICT DO NOTHING;
  `);

  const epoch1 = (await db.query(
    `SELECT public.increment_policy_epoch('17582-org', '17582-graph') AS e`
  )).rows[0].e;
  const epoch2 = (await db.query(
    `SELECT public.increment_policy_epoch('17582-org', '17582-graph') AS e`
  )).rows[0].e;
  const graphEpoch = (await db.query(
    `SELECT policy_epoch FROM public.graphs WHERE id = '17582-graph'`
  )).rows[0].policy_epoch;
  if (Number(epoch1) !== 2 || Number(epoch2) !== 3 || Number(graphEpoch) !== 3) {
    throw new Error(`policy_epoch ladder mismatch: ${epoch1}, ${epoch2}, graph=${graphEpoch}`);
  }

  await db.exec(`SELECT set_config('app.current_org_id', '17582-org', false);`);
  // Limit 1 with the hidden row ranking higher: the filter runs inside the
  // candidate window BEFORE LIMIT, so the allowed row must be returned.
  const filtered = (await db.query(
    `SELECT node_key, hit_key FROM public.record_lexical_search_point(
       '17582-graph', 'needle', ARRAY['needle'], 1,
       NULL, true, true, NULL, NULL, ARRAY['space-a'],
       'org_17582-org_17582-graph')`
  )).rows;
  if (filtered.length !== 1 || filtered[0].hit_key !== 'p-allowed') {
    throw new Error(`space pre-filter failed: ${JSON.stringify(filtered)}`);
  }
  const wrongNamespace = (await db.query(
    `SELECT node_key FROM public.record_lexical_search_point(
       '17582-graph', 'needle', ARRAY['needle'], 1,
       NULL, true, true, NULL, NULL, ARRAY['space-a'], 'other-namespace')`
  )).rows;
  if (wrongNamespace.length !== 0) {
    throw new Error(`namespace bleed: ${JSON.stringify(wrongNamespace)}`);
  }
  const unfiltered = (await db.query(
    `SELECT hit_key FROM public.record_lexical_search_point(
       '17582-graph', 'needle', ARRAY['needle'], 2,
       NULL, true, true, NULL, NULL, NULL, NULL)`
  )).rows.map((r) => r.hit_key).sort();
  if (JSON.stringify(unfiltered) !== JSON.stringify(['p-allowed', 'p-hidden'])) {
    throw new Error(`unfiltered lexical read changed: ${JSON.stringify(unfiltered)}`);
  }
  const v2Tables = (await db.query(
    `SELECT table_name FROM information_schema.tables
      WHERE table_schema = 'public' AND table_name = ANY($1::text[])
      ORDER BY table_name`,
    [['org_groups', 'org_group_members', 'org_agents', 'org_agent_grants', 'org_space_grants']],
  )).rows.map((r) => r.table_name);
  if (v2Tables.length !== 5) {
    throw new Error(`missing permission-v2 tables: ${JSON.stringify(v2Tables)}`);
  }
  await db.exec(`
    DELETE FROM public.org_item_scopes WHERE org_id = '17582-org';
    DELETE FROM public.point WHERE org_id = '17582-org';
    DELETE FROM public.node_identity WHERE org_id = '17582-org';
    DELETE FROM public.org_permission_spaces WHERE org_id = '17582-org';
    DELETE FROM public.graphs WHERE id = '17582-graph';
    DELETE FROM public.org_permission_settings WHERE org_id = '17582-org';
    DELETE FROM public.organizations WHERE id = '17582-org';
  `);
  console.log('✓ #17582: permission-v2 tables, policy_epoch ladder, and Space-ID lexical pre-filter (before LIMIT)');
} catch (e) {
  console.error(`✗ #17582 PERM-W2 DRILL FAILED:\n  ${e.message.split('\n').slice(0, 10).join('\n  ')}`);
  process.exit(1);
}

// ── C8 #2117 rollback drill (apply → rollback → re-apply) ──────────────────
// The epic's reversibility invariant (R18): migration 20260901000001 (C1)
// drops CLEANLY — dropping the graphs table + the api_keys graph columns
// restores the pre-multi-graph shape (legacy keys resolve to the default
// graph; graph_metadata derives the default from organizations.graph_name — no
// backfill, no forced action, E2E-5). This drill proves the round trip on
// the SAME database the suites just verified:
//   1. rollback: drop the C1 additions
//   2. assert the pre-C1 shape (graphs gone; api_keys columns gone)
//   3. re-apply migration 20260901000001
//   4. re-run the C1 assertion suite → invariants hold after re-apply
const C1_MIGRATION = '20260901000001_graphs_and_key_scopes.sql';
const C1_SUITE = '20260901000001_graphs_and_key_scopes.sql';
console.log('\n── C8 rollback drill (apply → rollback → re-apply) ──');

// 1. rollback path — the documented drop-columns/drop-table restore.
try {
  await db.exec(`
    ALTER TABLE public.api_keys
      DROP COLUMN IF EXISTS graph_id,
      DROP COLUMN IF EXISTS scopes,
      DROP COLUMN IF EXISTS created_by_key_id,
      DROP COLUMN IF EXISTS delegation_depth;
    DROP INDEX IF EXISTS idx_api_keys_graph_id;
    DROP TABLE IF EXISTS public.graphs CASCADE;
  `);
  console.log('✓ drill 1: C1 additions dropped (rollback path)');
} catch (e) {
  console.error(`✗ drill 1 (rollback drop) FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

// 2. assert the pre-C1 shape — legacy behavior restored (graph_metadata
// derives the default from organizations.graph_name; legacy api_keys rows
// have no graph columns).
try {
  const afterDrop = await db.query(`SELECT
    (SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename='graphs') AS graphs_tbl,
    (SELECT count(*) FROM information_schema.columns
       WHERE table_schema='public' AND table_name='api_keys'
         AND column_name IN ('graph_id','scopes','delegation_depth','created_by_key_id')) AS graph_cols,
    (SELECT count(*) FROM information_schema.columns
       WHERE table_schema='public' AND table_name='organizations' AND column_name='graph_name') AS graph_name_col;`);
  const d = afterDrop.rows[0];
  if (!(d.graphs_tbl === 0 && d.graph_cols === 0 && d.graph_name_col === 1)) {
    console.error(`✗ drill 2: pre-C1 shape NOT restored (graphs=${d.graphs_tbl} cols=${d.graph_cols}) — see JSON above`);
    process.exit(1);
  }
  console.log('✓ drill 2: pre-C1 shape restored (graphs gone, api_keys columns gone, organizations.graph_name intact)');
} catch (e) {
  console.error(`✗ drill 2 (shape assert) FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

// 3. re-apply the C1 migration (with the #3543 tenancy vocabulary mapped —
//    see applyPostRenameVocabulary; the migration text is frozen history and
//    predates the rename).
try {
  await db.exec(applyPostRenameVocabulary(readFileSync(`${MIG_DIR}/${C1_MIGRATION}`, 'utf8')));
  console.log('✓ drill 3: C1 migration re-applied');
} catch (e) {
  console.error(`✗ drill 3 (re-apply) FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

// 4. re-run the C1 assertion suite — invariants hold after re-apply.
try {
  await db.exec(readFileSync(`${TESTS_DIR}/${C1_SUITE}`, 'utf8'));
  console.log('✓ drill 4: C1 assertion suite passes after re-apply');
} catch (e) {
  console.error(`✗ drill 4 (post-reapply suite) FAILED:\n  ${e.message.split('\n').slice(0, 8).join('\n  ')}`);
  process.exit(1);
}

console.log('✅ ROLLBACK DRILL PASSED (apply → rollback → re-apply round trip)');

// ── #3036: OAuth FK migration re-applies idempotently ──────────────────────
// The suite above proves the constraints BEHAVE (dangling refs rejected, the
// ON DELETE SET NULL action). This drill re-executes the migration text on a
// database where the constraints ALREADY EXIST — the scenario a deploy hits
// when the migration was applied out-of-band / not recorded in
// `supabase_migrations.schema_migrations` (the case `supabase db push
// --include-all` re-selects). It proves the DROP-then-ADD pair and the repair
// statements are re-applicable, not that they ran for the first time (the
// pre-seed assertion above covers that).
try {
  await db.exec(readFileSync(`${MIG_DIR}/20260925000001_oauth_referential_integrity.sql`, 'utf8'));
  console.log('✓ #3036: OAuth FK migration re-applies idempotently');
} catch (e) {
  console.error(`✗ #3036 migration re-apply FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

// ── #3027: the redemption-state migration re-applies idempotently ───────────
// Same drill as #3036, but this migration carries STATE-BEARING rows: a
// re-apply must not clobber a settled claim, must not re-run the backfill over
// a row the state machine already moved, and must not fail on the ADD COLUMN /
// ADD CONSTRAINT pair. The row is inserted BEFORE the re-apply, so deleting the
// backfill's `AND redemption_state = 'unclaimed'` guard (making it over-broad)
// reds here.
try {
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('3027-reapply-org', '3027-reapply-org', 'org_3027-reapply-org');
    INSERT INTO public.oauth_clients (id, client_name)
      VALUES ('3027-reapply-client', '3027-reapply-client');
    INSERT INTO public.oauth_codes
      (code_hash, client_id, user_id, org_id, redirect_uri, code_challenge,
       expires_at, used_at, redemption_state, redemption_id, redemption_note)
    VALUES ('3027-reapply', '3027-reapply-client', '3027-reapply-user',
            '3027-reapply-org', 'https://app.example/cb', 'challenge',
            now() + interval '10 min', now() - interval '10 min',
            'claimed', '3027-reapply-rid', NULL);
  `);
  await db.exec(readFileSync(`${MIG_DIR}/20260925000002_oauth_redemption_state.sql`, 'utf8'));
  const r = await db.query(`SELECT redemption_state, redemption_id, redemption_note,
      redemption_settled_at FROM public.oauth_codes WHERE code_hash = '3027-reapply'`);
  const d = r.rows[0] || {};
  if (d.redemption_state !== 'claimed' || d.redemption_id !== '3027-reapply-rid' ||
      d.redemption_note !== null || d.redemption_settled_at !== null) {
    console.error(`✗ #3027 migration re-apply CLOBBERED a live claim: ${JSON.stringify(d)}`);
    process.exit(1);
  }
  await db.exec(`
    DELETE FROM public.oauth_codes   WHERE code_hash = '3027-reapply';
    DELETE FROM public.oauth_clients WHERE id = '3027-reapply-client';
    DELETE FROM public.organizations WHERE id = '3027-reapply-org';
  `);
  console.log('✓ #3027: redemption-state migration re-applies idempotently (a live claim survives)');
} catch (e) {
  console.error(`✗ #3027 migration re-apply FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

// ── #4779: the unmetered-increment representation survives a re-apply ────────
// The migration is written to be re-applicable (CREATE TABLE IF NOT EXISTS,
// CREATE OR REPLACE FUNCTION, DROP POLICY IF EXISTS) — the shape a deploy hits
// when the migration was applied out-of-band and `supabase db push --include-all`
// re-selects it. This drill is the ONE thing a re-apply must not do: erase the
// evidence. The represented drop is written BEFORE the re-apply, so a migration
// body that dropped/recreated the table (losing rows) or reset `first_observed_at`
// REDs here — which is the loss class #4779 exists to remove.
try {
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('4779-reapply-org', '4779-reapply-org', 'org_4779-reapply-org');
    SELECT public.metering_record_unmetered(
        '4779-reapply-org', 'write_op', 'window_unresolvable', 'QuotaCheckError');
    UPDATE public.metering_unmetered_increments
       SET first_observed_at = '2026-01-01T00:00:00+00:00'
     WHERE org_id = '4779-reapply-org';
  `);
  await db.exec(readFileSync(`${MIG_DIR}/20260927000001_metering_unmetered_increments.sql`, 'utf8'));
  const r = await db.query(`SELECT increments, first_observed_at, last_error_type,
      drop_class FROM public.metering_unmetered_increments
     WHERE org_id = '4779-reapply-org'`);
  const d = r.rows[0] || {};
  const first = d.first_observed_at instanceof Date
    ? d.first_observed_at.toISOString() : String(d.first_observed_at);
  if (d.increments !== 1 || !first.startsWith('2026-01-01') ||
      d.last_error_type !== 'QuotaCheckError' || d.drop_class !== 'window_unresolvable') {
    console.error(`✗ #4779 migration re-apply CLOBBERED the representation: ${JSON.stringify(d)}`);
    process.exit(1);
  }
  await db.exec(`DELETE FROM public.organizations WHERE id = '4779-reapply-org';`);
  console.log('✓ #4779: the unmetered-increment representation survives a re-apply');
} catch (e) {
  console.error(`✗ #4779 migration re-apply FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

// ── #7969: the record projection — replay a journal TWICE, assert idempotence ─
//
// Interface A (`journal → Postgres, replayable and idempotent`, epic #7879) is a
// claim about a REAL database, so it is checked on one. The statements come from
// `tortoise/record_projection.py` itself — the harness never restates a mutation,
// or it would be testing its own copy of the projection rather than the
// projection. The Python half is spawned with `-c` and loads the module by FILE
// PATH, so it needs no venv and no third-party package (stdlib only) and cannot
// drift from the code under test.
//
// ⛔ THE REPO ROOT IS PUT ON `sys.path`, AND THAT IS NOT OPTIONAL (#15708). The
// module is EXECUTED package-less, but it is not DEPENDENCY-FREE: it imports
// its own package (`tortoise.alias_policy`) on the plan path, and a `-c`
// script's `sys.path[0]` is the CWD — which is
// `supabase/tests/pglite`, not the repo root, because the workflow `cd`s here
// before `npm run validate`. Measured on 1d8a2f23: the drill died with
// `ModuleNotFoundError: No module named 'tortoise'` at `record_projection.py`'s
// snapshot arm, i.e. the one leg this job exists to run. The root is derived
// from `sys.argv[1]` (the module path) rather than spelled, so it follows the
// checkout. The package chain that import pulls in is stdlib-only (verified with
// `python3 -S`), which is what keeps this harness's no-venv property true.
//
// Three assertions, one per Interface A clause:
//   TOTAL     — every record type in the fixture materialized (the fixture
//               carries the whole declared vocabulary), and an UNDECLARED type
//               is a hard failure;
//   IDEMPOTENT— replay twice ⇒ byte-identical tables;
//   PLACEMENT — the EP scalars the journal carries (`ep_alpha`, `confidence`,
//               `version`, `content_hash`) are stored NOWHERE, as a column or as
//               a props key (STORAGE-ARCHITECTURE §2.0/§17.5).
const PROJECTION_PY = `
import importlib.util, json, os, sys
# The tree that CONTAINS the package dir, derived from the module path: the
# module imports its own package on the plan path (see the note above), and a
# -c script puts the CWD on sys.path rather than the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[1]))))
spec = importlib.util.spec_from_file_location("record_projection", sys.argv[1])
rp = importlib.util.module_from_spec(spec)
# Register BEFORE exec: dataclasses resolves the defining module through
# sys.modules[cls.__module__] on 3.14, and an unregistered module is None.
sys.modules["record_projection"] = rp
spec.loader.exec_module(rp)
records = [json.loads(line) for line in open(sys.argv[2], encoding="utf-8") if line.strip()]
# The tenant is the CALLER's (#9553): the same emitter must be replayable into a
# second tenant, or the harness stops testing the projection and starts testing
# its own copy. #7969's own pair is the default.
org, graph = (sys.argv[3] if len(sys.argv) > 3 else "7969-org",
              sys.argv[4] if len(sys.argv) > 4 else "7969-graph")
plan = []
start_seq = int(sys.argv[5]) if len(sys.argv) > 5 else 1
for statement in rp.replay_plan(records, org_id=org, graph_id=graph, start_seq=start_seq):
    sql, params = rp.to_dollar_placeholders(statement)
    plan.append({"sql": sql, "params": params})
json.dump({"records": len(records), "plan": plan}, sys.stdout)
`;
const PROJECTION_RECORD_TABLES = [
  'node_identity', 'journal_event', 'source', 'event', 'session',
  'object', 'subject', 'point', 'relation',
  // §9.1's narrative home (#9555). It joins the SNAPSHOT (so the second replay
  // is compared with it included) even though this fixture creates `sess1` and
  // then deletes it, which makes the snapshot leg empty here by construction —
  // the DELETE is pinned separately below, where it can actually fail.
  'session_narrative',
  // The retry-binding tables are written by replay_plan too; keep them in the
  // idempotence snapshot so a second replay cannot silently diverge there.
  'source_edit_binding', 'session_delivery_binding',
];

async function projectionSnapshot() {
  const out = [];
  for (const table of PROJECTION_RECORD_TABLES) {
    const r = await db.query(`SELECT * FROM public.${table}`);
    out.push([table, r.rows.map((row) => JSON.stringify(row)).sort()]);
  }
  return JSON.stringify(out);
}

try {
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('7969-org', '7969-org', 'org_7969-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('7969-graph', '7969-org', '7969-graph', 'org_7969-org_7969-graph');
  `);
  const fixture = join(HERE, '..', 'fixtures', 'record_projection_journal.jsonl');
  const modulePath = join(REPO_ROOT, 'tortoise', 'record_projection.py');
  const emitted = JSON.parse(execFileSync(
    'python3', ['-c', PROJECTION_PY, modulePath, fixture], { encoding: 'utf8' },
  ));
  if (!emitted.plan.length) {
    throw new Error('the projection emitted no statements for a non-empty journal');
  }

  // ONE transaction per replay — §3: "One transaction covers the journal and
  // its projection — no dual write between them".
  const applyOnce = async () => {
    await db.exec('BEGIN');
    for (const statement of emitted.plan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  await applyOnce();
  const first = await projectionSnapshot();
  await applyOnce();
  const second = await projectionSnapshot();
  if (first !== second) {
    console.error('✗ #7969: a SECOND replay of the same journal CHANGED the record');
    process.exit(1);
  }

  const counts = await db.query(`SELECT
      (SELECT count(*) FROM public.journal_event) AS journal,
      (SELECT count(*) FROM public.point)         AS points,
      (SELECT count(*) FROM public.source)        AS sources,
      (SELECT count(*) FROM public.object)        AS objects,
      (SELECT count(*) FROM public.subject)       AS subjects,
      (SELECT count(*) FROM public.session)       AS sessions,
      (SELECT count(*) FROM public.relation)      AS relations`);
  const c = counts.rows[0];
  const wantJournal = emitted.records;
  // Every fixture project is replayed to the same record twice; the counts are
  // the totality evidence (a skip would land one short) plus the fold's own
  // verdicts: p2 is hard-deleted by its EntityMutated, sess1 by SessionDeleted,
  // the `delete_only` DirectEdgeRepoint removes the `aboutPoint` row its
  // DirectEdgeCreated landed, the hard delete's identity cascade removes the
  // `IMPL(op1 -> p2)` edge incident to the deleted p2, the `session:{id}`
  // agentSession Source stub is created then removed with its session, and the
  // two surviving sources + one object + one subject + two relations remain:
  // the `aboutObject` edge to the SURVIVING object (keyed by name) and the
  // `IMPL(op1 -> p1)` edge. The second Object (`o2`) is hard-deleted, the
  // absent-endpoint link lands nothing, and `delete_only` + the p2 hard-delete
  // cascade leave exactly two.
  const expected = { journal: String(wantJournal), points: '2',
                     sources: '2', objects: '1', subjects: '1',
                     sessions: '0', relations: '2' };
  for (const [key, value] of Object.entries(expected)) {
    if (String(c[key]) !== value) {
      console.error(`✗ #7969: record.${key} = ${c[key]}, expected ${value}`);
      process.exit(1);
    }
  }

  // The Event row is keyed by the payload `eventId` (the fold's MERGE key), NOT
  // the `_emit_event` envelope `event_id` (a per-record ULID). A count-only
  // assertion cannot see the wrong key (both spellings satisfy the CHECK), so
  // this asserts the key itself.
  const eventKey = await db.query(
    `SELECT node_key, event_id FROM public.event WHERE node_key = 'e1'`);
  if (eventKey.rows.length !== 1 || eventKey.rows[0].event_id !== 'e1') {
    console.error(`✗ #7969: the Event row is not keyed by the payload eventId: ${JSON.stringify(eventKey.rows)}`);
    process.exit(1);
  }
  const envelopeKey = await db.query(
    `SELECT count(*) AS n FROM public.event WHERE node_key = 'ev-14'`);
  if (Number(envelopeKey.rows[0].n)) {
    console.error('✗ #7969: the journal envelope `event_id` keyed an Event row');
    process.exit(1);
  }

  // The `EntityMutated` Subject supersede is a state op whose record identity
  // is the entity `id`. Since #9881 that IS the row's `node_key` (the name moved
  // to a mutable column), so the assertion below reads the row by its key AND
  // checks the name column separately — a patch that matched by name would touch
  // 0 rows under the new key, which the count assertion above cannot see.
  const superseded = await db.query(
    `SELECT superseded_by, name, node_key FROM public.subject
      WHERE node_key = 'sub1'`);
  if (superseded.rows[0]?.name !== 'team-x') {
    console.error(`✗ #9881: the Subject row is not keyed by its id with the name kept as a column: ${JSON.stringify(superseded.rows)}`);
    process.exit(1);
  }
  if (superseded.rows[0]?.superseded_by !== 'team-y') {
    console.error(`✗ #7969: the Subject supersede was silently dropped: ${JSON.stringify(superseded.rows)}`);
    process.exit(1);
  }

  // The hard delete is the graph's `DETACH DELETE`: the node row AND its edges.
  // `relation`'s endpoints are composite FKs into `node_identity` with
  // ON DELETE CASCADE, so the identity row's removal is the edge removal. A
  // bare node DELETE left both alive — the record kept `IMPL(op1 -> p2)` after
  // p2 was gone. Assert both halves directly, not via the relation count.
  const p2Identity = await db.query(
    `SELECT count(*) AS n FROM public.node_identity
      WHERE node_label = 'Point' AND node_key = 'p2'`);
  if (Number(p2Identity.rows[0].n)) {
    console.error('✗ #7969: the hard-deleted Point left a stale node_identity row');
    process.exit(1);
  }
  const p2Edges = await db.query(
    `SELECT count(*) AS n FROM public.relation
      WHERE (src_label = 'Point' AND src_key = 'p2')
         OR (tgt_label = 'Point' AND tgt_key = 'p2')`);
  if (Number(p2Edges.rows[0].n)) {
    console.error(`✗ #7969: ${p2Edges.rows[0].n} relation(s) still reference the hard-deleted p2`);
    process.exit(1);
  }

  // The `SessionDeleted` companion: the `session:{id}` agentSession Source stub
  // is created (ev-35) then removed in the same step as its session
  // (the fold's `remove_source=True`). Neither the stub nor its identity row
  // survives; the two real sources do (a count assertion alone cannot see it).
  const stub = await db.query(
    `SELECT
       (SELECT count(*) FROM public.source WHERE node_key = 'session:sess1') AS source_row,
       (SELECT count(*) FROM public.node_identity
          WHERE node_label = 'Source' AND node_key = 'session:sess1')       AS identity_row`);
  if (Number(stub.rows[0].source_row) || Number(stub.rows[0].identity_row)) {
    console.error(`✗ #7969: the SessionDeleted left its agentSession Source stub: ${JSON.stringify(stub.rows)}`);
    process.exit(1);
  }

  // §9.1's narrative home, the DELETE half (#9555). The fixture's capture writes
  // a narrative row for `sess1` (the `SessionRecorded` leg, ev-12) and deletes
  // the session (the `SessionDeleted` at ev-32), so the projection's own `DELETE FROM
  // public.session_narrative` must leave NOTHING behind — a delete that filtered
  // the wrong tenant, or that the secondary projection never emitted, leaves a
  // row here. (The create half is exercised by the snapshot leg above; its
  // final state is empty in this fixture, which is why the explicit assertion is
  // the one that can fail.)
  const narrativeRows = await db.query(
    `SELECT count(*) AS n FROM public.session_narrative`);
  if (Number(narrativeRows.rows[0].n) !== 0) {
    console.error(`✗ #9555: the SessionDeleted left its narrative row behind: ${JSON.stringify(narrativeRows.rows)}`);
    process.exit(1);
  }

  // The `EntityLinked` endpoint is addressed by its journal `id` (`o1`,
  // `link_entity(proj,"Point",pid,o.id)`), and since #9881 an Object's
  // `node_key` IS that id — so the edge is filed by `o1` and the row it points at
  // is the one the Object was registered under. (Before the key move the
  // endpoint resolved by id to a NAME-keyed row; the resolution step is the same
  // and the assertion is what pins which key it lands.)
  const objectEdge = await db.query(
    `SELECT count(*) AS n FROM public.relation
      WHERE rel_type = 'aboutObject' AND src_label = 'Point' AND src_key = 'p1'
        AND tgt_label = 'Object' AND tgt_key = 'o1'`);
  if (Number(objectEdge.rows[0].n) !== 1) {
    console.error(`✗ #9881: the EntityLinked endpoint did not resolve to the id-keyed Object: ${JSON.stringify(objectEdge.rows)}`);
    process.exit(1);
  }
  // ...and it is the REGISTERED row (`o1`), not a stub minted from the ref.
  const objectName = await db.query(
    `SELECT name FROM public.object WHERE node_key = 'o1'`);
  if (objectName.rows[0]?.name !== 'release-1.0') {
    console.error(`✗ #9881: the id-keyed Object row does not carry its name column: ${JSON.stringify(objectName.rows)}`);
    process.exit(1);
  }
  const phantomIdentity = await db.query(
    `SELECT count(*) AS n FROM public.node_identity
      WHERE node_label = 'Object' AND node_key = 'no-such-object'`);
  if (Number(phantomIdentity.rows[0].n)) {
    console.error(`✗ #7969: an EntityLinked endpoint minted a phantom Object node_identity: ${JSON.stringify(phantomIdentity.rows)}`);
    process.exit(1);
  }
  // An absent endpoint is the fold's `absent` verdict: NO edge, and no
  // identity row for the key it named.
  const absentEdge = await db.query(
    `SELECT count(*) AS n FROM public.relation
      WHERE tgt_label = 'Object' AND tgt_key = 'no-such-object'`);
  if (Number(absentEdge.rows[0].n)) {
    console.error(`✗ #7969: an EntityLinked to an ABSENT Object landed ${absentEdge.rows[0].n} edge(s)`);
    process.exit(1);
  }
  // A hard-deleted Object cascades its identity row (and therefore its edges):
  // the `aboutObject` edge to `o2` must not survive `o2`'s delete.
  const o2 = await db.query(
    `SELECT
       (SELECT count(*) FROM public.object WHERE node_key = 'o2')                   AS node_row,
       (SELECT count(*) FROM public.node_identity
          WHERE node_label = 'Object' AND node_key = 'o2')                          AS identity_row,
       (SELECT count(*) FROM public.relation
          WHERE tgt_label = 'Object' AND tgt_key = 'o2')                            AS edges`);
  if (Number(o2.rows[0].node_row) || Number(o2.rows[0].identity_row) ||
      Number(o2.rows[0].edges)) {
    console.error(`✗ #7969: the hard-deleted Object kept state: ${JSON.stringify(o2.rows)}`);
    process.exit(1);
  }

  // The envelope `event_id` must not reach any node's props tail either.
  for (const table of ['object', 'subject', 'session', 'source', 'event']) {
    const leaked = await db.query(
      `SELECT count(*) AS n FROM public.${table} WHERE props ? 'event_id'`);
    if (Number(leaked.rows[0].n)) {
      console.error(`✗ #7969: the journal envelope leaked into ${table}.props`);
      process.exit(1);
    }
  }

  const folded = await db.query(
    `SELECT content FROM public.point WHERE node_key = 'p1'`);
  if (folded.rows[0]?.content !== 'second reading of p1') {
    console.error(`✗ #7969: PointRevised did not fold in order: ${JSON.stringify(folded.rows)}`);
    process.exit(1);
  }

  // The EP-scalar carve-out, on the stored rows rather than in the emitter.
  const leak = await db.query(`SELECT
      (SELECT count(*) FROM public.point
        WHERE props ?| ARRAY['ep_alpha','ep_beta','confidence','version','content_hash']::text[]) AS point_props,
      (SELECT count(*) FROM public.point
        WHERE props ? 'lastDreamedAt')                                        AS point_extra,
      (SELECT count(*) FROM public.source WHERE props ? 'reliability')        AS source_props,
      (SELECT count(*) FROM public.subject WHERE props ? 'status')            AS subject_cache,
      (SELECT count(*) FROM public.source
        WHERE props ?| ARRAY['content','doc_status','object_kind']::text[])   AS retired_props`);
  const l = leak.rows[0];
  if (Number(l.point_props) || Number(l.point_extra) || Number(l.source_props) ||
      Number(l.subject_cache) || Number(l.retired_props)) {
    console.error(`✗ #7969: a DERIVED/cache/retired value was stored as authority: ${JSON.stringify(l)}`);
    process.exit(1);
  }

  // TOTALITY, the other half: an undeclared record type must FAIL the replay,
  // not be skipped. Spawned (not imported) so the failure is the real one a
  // caller sees: a raised exception and a non-zero exit.
  let refused = false;
  try {
    execFileSync('python3', ['-c', `
import importlib.util, os, sys
# The SAME path rule the shared snippet owns (#15708): without it a
# ModuleNotFoundError also raises, and this arm would grade a missing package
# as a correct refusal.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[1]))))
spec = importlib.util.spec_from_file_location("record_projection", sys.argv[1])
rp = importlib.util.module_from_spec(spec)
sys.modules["record_projection"] = rp
spec.loader.exec_module(rp)
rp.replay_plan([{"type": "PointTeleported", "id": "p1"}], org_id="o", graph_id="g")
`, modulePath], { encoding: 'utf8', stdio: 'pipe' });
  } catch {
    refused = true;
  }
  if (!refused) {
    console.error('✗ #7969: an UNDECLARED record type was SKIPPED — Interface A is total');
    process.exit(1);
  }

  // NO cleanup: `public.journal_event` is append-only by TRIGGER (a DELETE is
  // refused unless the tenant-erasure GUC is set), and the harness database is
  // thrown away at the end of the run — a cleanup that tried to satisfy the
  // trigger here would be testing the erasure path, which #7968's own suite
  // already covers.
  console.log(`✓ #7969: the record projection replays ${wantJournal} journal records, is idempotent, total, and stores no EP scalar`);
} catch (e) {
  console.error(`✗ #7969 record projection FAILED:\n  ${e.message.split('\n').slice(0, 6).join('\n  ')}`);
  process.exit(1);
}

// The skipped pgvector migration also adds the JSONB input column. Provide
// just that column inside this rollback so WASM executes the same upsert.
try {
  await db.exec(`
    BEGIN;
    ALTER TABLE public.subject ADD COLUMN IF NOT EXISTS embedding jsonb;
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('alias-org', 'alias-org', 'org_alias-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('alias-graph', 'alias-org', 'alias-graph', 'org_alias-org_alias-graph');
  `);
  const plan = JSON.parse(execFileSync('python3', ['-c', `
import json
import unicodedata
from tortoise.entity_visibility import encode_alias_sources
from tortoise.record_projection import replay_plan, to_dollar_placeholders

records, derived = [], {}
variants = ["Block \\U0001ccd6", "q\\u0301\\U000113ce", "\\U000105d2\\u0307"]
for key, second_name, initial, later in [
    ("keep", "River", [1, 0], None), ("refresh", "River", [1, 0], [0, 1]),
    ("fill", "River", None, [1, 0]), ("reject", "Ocean", None, [0, 1]),
    ("retain", "Ocean", [1, 0], [0, 1]),
]:
    for name, vector, source, aliases in [
        ("River", initial, "first", ["Team ➊.", "Group Ⅱ.", "Room ².", "The\\u00a0東.", "Cafe\\u0301.", "#➋", *variants]),
        (second_name, later, "second", ["Team ➊", "Group II", "Room 2", "東", "Café", "➋",
                                        *(unicodedata.normalize("NFKC", s) for s in variants), "Delta"]),
    ]:
        if vector:
            derived[len(records)] = {"embedding": vector + [0] * 382}
        records.append(dict(type="SubjectAdded", id=key, name=name, aliases=aliases,
            ts="2026-12-01T00:00:00Z", aliasSources=encode_alias_sources([
                dict(alias=a, sources=[source]) for a in aliases])))
        if source == "first" and key == "keep":
            records.append(dict(type="EntityMutated", id=key, label="Subject", op="revise",
                ts=records[-1]["ts"], state={"aliasSources": "\\u00a0\\x1c" + records[-1]["aliasSources"] + "\\x85\\u2003"}))
first = dict(type="SubjectAdded", id="scalar", name="River", ts="2026-12-01T00:00:00Z")
records.extend([first,
    dict(type="EntityMutated", id="scalar", label="Subject", op="revise", ts=first["ts"], state={"aliases": 7}),
    dict(first, aliases=["Brook"], aliasSources=encode_alias_sources([dict(alias="Brook", sources=["first"])]))])
for key, aliases, encoded in [
    ("orphan", 7, '{"Brook":["first"]}'),
    ("duplicate", ["Brook"], '{"Brook":["x"],"The Brook":["second"],"Brook":["first"]}'),
    ("escaped", ["Ｂrook", "Sea"], r'{"Brook":["first","\\u0000"],"\\ud800":["x"],"Sea":["first"]}'),
]:
    records.extend([dict(first, id=key),
        dict(type="EntityMutated", id=key, label="Subject", op="revise", ts=first["ts"],
             state={"aliases": aliases, "aliasSources": encoded}),
        dict(first, id=key, aliases=["Brook"], aliasSources="[]")])
ann = dict(first, id="retire", name="Ann", aliases=["annie"], aliasSources=encode_alias_sources([
    dict(alias="annie", sources=["first"])]))
records.extend([ann, dict(ann, name="Annie", aliases=[]), dict(ann, name="Annie", aliases=["ANN"])])
plan = replay_plan(records, org_id="alias-org", graph_id="alias-graph", derived=derived)
print(json.dumps([to_dollar_placeholders(s) for s in plan], ensure_ascii=False))
`], { cwd: REPO_ROOT, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024 }));
  for (const [sql, params] of plan) await db.query(sql, params);
  const { rows } = await db.query(`
    SELECT node_key, name, props, embedding FROM public.subject WHERE org_id = 'alias-org'
  `);
  execFileSync('python3', ['-c', `
import json, sys
from tortoise.entity_visibility import filter_scoped_entity_payload

rows = json.load(sys.stdin)
assert {r["node_key"] for r in rows} == {
    "keep", "refresh", "fill", "reject", "retain", "scalar", "orphan", "duplicate", "escaped", "retire",
}
for row in rows:
    if row["node_key"] == "retire":
        assert row["name"] == "Ann"
        props = row["props"]
        assert (props["aliases"], props["_aliasText"], props["aliasSources"]) == ([], "", "[]")
        continue
    assert row["name"] == "River"
    props = row["props"]
    if row["node_key"] in {"orphan", "duplicate", "escaped"}:
        escaped = row["node_key"] == "escaped"
        assert props["aliases"] == (["Ｂrook", "Sea"] if escaped else ["Brook"]), props
        assert filter_scoped_entity_payload(props, visible_ids={"first"})["aliases"] == (["Sea"] if escaped else [])
        if row["node_key"] == "orphan":
            assert props["aliasSources"] == "[]"
        if row["node_key"] == "duplicate":
            assert filter_scoped_entity_payload(props, visible_ids={"second"})["aliases"] == ["Brook"]
        continue
    if row["node_key"] == "scalar":
        assert props["aliases"] == ["Brook"] and props["_aliasText"] == "Brook", props
        original, added = ["Brook"], []
    else:
        expected_vec = (
            None if row["node_key"] == "reject"
            else [0, 1] + [0] * 382 if row["node_key"] == "refresh"
            else [1, 0] + [0] * 382
        )
        assert row["embedding"] == expected_vec, (row["node_key"], row["embedding"])
        original = ["Team ➊.", "Group Ⅱ.", "Room ².", "The 東.", "Cafe\\u0301.", "#➋",
                    "Block \\U0001ccd6", "q\\u0301\\U000113ce", "\\U000105d2\\u0307"]
        added = ["Delta"]
    assert props["aliases"] == original + added, props
    assert filter_scoped_entity_payload(props, visible_ids={"first"})["aliases"] == original, props
    assert filter_scoped_entity_payload(props, visible_ids={"second"})["aliases"] == added, props
`], { cwd: REPO_ROOT, input: JSON.stringify(rows) });
  await db.exec('ROLLBACK');
  console.log('✓ Subject re-mentions preserve Unicode alias scope and surviving vectors');
} catch (e) {
  console.error(`✗ Subject re-mention replay failed: ${e.message}`);
  process.exit(1);
}

// ── #16015: a replay that OMITS `behavior` must not wipe what is stored ─────
//
// `public.concept.behavior` is `NOT NULL DEFAULT '{}'`, so a replay always binds a
// real jsonb — which is why `behavior = EXCLUDED.behavior` silently overwrote the
// pack/admin-only payload the System of Record exists to hold (Q1=B), while the
// FalkorDB fold of the SAME event coalesced and kept it. Core/pack Concept ids are
// DETERMINISTIC (`ids.deterministic_concept_id`: "re-seeding … produces the exact
// same canonical ID"), so a re-seed IS that replay, and the payload it would have
// lost is the governance config nothing can re-derive (Q3). Asserted on the
// COLUMN, because the emitter cannot say it and the fold's own arm cannot see it.
try {
  const org = '16015-org';
  const graph = '16015-graph';
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('${org}', '${org}', 'org_${org}');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('${graph}', '${org}', '${graph}', 'org_${org}_${graph}');
  `);
  const stamp = '2026-12-12T00:00:00Z';
  const journalPath = join(tmpdir(), 'pglite-16015-skos-journal.jsonl');
  writeFileSync(journalPath, [
    { type: 'ConceptSchemeUpserted', ts: stamp, id: 'cs_kinds', slug: 'kinds', role: 'kind' },
    { type: 'ConceptCreated', ts: stamp, id: 'cpt_claim', scheme_id: 'cs_kinds',
      scheme_slug: 'kinds', scheme_role: 'kind', slug: 'claim', pref_label: 'Claim',
      origin: 'core', behavior: { ep_prior: 0.5 } },
    // The re-seed: same canonical id, no `behavior`.
    { type: 'ConceptCreated', ts: stamp, id: 'cpt_claim', scheme_id: 'cs_kinds',
      scheme_slug: 'kinds', slug: 'claim', pref_label: 'Claim', origin: 'core' },
  ].map((record) => JSON.stringify(record)).join('\n') + '\n', 'utf8');
  const skosPlan = JSON.parse(execFileSync('python3', ['-c', PROJECTION_PY,
    join(REPO_ROOT, 'tortoise', 'record_projection.py'), journalPath, org, graph],
  { encoding: 'utf8' }));
  await db.exec('BEGIN');
  for (const statement of skosPlan.plan) {
    await db.query(statement.sql, statement.params);
  }
  await db.exec('COMMIT');
  const keptBehavior = await db.query(
    `SELECT behavior, status FROM public.concept WHERE node_key = 'cpt_claim'`);
  if (keptBehavior.rows.length !== 1) {
    throw new Error(`the Concept row did not land: ${JSON.stringify(keptBehavior.rows)}`);
  }
  const behaviour = keptBehavior.rows[0].behavior;
  const prior = (typeof behaviour === 'string' ? JSON.parse(behaviour) : behaviour)?.ep_prior;
  if (Number(prior) !== 0.5) {
    throw new Error('a replay that omits `behavior` WIPED the stored payload: '
      + `${JSON.stringify(behaviour)}`);
  }
  console.log('✓ #16015: a replayed ConceptCreated that omits `behavior` keeps the stored payload');
} catch (e) {
  console.error(`✗ #16015 SKOS record replay FAILED:\n  ${e.message.split('\n').slice(0, 6).join('\n  ')}`);
  process.exit(1);
}

// ── #9553 (R5 class 2): the capture's CONTAINS edge lands a `relation` row ──
//
// `contains_session` rides the `PointAdded` ENVELOPE, not the point payload
// (a Point property of that name would let a caller forge a container link on
// replay). `_RECORD_ONLY_KEYS` dropped the key — correctly — and dropped the
// EDGE with it: a JOURNAL rebuild restored `(:Session)-[:CONTAINS]->(:Point)`
// (its fold reads the same envelope key) while a RECORD-sourced rebuild
// restored nothing, so `relation` was 0 rows after a capture. The fix is a
// relation upsert emitted AFTER the point's identity row, because the endpoints
// are composite FKs into `node_identity`: replayed out of order it resolves 0
// endpoints and lands nothing — which is what the row count below reports.
try {
  const tenant = ['9553-org', '9553-graph'];
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('9553-org', '9553-org', 'org_9553-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('9553-graph', '9553-org', '9553-graph', 'org_9553-org_9553-graph');
  `);
  const fixture = join(HERE, '..', 'fixtures', 'record_projection_journal.jsonl');
  const all = readFileSync(fixture, 'utf8').split('\n').filter((l) => l.trim());
  // The LIVE order, taken from the shared fixture instead of restated: the
  // session container is journaled BEFORE the turn loop emits any `PointAdded`
  // (`sdk._write_session_and_turns`), while this fixture lists `SessionRecorded`
  // AFTER the Points it contains. Replaying the pair in the fixture's own order
  // would run the edge before its endpoint existed and land NOTHING — the exact
  // failure mode this leg exists to catch — so the order here is the live one.
  const sessionRecord = all.find(
    (l) => l.includes('"SessionRecorded"') && l.includes('"sess1"'));
  const turnRecord = all.find((l) => l.includes('"contains_session"'));
  if (!sessionRecord || !turnRecord) {
    throw new Error('the shared fixture no longer carries a SessionRecorded plus '
      + 'a contains_session PointAdded — this leg would prove nothing, and a '
      + 'silent skip reads as a pass');
  }
  const prefix = join(tmpdir(), `9553-prefix-${process.pid}.jsonl`);
  writeFileSync(prefix, `${sessionRecord}\n${turnRecord}\n`);
  const emitted = JSON.parse(execFileSync(
    'python3',
    ['-c', PROJECTION_PY, join(REPO_ROOT, 'tortoise', 'record_projection.py'),
     prefix, ...tenant],
    { encoding: 'utf8' },
  ));
  if (!emitted.plan.some((x) => x.sql.startsWith('INSERT INTO public.relation'))) {
    throw new Error('the pair emitted NO relation statement at all — the '
      + 'CONTAINS producer is gone and the record loses the session container '
      + 'again (#9553 R5 class 2)');
  }
  const applyPrefix = async () => {
    await db.exec('BEGIN');
    for (const statement of emitted.plan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  const readContains = async () => db.query(
    `SELECT rel_type, src_label, src_key, tgt_label, tgt_key, idx
       FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'CONTAINS'`,
    tenant);
  await applyPrefix();
  const first = await readContains();
  if (first.rows.length !== 1) {
    const diag = await db.query(
      `SELECT
         (SELECT count(*) FROM public.session
            WHERE org_id = $1 AND graph_id = $2 AND node_key = 'sess1')  AS session_row,
         (SELECT count(*) FROM public.point
            WHERE org_id = $1 AND graph_id = $2 AND node_key = 'p1')     AS point_row,
         (SELECT count(*) FROM public.node_identity
            WHERE org_id = $1 AND graph_id = $2
              AND node_label = 'Session' AND node_key = 'sess1')         AS session_identity,
         (SELECT count(*) FROM public.node_identity
            WHERE org_id = $1 AND graph_id = $2
              AND node_label = 'Point' AND node_key = 'p1')              AS point_identity`,
      tenant);
    throw new Error(
      `expected exactly 1 CONTAINS relation row, got ${first.rows.length} — an `
      + 'endpoint was absent when the insert ran (ORDERING), or the envelope '
      + `key was dropped. endpoints: ${JSON.stringify(diag.rows[0])}`);
  }
  const row = first.rows[0];
  const got = `${row.src_label}/${row.src_key} -> ${row.tgt_label}/${row.tgt_key} idx=${row.idx}`;
  const want = 'Session/sess1 -> Point/p1 idx=0';
  if (got !== want) {
    throw new Error(
      `the CONTAINS row is ${got}, expected ${want} — the endpoint resolution `
      + 'or the envelope directive is wrong');
  }
  // Idempotent: the upsert is keyed on the relation's UNIQUE identity, so a
  // SECOND replay of the same segment (the retry a crash produces) converges.
  await applyPrefix();
  const second = await readContains();
  if (second.rows.length !== 1) {
    throw new Error(
      `a second replay produced ${second.rows.length} CONTAINS rows (expected `
      + '1) — the relation upsert is not idempotent');
  }
  unlinkSync(prefix);
  console.log('✓ #9553: the capture CONTAINS edge lands one `relation` row '
    + '(Session/sess1 -> Point/p1), and re-replays idempotently');
} catch (e) {
  console.error(`✗ #9553 R5/CONTAINS FAILED:\n  ${e.message.split('\n').slice(0, 6).join('\n  ')}`);
  process.exit(1);
}

// ── #9553 (R5 class 4): a STRUCTURAL edge lands a `relation` row ──────────
//
// The structural predicates (`ownedBy`, `hasPart`, `dependsOn`,
// `wasDerivedFrom`, `references`, the bare `about*`) had a working
// `DirectEdgeCreated` fold and NO PRODUCER: the edge lane wrote a bare MERGE
// and journaled nothing, so both rebuild routes lost the topology. The producer
// now emits §4.4's flat descriptor WITH `source_label`/`target_label`, because
// `relation.src_label`/`tgt_label` are bound VALUES and each label resolves its
// endpoint through its own key column — a `Subject` keys `name`, so a
// descriptor naming only `Point` would resolve an absent endpoint and land
// NOTHING, silently. That is what the key assertion below measures: the row
// must file the SUBJECT by its NAME, not by the journal id.
//
// The segment is built from the SHARED fixture's own records (its `PointAdded`
// and `SubjectAdded`) plus the descriptor the producer emits, so this leg
// cannot drift from the record shapes the rest of the suite replays.
try {
  const tenant = ['9553c4-org', '9553c4-graph'];
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('9553c4-org', '9553c4-org', 'org_9553c4-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('9553c4-graph', '9553c4-org', '9553c4-graph',
              'org_9553c4-org_9553c4-graph');
  `);
  const fixture = join(HERE, '..', 'fixtures', 'record_projection_journal.jsonl');
  const all = readFileSync(fixture, 'utf8').split('\n').filter((l) => l.trim());
  // Matched on the COMPACT spelling the fixture file uses (no space after the
  // colon) — a pretty-printed assumption here would silently find nothing and
  // turn this leg into the skip it refuses to be.
  const subjectRecord = all.find(
    (l) => l.includes('"type":"SubjectAdded"') && l.includes('"id":"sub1"'));
  const pointRecord = all.find(
    (l) => l.includes('"type":"PointAdded"') && l.includes('"id":"p1"'));
  if (!subjectRecord || !pointRecord) {
    throw new Error('the shared fixture no longer carries SubjectAdded sub1 and '
      + 'PointAdded p1 — this leg would prove nothing, and a silent skip reads '
      + 'as a pass');
  }
  // The descriptor the PRODUCER writes (TortoiseSDK._record_structural_edge).
  // Restated here on purpose: this leg is the record route's gate, so it must
  // consume the shape the producer emits rather than derive it from the same
  // code the producer runs.
  const descriptor = JSON.stringify({
    type: 'DirectEdgeCreated',
    ts: '2026-10-24T00:00:00Z',
    event_id: 'ev-c4-ownedby',
    projection_version: 2,
    id: 'p1->sub1:ownedBy',
    src: 'p1',
    tgt: 'sub1',
    edge_type: 'ownedBy',
    source_label: 'Point',
    target_label: 'Subject',
  });
  const segment = join(tmpdir(), `9553c4-${process.pid}.jsonl`);
  const subject = JSON.parse(subjectRecord);
  const mention = (name, aliases, sources, event_id) => JSON.stringify({
    ...subject, name, aliases, event_id, aliasSources: JSON.stringify(sources),
  });
  const brook = { alias: 'Brook', sources: ['first'] };
  const sea = { alias: 'Sea', sources: ['second'] };
  writeFileSync(segment, [
    pointRecord,
    mention(null, ['Ghost'], [], 'missing-name'),
    mention('  ', ['Ghost'], [], 'blank-name'),
    mention(subject.name, ['Brook', 'Legacy'], [brook], subject.event_id),
    mention('Ocean', ['TEAM-X', 'BROOK', 'Legacy', 'Sea'], [
      { alias: 'BROOK', sources: ['second'] }, { alias: 'Legacy', sources: ['second'] }, sea,
    ], 'second-mention'),
    descriptor,
  ].join('\n') + '\n');
  const emitted = JSON.parse(execFileSync(
    'python3',
    ['-c', PROJECTION_PY, join(REPO_ROOT, 'tortoise', 'record_projection.py'),
     segment, ...tenant],
    { encoding: 'utf8' },
  ));
  if (!emitted.plan.some((x) => x.sql.startsWith('INSERT INTO public.relation'))) {
    throw new Error('the segment emitted NO relation statement at all — the '
      + 'DirectEdgeCreated carrier stopped materialising (#9553 R5 class 4)');
  }
  const applySegment = async () => {
    await db.exec('BEGIN');
    for (const statement of emitted.plan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  const readOwnedBy = async () => db.query(
    `SELECT rel_type, src_label, src_key, tgt_label, tgt_key, idx
       FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'ownedBy'`,
    tenant);
  await applySegment();
  const first = await readOwnedBy();
  if (first.rows.length !== 1) {
    const diag = await db.query(
      `SELECT
         (SELECT count(*) FROM public.point
            WHERE org_id = $1 AND graph_id = $2 AND node_key = 'p1')     AS point_row,
         (SELECT count(*) FROM public.subject
            WHERE org_id = $1 AND graph_id = $2 AND node_key = 'sub1')   AS subject_by_key,
         (SELECT count(*) FROM public.subject
            WHERE org_id = $1 AND graph_id = $2 AND name = 'team-x')     AS subject_by_name,
         (SELECT count(*) FROM public.node_identity
            WHERE org_id = $1 AND graph_id = $2
              AND node_label = 'Subject' AND node_key = 'sub1')          AS subject_identity`,
      tenant);
    throw new Error(
      `expected exactly 1 ownedBy relation row, got ${first.rows.length} — the `
      + 'descriptor landed no row (an ABSENT endpoint: the Point/Subject record '
      + `rows or their node_identity rows are missing). endpoints: ${JSON.stringify(diag.rows[0])}`);
  }
  const row = first.rows[0];
  const got = `${row.src_label}/${row.src_key} -> ${row.tgt_label}/${row.tgt_key} idx=${row.idx}`;
  // #9881: the Subject's key IS its id, so the edge is filed under `sub1` and
  // the NAME it was registered with lives in the row's `name` column. A
  // name-keyed endpoint here would be the pre-#3590 shape the key move removes.
  const want = 'Point/p1 -> Subject/sub1 idx=0';
  if (got !== want) {
    throw new Error(
      `the ownedBy row is ${got}, expected ${want} — a `
      + '`source_label`/`target_label` the record does not honour would file the '
      + 'endpoint under the wrong label (or land nothing), which is the silently '
      + 'empty shape this family exists to prevent');
  }
  await applySegment();
  const second = await readOwnedBy();
  if (second.rows.length !== 1) {
    throw new Error(
      `a second replay produced ${second.rows.length} ownedBy rows (expected 1) `
      + '— the relation upsert is not idempotent for this family');
  }
  unlinkSync(segment);
  const named = await db.query(
    `SELECT name, props FROM public.subject
      WHERE org_id = $1 AND graph_id = $2 AND node_key = 'sub1'`, tenant);
  if (named.rows[0]?.name !== 'team-x') {
    throw new Error(
      'the Subject row keyed by sub1 does not carry name=team-x — the name '
      + `column is what keeps the name addressable after the key move (#9881): ${JSON.stringify(named.rows)}`);
  }
  const props = named.rows[0].props;
  if (JSON.stringify(props.aliases) !== JSON.stringify(['Brook', 'Legacy', 'Sea'])
      || props._aliasText !== 'Brook Legacy Sea'
      || props.aliasSources !== JSON.stringify([brook, sea])) {
    throw new Error(`Subject alias replay changed spelling or provenance: ${JSON.stringify(props)}`);
  }
  console.log('✓ #9553: a structural `ownedBy` edge lands one `relation` row '
    + '(Point/p1 -> Subject/sub1, the Subject filed by its ID with the name kept '
    + 'as a column — #9881), and re-replays idempotently');
} catch (e) {
  console.error(`✗ #9553 R5/class-4 FAILED:\n  ${e.message.split('\n').slice(0, 6).join('\n  ')}`);
  process.exit(1);
}

// ── #1383/20261023000002: the backfill repair is ONE statement, and it repairs ─
//
// Two drills, because the two claims are different:
//
//  A ATOMICITY — the property the merged 20261021000001 lacks. Its backfill is
//    four top-level statements (DISABLE / UPDATE / UPDATE / ENABLE) among the
//    file's others, so a per-statement apply (`psql -f`, autocommit per
//    statement) that stops between any two of them can commit the DISABLE and
//    never reach the ENABLE, leaving `blog_posts_set_updated_at` off for every
//    blog write afterwards — silently. This drill therefore replays the file
//    the way that apply does, ONE TOP-LEVEL STATEMENT AT A TIME, and requires
//    the trigger to be ENABLED after EVERY prefix: that is the invariant (no
//    stop point leaves it off), and a prefix alone is not enough — the merged
//    file's FIRST statement is an ADD COLUMN, so stopping there proves nothing.
//    Red as soon as a prefix leaves it disabled; green only when the whole
//    backfill is one statement.
//
//  B REPAIR — the forward migration must converge a database that IS in that
//    damaged state (the live project may be, if the out-of-band apply of
//    20261021000001 truncated): trigger DISABLED, and rows the backfill never
//    reached. The damaged state is constructed explicitly and then the
//    migration text is executed over it.
const BACKFILL_MIGRATION = '20261023000002_blog_author_backfill_atomic.sql';
const BACKFILL_SQL = readFileSync(`${MIG_DIR}/${BACKFILL_MIGRATION}`, 'utf8');
const readTriggerState = async () => {
  const r = await db.query(`SELECT tgenabled FROM pg_trigger
     WHERE tgname = 'blog_posts_set_updated_at'
       AND tgrelid = 'public.blog_posts'::regclass`);
  return r.rows[0] ? r.rows[0].tgenabled : undefined;
};

try {
  const statements = splitTopLevelStatements(BACKFILL_SQL);
  for (let n = 1; n <= statements.length; n += 1) {
    await db.exec(statements[n - 1]);
    const state = await readTriggerState();
    if (state !== 'O') {
      console.error(
        `✗ #1383: after TOP-LEVEL STATEMENT ${n} of ${statements.length}, `
        + `tgenabled=${state} (disabled). A per-statement apply that stops here — `
        + 'a lock timeout, a dropped connection, a Ctrl-C — commits the DISABLE and '
        + 'leaves updated_at frozen for every blog write afterwards, silently. The '
        + 'whole backfill must be ONE statement (a DO block) so no stop point exists:');
      console.error(`  offending prefix ends with: ${JSON.stringify(statements[n - 1].trim().slice(-160))}`);
      process.exit(1);
    }
  }
  console.log(
    `✓ #1383: the backfill repair is ${statements.length} top-level statement(s) — `
    + 'no stop point of a per-statement apply leaves the trigger disabled');
} catch (e) {
  console.error(`✗ #1383 prefix drill FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

try {
  // Construct the damaged state a truncated apply of 20261021000001 leaves:
  // the DISABLE committed, and a row the backfill never reached.
  await db.exec(`
    ALTER TABLE public.blog_posts DISABLE TRIGGER blog_posts_set_updated_at;
    INSERT INTO public.blog_posts
      (slug, title, author, status, created_at, updated_at)
    VALUES ('1383b-repair-anon', '1383b repair anon', 'Tortoise team', 'draft',
            '2026-05-05T00:00:00Z', '2026-05-05T00:00:00Z');
  `);
  const damaged = await readTriggerState();
  if (damaged !== 'D') {
    throw new Error(`the drill could not construct the damaged state (tgenabled=${damaged}) — it would prove nothing`);
  }
  await db.exec(BACKFILL_SQL);
  const state = await readTriggerState();
  const row = (await db.query(`SELECT author, author_image_url, updated_at
     FROM public.blog_posts WHERE slug = '1383b-repair-anon'`)).rows[0] || {};
  if (state !== 'O') {
    throw new Error(`the repair left tgenabled=${state} — the truncated-apply state is NOT converged`);
  }
  if (row.author !== 'Daniel Ospina'
      || row.author_image_url !== 'https://tortoise.premiselabs.co/blog/author-daniel-ospina.jpg') {
    throw new Error(`the repair did not complete the backfill: ${JSON.stringify(row)}`);
  }
  const stamp = row.updated_at instanceof Date
    ? row.updated_at.toISOString() : String(row.updated_at);
  if (!stamp.startsWith('2026-05-05')) {
    throw new Error(
      `the repair BUMPED updated_at (${stamp}) — the backfill ran with the trigger `
      + 'enabled, so a repaired post would print "Updated <today>" and open the '
      + '30-minute no-cache window');
  }
  await db.exec(`DELETE FROM public.blog_posts WHERE slug = '1383b-repair-anon';`);
  console.log('✓ #1383: the repair converges a truncated apply (trigger re-enabled, '
    + 'backfill completed, updated_at preserved)');
} catch (e) {
  console.error(`✗ #1383 forward-repair drill FAILED:\n  ${e.message.split('\n').slice(0, 4).join('\n  ')}`);
  process.exit(1);
}

// ── #9553 (R5 class 1): the point-PROPERTY edge lands a `relation` row ──
//
// `_upsert_point_edges` derives `extractedFrom` from the Point's own payload
// (`_link_source`), so a JOURNAL rebuild restored
// `(:Point)-[:extractedFrom]->(:Source)` while a RECORD-sourced rebuild restored
// nothing: the point row carried `extracted_from` and not a single relation row
// carried the edge. Unlike the CONTAINS leg above, the two records here are
// SYNTHETIC — the shared fixture carries no `extractedFrom` — so the segment is
// spelled out rather than lifted, and it is the LIVE order: the Source is
// journaled before the Point whose payload names it
// (`sdk._materialize_session_source` mints the capture Source first).
//
// ⛔ ONE RESIDUAL, asserted by the DIAGNOSTIC below rather than by a green row:
// the insert RESOLVES the Source from the record's own `source` row. Replay the
// Point first and it lands nothing — the `absent` verdict every relation gives,
// not a minted endpoint. A record-sourced rebuild is fed in journal order
// (#9190); the reverse order is the documented gap, not a contract.
try {
  const tenant = ['9553c1-org', '9553c1-graph'];
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('9553c1-org', '9553c1-org', 'org_9553c1-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('9553c1-graph', '9553c1-org', '9553c1-graph', 'org_9553c1-org_9553c1-graph');
  `);
  const sourceRecord = {
    type: 'SourceCreated', ts: '2026-10-22T00:00:01Z', id: 'src1',
    url: 'src1', sourceKind: 'document', contentHash: 'h1',
  };
  const pointRecord = {
    type: 'PointAdded', ts: '2026-10-22T00:00:02Z', id: 'p1',
    point: {
      id: 'p1', content: 'extracted claim', pointKind: 'observation',
      extractedFrom: 'src1',
      // #5256: the read-version anchor rides the Point's OWN carrier, keyed by
      // the raw ref, and the record must stamp it on the EDGE
      // (`relation.source_version`), not smuggle it into `relation.props`
      // (`chk_relation_props_no_derived` exists to stop exactly that class).
      sourceVersionTransit: [['src1', 'h1']],
    },
  };
  const segment = join(tmpdir(), `9553c1-${process.pid}.jsonl`);
  writeFileSync(segment, `${JSON.stringify(sourceRecord)}\n${JSON.stringify(pointRecord)}\n`);
  // All four segments belong to one journal. Advance on emission only.
  // A retry executes the already emitted statements at the same positions.
  let nextSeq = 1;
  function emitSegment(path) {
    const batch = JSON.parse(execFileSync(
      'python3',
      ['-c', PROJECTION_PY, join(REPO_ROOT, 'tortoise', 'record_projection.py'),
       path, ...tenant, String(nextSeq)],
      { encoding: 'utf8' },
    ));
    nextSeq += batch.records;
    return batch.plan;
  }
  const initialPlan = emitSegment(segment);
  if (!initialPlan.some((x) => x.sql.startsWith('INSERT INTO public.relation'))) {
    throw new Error('the pair emitted NO relation statement at all — the '
      + 'extractedFrom producer is gone and the record loses the provenance '
      + 'edge again (#9553 R5 class 1)');
  }
  const applySegment = async () => {
    await db.exec('BEGIN');
    for (const statement of initialPlan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  const readProvenance = async () => db.query(
    `SELECT rel_type, src_label, src_key, tgt_label, tgt_key, idx, source_version
       FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'extractedFrom'`,
    tenant);
  await applySegment();
  const first = await readProvenance();
  if (first.rows.length !== 1) {
    const diag = await db.query(
      `SELECT
         (SELECT count(*) FROM public.source
            WHERE org_id = $1 AND graph_id = $2 AND node_key = 'src1')  AS source_row,
         (SELECT count(*) FROM public.point
            WHERE org_id = $1 AND graph_id = $2 AND node_key = 'p1')    AS point_row,
         (SELECT count(*) FROM public.node_identity
            WHERE org_id = $1 AND graph_id = $2
              AND node_label = 'Source' AND node_key = 'src1')        AS source_identity,
         (SELECT count(*) FROM public.node_identity
            WHERE org_id = $1 AND graph_id = $2
              AND node_label = 'Point' AND node_key = 'p1')           AS point_identity`,
      tenant);
    throw new Error(
      `expected exactly 1 extractedFrom relation row, got ${first.rows.length} — `
      + 'the target Source was absent when the insert ran (ORDERING), or the '
      + `point-property directive was dropped. endpoints: ${JSON.stringify(diag.rows[0])}`);
  }
  const row = first.rows[0];
  const got = `${row.src_label}/${row.src_key} -> ${row.tgt_label}/${row.tgt_key} `
    + `idx=${row.idx} version=${row.source_version}`;
  const want = 'Point/p1 -> Source/src1 idx=0 version=h1';
  if (got !== want) {
    throw new Error(
      `the extractedFrom row is ${got}, expected ${want} — the endpoint `
      + 'resolution (node_key, never the `id` fallback) or the #5256 anchor is wrong');
  }
  // Idempotent: the upsert is keyed on the relation's UNIQUE identity.
  await applySegment();
  const second = await readProvenance();
  if (second.rows.length !== 1) {
    throw new Error(
      `a second replay produced ${second.rows.length} extractedFrom rows `
      + '(expected 1) — the relation upsert is not idempotent');
  }
  unlinkSync(segment);
  console.log('✓ #9553: the point-property extractedFrom edge lands one `relation` row '
    + '(Point/p1 -> Source/src1, source_version=h1), and re-replays idempotently');

  // ── #9553 review P1: a URL-VARIANT ref resolves to the REGISTERED Source ──
  //
  // The fold does not address a `:Source` by the raw ref: `_mint_source_stub`
  // calls `resolve_source_key` FIRST (canonicalise, then take the url of any
  // Source already registered under that canonical form) and only then MERGEs.
  // So a point whose `extractedFrom` is a tracking-param VARIANT of a registered
  // Source lands its edge on the REGISTERED node. A record that matched the raw
  // ref alone found no `source` row and emitted a relation whose target subselect
  // was empty: zero rows, no error, while the journal rebuild restored the edge.
  //
  // The record's `canonical_url` column is fed by NO payload —
  // `projection/entities.py::_EntityHandlers._SOURCE_HANDLED` puts `canonicalUrl`
  // among the writer-DERIVED keys — so the projection derives it from the node's
  // own key; this leg fails if either half regresses (the derivation, or the
  // two-spelling resolution).
  const variantRecords = [
    {
      type: 'SourceCreated', ts: '2026-10-22T00:00:03Z', id: 'https://example.com/a',
      url: 'https://example.com/a', sourceKind: 'document', contentHash: 'h2',
    },
    {
      type: 'PointAdded', ts: '2026-10-22T00:00:04Z', id: 'p2',
      point: {
        id: 'p2', content: 'variant claim', pointKind: 'observation',
        extractedFrom: 'https://example.com/a/?utm_source=x',
      },
    },
  ];
  const variantSegment = join(tmpdir(), `9553c1v-${process.pid}.jsonl`);
  writeFileSync(variantSegment,
    variantRecords.map((r) => JSON.stringify(r)).join('\n') + '\n');
  const variantPlan = emitSegment(variantSegment);
  await db.exec('BEGIN');
  for (const statement of variantPlan) {
    await db.query(statement.sql, statement.params);
  }
  await db.exec('COMMIT');
  const canonicalRow = await db.query(
    `SELECT node_key, canonical_url FROM public.source
      WHERE org_id = $1 AND graph_id = $2 AND node_key = 'https://example.com/a'`,
    tenant);
  if (canonicalRow.rows.length !== 1 || canonicalRow.rows[0].canonical_url !== 'https://example.com/a') {
    throw new Error(
      'the record did not derive the Source canonical identity '
      + `(rows: ${JSON.stringify(canonicalRow.rows)}) — no payload may carry it, so a `
      + 'URL-variant ref cannot resolve and the provenance edge is lost');
  }
  const variantRows = await db.query(
    `SELECT src_label, src_key, tgt_label, tgt_key, idx FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'extractedFrom'
        AND src_key = 'p2'`,
    tenant);
  const variantGot = variantRows.rows.map((r) =>
    `${r.src_label}/${r.src_key} -> ${r.tgt_label}/${r.tgt_key}`);
  if (variantRows.rows.length !== 1
      || variantGot[0] !== 'Point/p2 -> Source/https://example.com/a') {
    throw new Error(
      `the variant ref resolved to ${JSON.stringify(variantGot)}, expected exactly `
      + '["Point/p2 -> Source/https://example.com/a"] — the fold resolves a variant '
      + 'to the registered Source, so a record that binds only the raw ref is POORER '
      + 'than the graph and a record-sourced rebuild drops the edge (#9553 review P1)');
  }
  unlinkSync(variantSegment);
  console.log('✓ #9553: a URL-variant ref resolves to the registered Source '
    + '(Point/p2 -> Source/https://example.com/a), matching the fold');

  // ── #9553 '#5256': the anchor is written ON CREATE, never ADVANCED ──
  //
  // The fold stamps `r.sourceVersion` through `_anchor_on_create` (`ON CREATE
  // SET`), and `_link_source` states the rule: "a re-link must not ADVANCE a
  // recorded version". The record writes the anchor through ON CONFLICT, whose
  // generic `DO UPDATE SET c = EXCLUDED.c` WOULD advance it — a re-emitted
  // `PointAdded` (`create_point` appends one before a DETACH DELETE and may
  // append a second) carrying a newer hash then rewrites an anchor the journal
  // route keeps, and the two rebuild routes disagree about the same journal.
  // This leg replays that second record and asserts the FIRST hash survives.
  const rerunSegment = join(tmpdir(), `9553c1a-${process.pid}.jsonl`);
  writeFileSync(rerunSegment, `${JSON.stringify({
    ...pointRecord, ts: '2026-10-22T00:00:09Z',
    point: { ...pointRecord.point, sourceVersionTransit: [['src1', 'h2']] },
  })}\n`);
  const rerunPlan = emitSegment(rerunSegment);
  await db.exec('BEGIN');
  for (const statement of rerunPlan) {
    await db.query(statement.sql, statement.params);
  }
  await db.exec('COMMIT');
  const reAnchored = await db.query(
    `SELECT src_key, source_version FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'extractedFrom'
        AND src_key = 'p1'`,
    tenant);
  if (reAnchored.rows.length !== 1) {
    throw new Error(
      `replaying the same edge produced ${reAnchored.rows.length} p1 rows (expected 1) `
      + '— the relation upsert is not keyed on its UNIQUE identity');
  }
  if (reAnchored.rows[0].source_version !== 'h1') {
    throw new Error(
      `the replayed edge ADVANCED its read-version anchor to `
      + `${JSON.stringify(reAnchored.rows[0].source_version)} (expected 'h1') — the `
      + 'fold stamps it ON CREATE, so a re-link must not overwrite a recorded '
      + 'version; the record is diverging from the journal route (#5256/#5199)');
  }
  unlinkSync(rerunSegment);
  console.log('✓ #9553: the read-version anchor is written ON CREATE — a replayed '
    + 'record with a NEWER hash keeps the recorded h1 (the fold\'s ON CREATE rule)');

  // ── #9553 class 1: a PROMOTE record carries the family too ──
  //
  // `apply()` materialises a Point from four arms and three of them reach
  // `_upsert_point_edges`, which reads `extractedFrom` with no type gate of its
  // own: `PointAdded`/`OperatorAdded` (`self._upsert(p)`) and
  // `PointPromoted`/`OperatorPromoted` (`self._upsert(gated_promote_payload(...))`
  // / `self._upsert(_promotion_point_with_operator(...))`, neither wrapper
  // dropping the ref). A promote-only record is the #2256 capture case, where
  // the promote IS the operator's only durable record — so declining the promote
  // rows would leave the record POORER than the graph on the engine `rebuild` /
  // `recover_from_log` run.
  const promoteRecords = [
    {
      type: 'SourceCreated', ts: '2026-10-22T00:00:10Z', id: 'src3',
      url: 'src3', sourceKind: 'document', contentHash: 'h3',
    },
    {
      type: 'PointPromoted', ts: '2026-10-22T00:00:11Z', id: 'p3',
      point: {
        id: 'p3', content: 'promoted claim', pointKind: 'observation',
        extractedFrom: 'src3',
      },
    },
  ];
  const promoteSegment = join(tmpdir(), `9553c1p-${process.pid}.jsonl`);
  writeFileSync(promoteSegment,
    promoteRecords.map((r) => JSON.stringify(r)).join('\n') + '\n');
  const promotePlan = emitSegment(promoteSegment);
  if (!promotePlan.some((x) => x.sql.startsWith('INSERT INTO public.relation'))) {
    throw new Error('the PointPromoted record emitted NO relation statement — a '
      + 'promote-only operator has the extractedFrom edge in the graph (`apply()`) '
      + 'and none in the record, the record POORER than the graph (#9553 class 1)');
  }
  await db.exec('BEGIN');
  for (const statement of promotePlan) {
    await db.query(statement.sql, statement.params);
  }
  await db.exec('COMMIT');
  const promotedRows = await db.query(
    `SELECT src_label, src_key, tgt_label, tgt_key FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'extractedFrom'
        AND src_key = 'p3'`,
    tenant);
  const promotedGot = promotedRows.rows.map((r) =>
    `${r.src_label}/${r.src_key} -> ${r.tgt_label}/${r.tgt_key}`);
  if (promotedRows.rows.length !== 1
      || promotedGot[0] !== 'Point/p3 -> Source/src3') {
    throw new Error(
      `the promote record landed ${JSON.stringify(promotedGot)}, expected exactly `
      + '["Point/p3 -> Source/src3"]');
  }
  const journal = await db.query(
    `SELECT seq::int, event_type FROM public.journal_event
      WHERE org_id = $1 AND graph_id = $2 ORDER BY seq`, tenant);
  const positions = journal.rows.map((r) => [r.seq, r.event_type]);
  const expected = [sourceRecord, pointRecord, ...variantRecords, pointRecord, ...promoteRecords]
    .map((event, i) => [i + 1, event.type]);
  if (JSON.stringify(positions) !== JSON.stringify(expected)) {
    throw new Error(`#9553 segment replay lost or renumbered journal events: ${JSON.stringify(positions)}`);
  }
  unlinkSync(promoteSegment);
  console.log('✓ #9553: a PointPromoted record carries the extractedFrom row too '
    + '(Point/p3 -> Source/src3), matching apply()\'s promote arm');
} catch (e) {
  console.error(`✗ #9553 R5/EXTRACTED-FROM FAILED:\n  ${e.message.split('\n').slice(0, 6).join('\n  ')}`);
  process.exit(1);
}


// ── #9553 (R5 class 3): the OPERATOR's own topology lands ─────────────────────
//
// An operator's `IMPL`/`NAND`/`hasPart` edge, its reverse `INPUT`, and the
// canonical `mitigated_by` mirror exist only as `_create_edges` Cypher driven
// from the `{op_type, inputs}` descriptor in the Point's snapshot. The record
// materialised the operator's `point` row and emitted no `relation` row, so a
// JOURNAL rebuild restored the epistemic topology while a RECORD-sourced
// rebuild restored the claims and none of their structure.
//
// Two things this leg can only prove against a REAL Postgres: that the
// four-label endpoint probe is valid SQL, and that the endpoint LABEL comes
// from the record's own node rows — an operator input may be any of
// Point/Subject/Object/Event (#7902), so the label cannot be assumed.
try {
  const tenant = ['9553c3-org', '9553c3-graph'];
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('9553c3-org', '9553c3-org', 'org_9553c3-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('9553c3-graph', '9553c3-org', '9553c3-graph', 'org_9553c3-org_9553c3-graph');
  `);
  const records = [
    // The inputs' own node records must precede the operator's, or the
    // relation insert has no `node_identity` endpoint to join (the `absent`
    // verdict every relation gives).
    { type: 'PointAdded', ts: '2026-10-23T00:00:01Z', id: 'p1',
      point: { id: 'p1', content: 'the claim', pointKind: 'observation' } },
    { type: 'SubjectAdded', ts: '2026-10-23T00:00:02Z', id: 's1',
      name: 'sub1', subjectKind: 'other' },
    // The DOMINANT `EventRecorded` shape: `eventId` nested under `event`, no
    // `id` — so this row's `id` COLUMN is NULL and only `node_key` carries the
    // key the graph's node holds as BOTH `id` and `eventId` (`_upsert_event`).
    // A resolver matching `event.id` finds nothing here and files no row.
    { type: 'EventRecorded', ts: '2026-10-23T00:00:02Z',
      event: { eventId: 'ev1', eventKind: 'decision' } },
    // IMPL over a Point, a Subject AND an Event input: the labels the resolver
    // must tell apart, and the one the old `Point`-only assumption lost.
    { type: 'OperatorAdded', ts: '2026-10-23T00:00:03Z', id: 'op1',
      point: { id: 'op1', content: 'why', is_operator: true, op_type: 'IMPL',
               operator: { op_type: 'IMPL', inputs: ['p1', 's1', 'ev1'] } } },
    // A mitigation: a NON-operator Point carrying the operator descriptor and
    // a usable strength — the `OperatorAdded` shape `#4937`/#5048 depend on.
    { type: 'OperatorAdded', ts: '2026-10-23T00:00:04Z', id: 'mid',
      point: { id: 'mid', content: 'counter-evidence', is_operator: false,
               mitigation_strength: 0.4,
               operator: { op_type: 'IMPL', inputs: ['op1'] } } },
  ];
  const segment = join(tmpdir(), `9553c3-${process.pid}.jsonl`);
  writeFileSync(segment, records.map((r) => JSON.stringify(r)).join('\n') + '\n');
  const emitted = JSON.parse(execFileSync(
    'python3',
    ['-c', PROJECTION_PY, join(REPO_ROOT, 'tortoise', 'record_projection.py'),
     segment, ...tenant],
    { encoding: 'utf8' },
  ));
  const relationCount = emitted.plan
    .filter((x) => x.sql.startsWith('INSERT INTO public.relation')
      && !(Array.isArray(x.params) && (x.params[2] === 'HAS_KIND' || x.params[2] === 'HAS_GENRE')))
    .length;
  if (relationCount !== 9) {
    throw new Error(`expected 9 relation statements (3 IMPL + 3 INPUT + `
      + `IMPL/INPUT/mitigated_by for the mitigation), got ${relationCount} — the `
      + 'operator edge producer is gone and the record loses the topology again '
      + '(#9553 R5 class 3)');
  }
  const applySegment = async () => {
    await db.exec('BEGIN');
    for (const statement of emitted.plan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  const readEdges = async () => db.query(
    `SELECT rel_type, src_label, src_key, tgt_label, tgt_key, idx
       FROM public.relation
      WHERE org_id = $1 AND graph_id = $2
        AND rel_type NOT IN ('HAS_KIND', 'HAS_GENRE')
      ORDER BY rel_type, idx, src_key`, tenant);
  await applySegment();
  const first = await readEdges();
  // Sorted on BOTH sides: the SQL's `ORDER BY rel_type, idx, src_key` leaves
  // equal keys (two inputs at one idx) in an order no clause pins, so comparing
  // it verbatim against a JS-sorted `want` asserts a tie-break nobody promised.
  const got = first.rows.map((r) => `${r.rel_type} ${r.src_label}/${r.src_key}`
    + ` -> ${r.tgt_label}/${r.tgt_key} idx=${r.idx}`).sort();
  const want = [
    // The Subject input is filed under Subject/s1 — its NODE_KEY, which is its
    // stable `id` since #9881 (`sub1` is the NAME that row carries as a mutable
    // column), because `relation.src_key` is a `node_identity` FK.
    'IMPL Point/op1 -> Point/p1 idx=0',
    'IMPL Point/mid -> Point/op1 idx=0',
    'IMPL Point/op1 -> Subject/s1 idx=1',
    // The Event input (`eventId` only, `event.id` NULL) resolves on `node_key`:
    // the row that was missing before the fix, for the shape every producer emits.
    'IMPL Point/op1 -> Event/ev1 idx=2',
    'INPUT Point/p1 -> Point/op1 idx=0',
    'INPUT Point/op1 -> Point/mid idx=0',
    'INPUT Subject/s1 -> Point/op1 idx=1',
    'INPUT Event/ev1 -> Point/op1 idx=2',
    'mitigated_by Point/op1 -> Point/mid idx=0',
  ].sort();
  if (JSON.stringify(got) !== JSON.stringify(want)) {
    throw new Error(`the operator topology is\n  ${got.join('\n  ')}\n`
      + `expected\n  ${want.join('\n  ')}`);
  }
  // Idempotent: `DO NOTHING` on the relation's UNIQUE identity, replayed twice.
  await applySegment();
  const second = await readEdges();
  if (second.rows.length !== 9) {
    throw new Error(`a second replay produced ${second.rows.length} relation rows `
      + '(expected 9) — the operator relation insert is not idempotent');
  }
  unlinkSync(segment);
  console.log('✓ #9553: the operator topology lands (IMPL/INPUT/mitigated_by over a '
    + 'Point, a Subject AND an Event endpoint), and re-replays idempotently');
} catch (e) {
  console.error(`✗ #9553 R5/OPERATOR FAILED:\n  ${e.message.split('\n').slice(0, 40).join('\n  ')}`);
  process.exit(1);
}

// ── #9881: a RENAME applies — live and on replay (the keystone leg) ────────
//
// The record refused `EntityMutated op=rename` outright while an Object/Subject
// was keyed by its NAME ("a rename MOVES the canonical key, so it is a key
// migration, not a patch"). The producer (#3590's write surface) journals
// exactly this record on the first `update_entity(id, name=…)`, so the entire
// write half could not land: on a record-armed deployment the durable write
// raised and the caller had to roll back.
//
// What this leg measures, against a REAL database, end to end:
//   1. the rename APPLIES — the name column moves, the key does not;
//   2. TWO incarnations may share the new name (the reason the key is the id:
//      under a name key the second row could not exist, and under a key MOVE it
//      would collide on the primary key);
//   3. replay is IDEMPOTENT and `rebuild == live` for this record — the journal
//      replayed twice leaves the same two rows (Indicator 4).
try {
  const tenant = ['9881-org', '9881-graph'];
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('9881-org', '9881-org', 'org_9881-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('9881-graph', '9881-org', '9881-graph', 'org_9881-org_9881-graph');
  `);
  const segment = join(tmpdir(), `9881-rename-${process.pid}.jsonl`);
  const records = [
    { type: 'ObjectRegistered', ts: '2026-10-24T00:00:01Z', event_id: 'ev-9881-1',
      projection_version: 2, id: 'obj-9881-a', name: 'Acme', objectKind: 'org' },
    // EXACTLY the record `sdk._update_entity` journals for a rename.
    { type: 'EntityMutated', ts: '2026-10-24T00:00:02Z', event_id: 'ev-9881-2',
      projection_version: 2, id: 'obj-9881-a', label: 'Object',
      op: 'rename', state: { name: 'AcmeRenamed' } },
    // A SECOND incarnation that now holds the SAME name — legal only because
    // the key is the id.
    { type: 'ObjectRegistered', ts: '2026-10-24T00:00:03Z', event_id: 'ev-9881-3',
      projection_version: 2, id: 'obj-9881-b', name: 'AcmeRenamed', objectKind: 'org' },
  ];
  writeFileSync(segment, records.map((r) => JSON.stringify(r)).join('\n') + '\n');
  const emitted = JSON.parse(execFileSync(
    'python3',
    ['-c', PROJECTION_PY, join(REPO_ROOT, 'tortoise', 'record_projection.py'),
     segment, ...tenant],
    { encoding: 'utf8' },
  ));
  // The fix's own shape, before any SQL runs: the rename emits an UPDATE, and it
  // emits no refusal and no key move.
  const renameStmt = emitted.plan.find((x) => x.sql.startsWith('UPDATE public.object'));
  if (!renameStmt) {
    throw new Error('the projection emitted NO `UPDATE public.object` for the '
      + 'rename — `refused_ops` still refuses `EntityMutated op=rename`, which is '
      + 'the refusal the whole write half of #3590 is blocked on (#9881)');
  }
  if (/SET[^W]*node_key/.test(renameStmt.sql)) {
    throw new Error(`the rename statement MOVES the key: ${renameStmt.sql} — a `
      + 'key move is the schema redesign #9881 replaces with the id key');
  }
  const applySegment = async () => {
    await db.exec('BEGIN');
    for (const statement of emitted.plan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  const readObjects = async () => db.query(
    `SELECT node_key, id, name FROM public.object
      WHERE org_id = $1 AND graph_id = $2 ORDER BY node_key`, tenant);
  await applySegment();
  const first = await readObjects();
  if (first.rows.length !== 2) {
    throw new Error(`expected 2 Object rows, got ${JSON.stringify(first.rows)}`);
  }
  const byKey = Object.fromEntries(first.rows.map((r) => [r.node_key, r]));
  if (byKey['obj-9881-a']?.name !== 'AcmeRenamed') {
    throw new Error(`the renamed Object did not move its name: ${JSON.stringify(byKey['obj-9881-a'])}`);
  }
  if (byKey['obj-9881-a']?.id !== 'obj-9881-a') {
    throw new Error(`the renamed Object's id column moved: ${JSON.stringify(byKey['obj-9881-a'])}`);
  }
  if (byKey['obj-9881-b']?.name !== 'AcmeRenamed') {
    throw new Error(`the second incarnation lost its name: ${JSON.stringify(byKey['obj-9881-b'])}`);
  }
  const identities = await db.query(
    `SELECT node_key FROM public.node_identity
      WHERE org_id = $1 AND graph_id = $2 AND node_label = 'Object'
      ORDER BY node_key`, tenant);
  if (JSON.stringify(identities.rows.map((r) => r.node_key))
      !== JSON.stringify(['obj-9881-a', 'obj-9881-b'])) {
    throw new Error(`the Object identity rows are ${JSON.stringify(identities.rows)} — `
      + 'a rename that re-keyed the row would have left the OLD name behind here');
  }
  // INDICATOR 4 — `rebuild == live`: replaying the same journal onto the same
  // record is a no-op, so the rows above ARE the rebuild's output.
  await applySegment();
  const second = await readObjects();
  if (JSON.stringify(second.rows) !== JSON.stringify(first.rows)) {
    throw new Error('a second replay changed the Object rows: '
      + `${JSON.stringify(first.rows)} then ${JSON.stringify(second.rows)}`);
  }
  unlinkSync(segment);

  console.log('✓ #9881: an `EntityMutated op=rename` APPLIES (name moves, key does '
    + 'not), two same-name incarnations coexist, and the replay is idempotent');
  console.log('✓ #9881: the RE-KEY moves a pre-move Object/Subject onto its id, its '
    + 'relation endpoint follows, and the abandoned name identity is gone');
} catch (e) {
  console.error(`✗ #9881 RENAME FAILED:\n  ${e.message.split('\n').slice(0, 20).join('\n  ')}`);
  process.exit(1);
}

// ── #9972 + #9973: a supersede's STRUCTURAL repoint is a MOVE ───────────────
//
// `DirectEdgeRepoint` carries two shapes. The 2a DIRECT shape names ids and means
// "re-create this edge at the successor"; the 2b STRUCTURAL shape names the
// target by its REPLAY KEY (a `name` for aboutSubject/Object/Event/Point, a `url`
// for aboutDocument/extractedFrom) and means "MOVE this edge from the superseded
// point to the successor". The record applied one rule to both — an upsert at the
// descriptor's own `src`, resolving the target against the label's KEY column —
// so (#9972) the insert matched `object.id = 'Acme Corp'` and landed ZERO rows in
// silence, and (#9973) nothing was ever deleted, which left the edge on the
// superseded point. Both are measured here against a REAL database, because both
// are row-count facts: the plan-text assertions live in
// `tests/test_record_projection.py`.
//
// The journal order is the PRODUCER's (`sdk.supersede_point`: the
// `PointSuperseded` patch at sdk.py:16253, the 2b descriptors at sdk.py:16657),
// not an invented one — the move reads `superseded_by`, which that patch writes.
try {
  const modulePath = join(REPO_ROOT, 'tortoise', 'record_projection.py');
  const run = async (slug, records) => {
    const tenant = [`${slug}-org`, `${slug}-graph`];
    await db.exec(`
      INSERT INTO public.organizations (id, name, graph_name)
        VALUES ('${tenant[0]}', '${tenant[0]}', 'org_${tenant[0]}');
      INSERT INTO public.graphs (id, org_id, name, namespace)
        VALUES ('${tenant[1]}', '${tenant[0]}', '${tenant[1]}', 'org_${tenant[0]}_${tenant[1]}');
    `);
    const segment = join(tmpdir(), `${slug}-${process.pid}.jsonl`);
    writeFileSync(segment, records.map((r) => JSON.stringify(r)).join('\n') + '\n');
    const emitted = JSON.parse(execFileSync(
      'python3', ['-c', PROJECTION_PY, modulePath, segment, ...tenant],
      { encoding: 'utf8' },
    ));
    const apply = async () => {
      await db.exec('BEGIN');
      for (const statement of emitted.plan) {
        await db.query(statement.sql, statement.params);
      }
      await db.exec('COMMIT');
    };
    await apply();
    const rows = await db.query(
      `SELECT rel_type, src_label, src_key, tgt_label, tgt_key
         FROM public.relation WHERE org_id = $1 AND graph_id = $2
        ORDER BY rel_type, src_key, tgt_key`, tenant);
    await apply();   // IDEMPOTENCE: a re-replay must not change the rows
    const again = await db.query(
      `SELECT rel_type, src_label, src_key, tgt_label, tgt_key
         FROM public.relation WHERE org_id = $1 AND graph_id = $2
        ORDER BY rel_type, src_key, tgt_key`, tenant);
    unlinkSync(segment);
    if (JSON.stringify(rows.rows) !== JSON.stringify(again.rows)) {
      throw new Error(`${slug}: a second replay CHANGED the relation rows: `
        + `${JSON.stringify(rows.rows)} then ${JSON.stringify(again.rows)}`);
    }
    return rows.rows;
  };
  // The LIVE order: entity registrations, the two Point snapshots, the link
  // (an edge whose endpoint row does not exist yet legitimately lands nothing —
  // the fold's own `absent` verdict), the supersede patch, then the descriptor.
  const supersedeRecords = (oldId, newId, targetKey,
                            { preamble = [], link, edgeType = 'aboutObject',
                              targetLabel = 'Object', descriptorAttrs = {} } = {}) => [
    ...preamble,
    { type: 'PointAdded', ts: '2026-10-25T00:00:01Z', id: oldId,
      point: { id: oldId, content: 'the claim', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:00:02Z', id: newId,
      point: { id: newId, content: 'the restatement', status: 'live' } },
    link,
    // The producer's order: the supersede patch, THEN the descriptor.
    { type: 'PointSuperseded', ts: '2026-10-25T00:00:03Z', id: oldId,
      new_id: newId, valid_from: '2026-10-25T00:00:03Z',
      valid_to: '2026-10-25T00:00:04Z', expired_at: '2026-10-25T00:00:04Z' },
    { type: 'DirectEdgeRepoint', ts: '2026-10-25T00:00:04Z',
      id: `${oldId}->${newId}:${edgeType}:${targetKey}`,
      src: oldId, tgt: targetKey, target_label: targetLabel,
      edge_type: edgeType, ...descriptorAttrs },
  ];
  const acme = {
    type: 'ObjectRegistered', ts: '2026-10-25T00:00:00Z', id: 'obj-9972-acme',
    name: 'Acme Corp', objectKind: 'org',
  };
  const linked = {
    type: 'EntityLinked', ts: '2026-10-25T00:00:01Z', id: 'p1',
    source_label: 'Point', source_id: 'p1', target_label: 'Object',
    target_id: 'obj-9972-acme', edge_type: 'aboutObject', confidence: 0.9,
  };

  // (1) #9972 + #9973 — the row MOVES: one row, at the SUCCESSOR, filed by the
  //     Object's key (`obj-9972-acme`), never by the name the descriptor carries.
  const moved = await run('9972-move',
    supersedeRecords('p1', 'p2', 'Acme Corp',
      { preamble: [acme], link: { ...linked, source_id: 'p1', id: 'p1' } }));
  if (moved.length !== 1) {
    throw new Error('#9972/#9973: expected exactly ONE aboutObject row after the '
      + `supersede, got ${JSON.stringify(moved)} — 0 rows is the silent drop `
      + '(the target resolved against a column that can never hold the name); '
      + '2 rows is a resurrection at the superseded point');
  }
  if (moved[0].src_key !== 'p2') {
    throw new Error('#9973: the edge is filed at '
      + `src_key=${JSON.stringify(moved[0].src_key)} — the superseded point. The `
      + 'graph moved it to p2, so a record-sourced rebuild resurrects it at p1');
  }
  if (moved[0].tgt_key !== 'obj-9972-acme') {
    throw new Error('#9972: the edge is filed at tgt_key='
      + `${JSON.stringify(moved[0].tgt_key)} — the descriptor's NAME, not the `
      + 'Object row it resolves to');
  }

  // (1b) #15116 — THE POSITION AXIS, executed rather than grepped. The `moved`
  //      gate reads TWO axes, and this is the only journal shape where the
  //      position one decides: a `superseded_by` link carried WITHOUT the
  //      `PointSuperseded` patch, so the anchor's `status` is still `live`.
  //      Every PRODUCER journal patches `status='superseded'` + `outdated=true`
  //      before its descriptors (`record_projection.py` `PointSuperseded`), so
  //      there the lifecycle arm already answers and these arms cannot change a
  //      verdict — this case is what keeps them from rotting into decoration,
  //      and what would red if the arms were removed.
  const closedRecords = (closedFlag) => [
    { ...acme, ts: '2026-10-25T00:03:00Z', id: 'obj-9972-closed' },
    { type: 'PointAdded', ts: '2026-10-25T00:03:01Z', id: 'p1',
      point: { id: 'p1', content: 'the claim', status: 'live',
               superseded_by: 'p2', isClosed: closedFlag } },
    { type: 'PointAdded', ts: '2026-10-25T00:03:02Z', id: 'p2',
      point: { id: 'p2', content: 'the restatement', status: 'live' } },
    { type: 'EntityLinked', ts: '2026-10-25T00:03:03Z', id: 'p1',
      source_label: 'Point', source_id: 'p1', target_label: 'Object',
      target_id: 'obj-9972-closed', edge_type: 'aboutObject' },
    { type: 'DirectEdgeRepoint', ts: '2026-10-25T00:03:04Z',
      id: 'p1->p2:aboutObject:Acme Corp', src: 'p1', tgt: 'Acme Corp',
      target_label: 'Object', edge_type: 'aboutObject' },
  ];
  const closedMoved = await run('9972-closed', closedRecords(true));
  if (closedMoved.length !== 1 || closedMoved[0].src_key !== 'p2') {
    throw new Error('#15116: a src closed on the POSITION axis (`isClosed: true`, '
      + 'status still live) must move its edge to the successor — the graph\'s '
      + 'gate ends it, so the record must too. rows = '
      + JSON.stringify(closedMoved)
      + ' (0 rows moved = the arm is inert; 1 row at p1 = the record kept what '
      + 'the graph deleted)');
  }
  // …and the twin: `isClosed: false` is a LIVE point, so nothing moves. This is
  // the row-loss direction the JSONB comparison protects — a truthiness or
  // presence test reads `false` as ENDED and re-parents the row.
  const openStayed = await run('9972-closed-false', closedRecords(false));
  if (openStayed.length !== 1 || openStayed[0].src_key !== 'p1') {
    throw new Error('#15116: `isClosed: false` is a LIVE point — the edge must '
      + 'STAY at the superseded-but-open point, never move to the successor. '
      + `rows = ${JSON.stringify(openStayed)}`);
  }
  console.log('✓ #15116: a point closed on the POSITION axis (`isClosed: true`, '
    + 'status still live) MOVES its edge to the successor, and `isClosed: false` '
    + 'is a LIVE point whose edge STAYS — the two directions the JSONB arm and its '
    + '`false` default exist for, executed against a real database');

  // (2) A 3-LINK chain: A -> B -> C with a descriptor per hop resolves to the
  //     FINAL successor and to no intermediate point (the record's `_final`).
  const chainRecords = [
    { type: 'ObjectRegistered', ts: '2026-10-25T00:01:00Z', id: 'obj-9973-acme',
      name: 'Acme Corp', objectKind: 'org' },
    { type: 'PointAdded', ts: '2026-10-25T00:01:01Z', id: 'c1',
      point: { id: 'c1', content: 'A', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:01:02Z', id: 'c2',
      point: { id: 'c2', content: 'B', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:01:03Z', id: 'c3',
      point: { id: 'c3', content: 'C', status: 'live' } },
    { type: 'EntityLinked', ts: '2026-10-25T00:01:04Z', id: 'c1',
      source_label: 'Point', source_id: 'c1', target_label: 'Object',
      target_id: 'obj-9973-acme', edge_type: 'aboutObject' },
  ];
  for (const [oldId, newId] of [['c1', 'c2'], ['c2', 'c3']]) {
    chainRecords.push(
      { type: 'PointSuperseded', ts: '2026-10-25T00:01:05Z', id: oldId,
        new_id: newId, valid_from: '2026-10-25T00:01:05Z',
        valid_to: '2026-10-25T00:01:06Z', expired_at: '2026-10-25T00:01:06Z' },
      { type: 'DirectEdgeRepoint', ts: '2026-10-25T00:01:06Z',
        id: `${oldId}->${newId}:aboutObject:Acme Corp`,
        src: oldId, tgt: 'Acme Corp', target_label: 'Object',
        edge_type: 'aboutObject' });
  }
  const chained = await run('9973-chain', chainRecords);
  if (chained.length !== 1 || chained[0].src_key !== 'c3') {
    throw new Error('#9973: a supersede chain must leave the edge on the FINAL '
      + `successor and on no intermediate point; rows = ${JSON.stringify(chained)}`);
  }

  // (3) #5509 — a name held by TWO carriers has no target: the record lands NO
  //     row (the graph refuses the descriptor too), and it never picks one.
  const twins = [
    { type: 'ObjectRegistered', ts: '2026-10-25T00:02:00Z', id: 'obj-amb-1',
      name: 'Twin', objectKind: 'org' },
    { type: 'ObjectRegistered', ts: '2026-10-25T00:02:00Z', id: 'obj-amb-2',
      name: 'Twin', objectKind: 'org' },
  ];
  const ambiguous = await run('9972-ambiguous',
    supersedeRecords('p1', 'p2', 'Twin', {
      preamble: twins,
      link: { type: 'EntityLinked', ts: '2026-10-25T00:02:02Z', id: 'p1',
        source_label: 'Point', source_id: 'p1', target_label: 'Object',
        target_id: 'obj-amb-1', edge_type: 'aboutObject' },
    }));
  // The graph's `_refuse_ambiguous_target` skips the WHOLE descriptor (the
  // delete-leg runs only after a target resolved), so the row legitimately STAYS
  // at the superseded point: nobody is moved anywhere, and nothing is filed
  // against an arbitrary carrier.
  if (ambiguous.length !== 1 || ambiguous[0].src_key !== 'p1'
      || ambiguous[0].tgt_key !== 'obj-amb-1') {
    throw new Error('#5509: a NAME held by two carriers must leave the ONE row '
      + 'untouched at the superseded point — rows = '
      + `${JSON.stringify(ambiguous)}. [] means the delete-leg ran and dropped an `
      + 'edge the graph keeps; a row elsewhere means the record guessed a holder '
      + 'where the graph refuses the descriptor');
  }

  // (4) `aboutDocument` is RESOLVE-ONLY and DOCUMENT-ONLY: a provenance
  //     `:Source` (no `document_kind`) is not the kind the fold accepts, so the
  //     descriptor lands nothing rather than mis-pointing the edge onto it.
  const provenance = [
    { type: 'SourceCreated', ts: '2026-10-25T00:03:00Z', id: 'src-prov',
      url: 'https://example.test/raw', sourceKind: 'web' },
  ];
  const provRecords = supersedeRecords('p1', 'p2', 'https://example.test/raw', {
    preamble: provenance,
    edgeType: 'aboutDocument',
    targetLabel: 'Source',
    link: { type: 'EntityLinked', ts: '2026-10-25T00:03:02Z', id: 'p1',
      source_label: 'Point', source_id: 'p1', target_label: 'Source',
      target_id: 'src-prov', edge_type: 'aboutDocument' },
  });
  const documents = await run('9972-document', provRecords);
  // The descriptor resolves NOTHING on this target (the fold's kind test is
  // load-bearing on the descriptor route), so the edge is not moved — and, as in
  // the ambiguous case, the graph skips the delete-leg with it. The EntityLinked
  // row at p1 is the PRECONDITION, not the move; what must be absent is any row
  // at the successor.
  // ⛔ #15702 slice 2 — a `:Source` endpoint is filed by its `id`
  // (`public.source.node_key = id`), so the precondition row names `src-prov`,
  // the id `SourceCreated` carried. BEFORE the slice that column == the url, so
  // this assertion read `https://example.test/raw`; the property it guards
  // (nothing MOVED) is unchanged, which is why it is a `tgt_key` value and not a
  // row count.
  if (documents.length !== 1 || documents[0].src_key !== 'p1'
      || documents[0].tgt_key !== 'src-prov') {
    throw new Error('aboutDocument resolved onto a PROVENANCE Source (no '
      + `document_kind): rows = ${JSON.stringify(documents)} — neither an empty `
      + 'set (the delete-leg ran on a row the graph keeps) nor a row at the '
      + 'successor is acceptable: the fold\'s kind test is load-bearing on the '
      + 'descriptor route and the record must not be looser than the fold');
  }

  // (5) NO SUPERSEDE ⇒ NO MOVE. A descriptor whose `src` never got a supersede
  //     patch has no successor, and the graph's `_final(src) == src` /
  //     `_src_is_terminal` gate makes the whole descriptor a no-op. Measured
  //     because the ALTERNATIVE was shipped once: a target-only "fix" that
  //     always upserted erased the row's `confidence` (the conflict path writes
  //     `EXCLUDED.confidence` = NULL) while moving nothing. A move that has not
  //     happened must leave the existing row BYTE-IDENTICAL.
  const noSupersede = await run('9972-no-supersede', [
    acme,
    { type: 'PointAdded', ts: '2026-10-25T00:04:01Z', id: 'p1',
      point: { id: 'p1', content: 'the claim', status: 'live' } },
    { type: 'EntityLinked', ts: '2026-10-25T00:04:02Z', id: 'p1',
      source_label: 'Point', source_id: 'p1', target_label: 'Object',
      target_id: 'obj-9972-acme', edge_type: 'aboutObject', confidence: 0.9 },
    { type: 'DirectEdgeRepoint', ts: '2026-10-25T00:04:03Z',
      id: 'p1->p2:aboutObject:Acme Corp', src: 'p1', tgt: 'Acme Corp',
      target_label: 'Object', edge_type: 'aboutObject' },
  ]);
  const kept = await db.query(
    `SELECT src_key, tgt_key, confidence FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'aboutObject'`,
    ['9972-no-supersede-org', '9972-no-supersede-graph']);
  if (noSupersede.length !== 1 || noSupersede[0].src_key !== 'p1') {
    throw new Error('a descriptor with NO supersede must not move anything: '
      + `${JSON.stringify(noSupersede)} — the graph gates the whole descriptor on `
      + '`_final(src) != src` and `_src_is_terminal`, so the record must too');
  }
  if (String(kept.rows[0].confidence) !== '0.9') {
    throw new Error('the un-moved row lost its `confidence` ('
      + `${JSON.stringify(kept.rows[0])}) — a delete-then-reinsert on a row that `
      + 'did not move is the churn the gate exists to prevent');
  }

  // (6) A CYCLIC chain (x→y, y→z, z→y — path-guarded) moves ONE HOP, to the
  //     DIRECT successor live named (`y`), and stops. That is live's own result:
  //     `supersede_point(x, y)` moves x's edge to `y`, and the later hops move
  //     an edge that no descriptor in THIS journal describes. It is also what
  //     the graph's replay produces (`succ[x] = y`), so the two routes agree —
  //     the pre-`#10139` record resolved the walk to "no terminal row" and left
  //     the row at `x`, which DIVERGED from the graph's `y`.
  //     ⚠️ The gate still carries a DESTINATION conjunct (`depth = 2` exists):
  //     "src is terminal" and "src HAS a successor" are both true here, and a
  //     DELETE gated on those two alone would run while the INSERT's `dest`
  //     subquery yielded no row when the successor's `point` row is absent —
  //     the row then vanished with no error on `record_write_failures`.
  const cycle = await run('9972-cycle', [
    { type: 'ObjectRegistered', ts: '2026-10-25T00:05:00Z', id: 'obj-cyc',
      name: 'Cycle Target', objectKind: 'org' },
    { type: 'PointAdded', ts: '2026-10-25T00:05:01Z', id: 'x',
      point: { id: 'x', content: 'X', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:05:02Z', id: 'y',
      point: { id: 'y', content: 'Y', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:05:03Z', id: 'z',
      point: { id: 'z', content: 'Z', status: 'live' } },
    { type: 'EntityLinked', ts: '2026-10-25T00:05:04Z', id: 'x',
      source_label: 'Point', source_id: 'x', target_label: 'Object',
      target_id: 'obj-cyc', edge_type: 'aboutObject', confidence: 0.7 },
    { type: 'PointSuperseded', ts: '2026-10-25T00:05:05Z', id: 'x',
      new_id: 'y', valid_from: '2026-10-25T00:05:05Z',
      valid_to: '2026-10-25T00:05:06Z', expired_at: '2026-10-25T00:05:06Z' },
    { type: 'PointSuperseded', ts: '2026-10-25T00:05:06Z', id: 'y',
      new_id: 'z', valid_from: '2026-10-25T00:05:06Z',
      valid_to: '2026-10-25T00:05:07Z', expired_at: '2026-10-25T00:05:07Z' },
    { type: 'PointSuperseded', ts: '2026-10-25T00:05:07Z', id: 'z',
      new_id: 'y', valid_from: '2026-10-25T00:05:07Z',
      valid_to: '2026-10-25T00:05:08Z', expired_at: '2026-10-25T00:05:08Z' },
    { type: 'DirectEdgeRepoint', ts: '2026-10-25T00:05:08Z',
      id: 'x->y:aboutObject:Cycle Target', src: 'x', tgt: 'Cycle Target',
      target_label: 'Object', edge_type: 'aboutObject' },
  ]);
  if (cycle.length !== 1 || cycle[0].src_key !== 'y') {
    throw new Error('a CYCLIC supersede chain must move the row ONE HOP, to the '
      + `DIRECT successor (y) — rows = ${JSON.stringify(cycle)}. Keeping it at `
      + 'x diverges from the graph (succ[x] = y) and from live, where '
      + '`supersede_point(x, y)` moved the edge to y; [] is the delete-without-'
      + 'insert the destination conjunct prevents');
  }

  // (7) `aboutPoint` — the target is a POINT named through `props ->> 'name'`,
  //     because `public.point` has no `name` COLUMN while the graph addresses a
  //     Point PROPERTY (`MATCH (x:Point {name:$key})`). Cases 1-6 all take the
  //     `aboutObject` default, so without this one the JSON path never reaches
  //     Postgres — and the operator precedence it depends on
  //     (`t.props ->> 'name' = $n`, never `t.props ->> ('name' = $n)`) is
  //     unchecked by the pytest leg, which only substring-matches the SQL.
  const targetPoint = {
    type: 'PointAdded', ts: '2026-10-25T00:06:01Z', id: 'tp-9972',
    point: { id: 'tp-9972', content: 'the target', status: 'live',
             name: 'Target Point' },
  };
  const pointMoved = await run('9972-about-point',
    supersedeRecords('p1', 'p2', 'Target Point', {
      preamble: [targetPoint],
      edgeType: 'aboutPoint',
      targetLabel: 'Point',
      link: { type: 'EntityLinked', ts: '2026-10-25T00:06:02Z', id: 'p1',
        source_label: 'Point', source_id: 'p1', target_label: 'Point',
        target_id: 'tp-9972', edge_type: 'aboutPoint' },
    }));
  if (pointMoved.length !== 1 || pointMoved[0].src_key !== 'p2'
      || pointMoved[0].tgt_key !== 'tp-9972') {
    throw new Error('aboutPoint: the descriptor names the target by its PROPS '
      + `name and the move must resolve it to the point KEY; rows = `
      + `${JSON.stringify(pointMoved)}. 0 rows is the #9972 failure mode on `
      + 'this arm — the name was compared against a column that cannot hold it');
  }

  // (8) `aboutSubject` — `name` IS a primary column on this table, so this is
  //     the `t.name = %s` branch against Postgres. It also pins that the row is
  //     filed by the Subject's STABLE id (#9881), never by the mutable name.
  const subjectMoved = await run('9972-about-subject',
    supersedeRecords('p1', 'p2', 'Alice', {
      preamble: [{ type: 'SubjectAdded', ts: '2026-10-25T00:07:01Z',
        id: 'sub-9972', name: 'Alice', subjectKind: 'person' }],
      edgeType: 'aboutSubject',
      targetLabel: 'Subject',
      link: { type: 'EntityLinked', ts: '2026-10-25T00:07:02Z', id: 'p1',
        source_label: 'Point', source_id: 'p1', target_label: 'Subject',
        target_id: 'sub-9972', edge_type: 'aboutSubject' },
    }));
  if (subjectMoved.length !== 1 || subjectMoved[0].src_key !== 'p2'
      || subjectMoved[0].tgt_key !== 'sub-9972') {
    throw new Error('aboutSubject: rows = ' + JSON.stringify(subjectMoved)
      + ' — the descriptor names the Subject by `name`; the move must file the '
      + 'row by its stable id, not by the name it was resolved through');
  }

  // (9) `extractedFrom` — the SIX-bind arm, and the only case that executes it
  //     against Postgres at all. The name-keyed arms bind 3 params (`org`,
  //     `graph`, `key`); this one goes through `_endpoint_resolution`
  //     (match · prefer · ORDER BY) and binds 6, so a call-shape mistake in this
  //     branch is a different class from the other four and no other case can
  //     see it. The descriptor here names a URL VARIANT (`HTTPS://…/`, wrong
  //     case, trailing slash) while the registered Source carries the CANONICAL
  //     url, so the case pins the arm's actual semantics: resolve through the
  //     canonical triple, then file the row by the canonical key — never by the
  //     spelling the descriptor happened to carry.
  const canonicalUrl = 'https://example.test/doc/a';
  const variantUrl = 'HTTPS://Example.test/doc/a/';
  const extracted = await run('9972-extracted-from',
    supersedeRecords('p1', 'p2', variantUrl, {
      preamble: [{ type: 'SourceCreated', ts: '2026-10-25T00:08:01Z',
        id: canonicalUrl, url: canonicalUrl, sourceKind: 'web' }],
      edgeType: 'extractedFrom',
      targetLabel: 'Source',
      link: { type: 'EntityLinked', ts: '2026-10-25T00:08:02Z', id: 'p1',
        source_label: 'Point', source_id: 'p1', target_label: 'Source',
        target_id: canonicalUrl, edge_type: 'extractedFrom' },
    }));
  if (extracted.length !== 1 || extracted[0].src_key !== 'p2'
      || extracted[0].tgt_key !== canonicalUrl) {
    throw new Error('extractedFrom: rows = ' + JSON.stringify(extracted)
      + ' — the six-bind canonical-triple arm must resolve the URL VARIANT to '
      + 'the registered Source and file the row by the CANONICAL key; 0 rows is '
      + 'the arm resolving by the raw spelling only, and a tgt_key holding the '
      + 'variant is the record holding an identity the fold does not');
  }

  // (9b) #18001 — every declared structural predicate is transferred, not
  //      only the original about*/extractedFrom subset. Each id-addressed rel
  //      rides the same MOVE plan as `aboutAction`/`wasDerivedFrom`, so one
  //      Object target exercises the new descriptors against Postgres.
  const movedRels = [
    'aboutObject', 'aboutSource', 'references', 'consideredIn', 'selectedIn',
    'dependsOn', 'hasPart', 'ownedBy', 'managedBy', 'authoredBy', 'access',
    'realises', 'serves', 'performs', 'produces', 'memberOf', 'participatesIn',
    'holdsRole', 'reportsTo', 'wasDerivedFrom', 'aboutAction',
  ];
  const expandedPrefix = [
    { type: 'PointAdded', ts: '2026-10-25T00:09:01Z', id: 'p1',
      point: { id: 'p1', content: 'old claim', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:09:02Z', id: 'p2',
      point: { id: 'p2', content: 'new claim', status: 'live' } },
    { type: 'ObjectRegistered', ts: '2026-10-25T00:09:03Z', id: 'obj-18001',
      name: 'Work', objectKind: 'other' },
    ...movedRels.map((rel) => ({
      type: 'EntityLinked',
      ts: '2026-10-25T00:09:04Z',
      id: `p1->obj-18001:${rel}`,
      src: 'p1', tgt: 'obj-18001',
      source_label: 'Point', source_id: 'p1', target_label: 'Object',
      target_id: 'obj-18001', edge_type: rel,
    })),
    { type: 'DirectEdgeCreated', ts: '2026-10-25T00:09:04Z',
      id: 'obj-18001->p1:tests', src: 'obj-18001', tgt: 'p1',
      source_label: 'Object', target_label: 'Point', edge_type: 'tests' },
  ];
  const expectedTest = {
    rel_type: 'tests', src_label: 'Object', src_key: 'obj-18001',
    tgt_label: 'Point', tgt_key: 'p1',
  };
  const beforeSupersede = await run('18001-expanded-prefix', expandedPrefix);
  deepStrictEqual(beforeSupersede.filter((row) => row.rel_type === 'tests'),
    [expectedTest], '#18001: the tests fixture must exist before supersede');

  const expandedMoved = await run('18001-expanded-transfer', [
    ...expandedPrefix,
    { type: 'PointSuperseded', ts: '2026-10-25T00:09:05Z', id: 'p1',
      new_id: 'p2', valid_from: '2026-10-25T00:09:05Z',
      valid_to: '2026-10-25T00:09:06Z', expired_at: '2026-10-25T00:09:06Z' },
    ...movedRels.map((rel) => ({
      type: 'DirectEdgeRepoint', ts: '2026-10-25T00:09:06Z',
      id: `p1->p2:${rel}:obj-18001`,
      src: 'p1', tgt: 'obj-18001', target_label: 'Object', edge_type: rel,
    })),
  ]);
  const expandedNew = expandedMoved.filter((row) => row.src_key === 'p2');
  const expandedOld = expandedMoved.filter((row) => row.src_key === 'p1');
  const movedTypes = expandedNew.map((row) => row.rel_type).sort();
  deepStrictEqual(movedTypes, [...movedRels].sort(),
    '#18001: the successor must receive the transferred predicates');
  deepStrictEqual(expandedOld, [], '#18001: transferred rows must leave the old point');
  deepStrictEqual(expandedMoved.filter((row) => row.rel_type === 'tests'),
    [expectedTest], '#18001: the tests edge must stay attached to the old point');

  // (10) #10303 (#10139, review P1) — the descriptor CARRIES the retired edge's
  //      attributes (`sdk.supersede_point` emits them FLAT) and the record must
  //      re-apply them, or ONE journal rebuilds into two different stores: the
  //      graph's pass-2b replay restores `confidence` (`ON CREATE SET nr +=
  //      $attrs`) and the record dropped it. ⚠️ The five names are COLUMNS of
  //      `public.relation`, so this asserts the COLUMNS — not the `props` tail,
  //      where a reader would otherwise look for the carry and find `{}`.
  const carried = await run('10139-carry',
    supersedeRecords('p1', 'p2', 'Acme Corp', {
      preamble: [acme],
      link: { ...linked, confidence: 0.83, batch_id: 'b-10139' },
      descriptorAttrs: { confidence: 0.83, batch_id: 'b-10139' },
    }));
  const carriedRow = (await db.query(
    `SELECT src_key, confidence, batch_id, props::text AS props
       FROM public.relation
      WHERE org_id = '10139-carry-org' AND graph_id = '10139-carry-graph'
        AND rel_type = 'aboutObject'`)).rows;
  if (carried.length !== 1 || carriedRow.length !== 1
      || carriedRow[0].src_key !== 'p2') {
    throw new Error('#10303: the carried move must land exactly ONE row at the '
      + `successor; rows = ${JSON.stringify(carried)} / `
      + JSON.stringify(carriedRow));
  }
  if (Number(carriedRow[0].confidence) !== 0.83
      || carriedRow[0].batch_id !== 'b-10139') {
    throw new Error('#10303: the moved row dropped the descriptor\'s attributes '
      + `(${JSON.stringify(carriedRow[0])}) — the graph restores them from the `
      + 'same descriptor, so this row is where the two rebuild routes diverge');
  }
  if (carriedRow[0].props !== '{}') {
    throw new Error('#10303: the carried names have COLUMNS, so the props tail '
      + `must stay empty; props = ${carriedRow[0].props}`);
  }

  // (11) #10303 PRECEDENCE — the successor already holds its OWN row on the same
  //      target with its own `confidence` (the COMMON restatement case: the same
  //      subject bound by both points). `ON CONFLICT … DO NOTHING` is the
  //      record's `ON CREATE SET`: the existing row is left BYTE-IDENTICAL, so
  //      0.91 survives the retired point's 0.42. An unconditional update here is
  //      the measured 0.91 -> 0.42 destruction the live leg's review P1 fixed.
  const precAcme = {
    type: 'ObjectRegistered', ts: '2026-10-25T00:09:00Z',
    id: 'obj-10303-prec', name: 'Precedence Corp', objectKind: 'org',
  };
  const precedence = await run('10139-precedence', [
    precAcme,
    { type: 'PointAdded', ts: '2026-10-25T00:09:01Z', id: 'prec-old',
      point: { id: 'prec-old', content: 'the claim', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:09:02Z', id: 'prec-new',
      point: { id: 'prec-new', content: 'the restatement', status: 'live' } },
    { type: 'EntityLinked', ts: '2026-10-25T00:09:03Z', id: 'prec-old',
      source_label: 'Point', source_id: 'prec-old', target_label: 'Object',
      target_id: 'obj-10303-prec', edge_type: 'aboutObject',
      confidence: 0.42 },
    // The successor's OWN binding — its value is the authoritative one.
    { type: 'EntityLinked', ts: '2026-10-25T00:09:04Z', id: 'prec-new',
      source_label: 'Point', source_id: 'prec-new', target_label: 'Object',
      target_id: 'obj-10303-prec', edge_type: 'aboutObject',
      confidence: 0.91 },
    { type: 'PointSuperseded', ts: '2026-10-25T00:09:05Z', id: 'prec-old',
      new_id: 'prec-new', valid_from: '2026-10-25T00:09:05Z',
      valid_to: '2026-10-25T00:09:06Z', expired_at: '2026-10-25T00:09:06Z' },
    { type: 'DirectEdgeRepoint', ts: '2026-10-25T00:09:06Z',
      id: 'prec-old->prec-new:aboutObject:Precedence Corp',
      src: 'prec-old', tgt: 'Precedence Corp', target_label: 'Object',
      edge_type: 'aboutObject', confidence: 0.42 },
  ]);
  const precRow = (await db.query(
    `SELECT src_key, confidence FROM public.relation
      WHERE org_id = '10139-precedence-org'
        AND graph_id = '10139-precedence-graph'
        AND rel_type = 'aboutObject'`)).rows;
  if (precedence.length !== 1 || precRow.length !== 1
      || precRow[0].src_key !== 'prec-new') {
    throw new Error('#10303 precedence: the row must end up ONCE, at the '
      + `successor; rows = ${JSON.stringify(precedence)} / `
      + JSON.stringify(precRow));
  }
  if (Number(precRow[0].confidence) !== 0.91) {
    throw new Error('#10303 precedence: the successor\'s own `confidence` was '
      + `overwritten (${JSON.stringify(precRow[0])}) — DO NOTHING must leave an `
      + 'existing row untouched, as the graph\'s ON CREATE SET does');
  }

  // (13) #9836 — the ID-ADDRESSED structural family, executed against Postgres.
  //      `aboutAction`/`wasDerivedFrom` are TRANSFERRED by `supersede_point`'s 2b
  //      leg but are NOT snapshot-derivable, so before #9836 the producer emitted
  //      no descriptor for them: the graph moved the edge live and the record
  //      kept its pre-supersede row, which is a `live != record-rebuild`
  //      divergence on the whole family. The descriptor now addresses its target
  //      by the node's OWN `id` under the label it OBSERVED live, so this case
  //      pins BOTH halves: the row MOVES (DELETE at the superseded point + INSERT
  //      at the successor) and it is filed with the descriptor's label.
  //
  //      ⛔ `wasDerivedFrom` is the case that could not be written any other way:
  //      ONTOLOGY §3.2 declares it Object->Object while its writers type-check
  //      nothing, so its target label is NOT a function of the rel — the label
  //      has to travel on the descriptor. The Point target below is the shape the
  //      class-4 mint actually produces, and a Point's `node_key` IS its id
  //      (`NODE_TABLES`), which is what makes the id-addressed arm's resolution
  //      file the row the graph moved.
  const derivedTarget = {
    type: 'PointAdded', ts: '2026-10-25T00:11:01Z', id: 'tp-9836',
    point: { id: 'tp-9836', content: 'the raw claim', status: 'live' },
  };
  const derived = await run('9836-wasderivedfrom-point',
    supersedeRecords('p1', 'p2', 'tp-9836', {
      preamble: [derivedTarget],
      edgeType: 'wasDerivedFrom',
      targetLabel: 'Point',
      link: { type: 'DirectEdgeCreated', ts: '2026-10-25T00:11:02Z',
        id: 'p1:wasDerivedFrom:tp-9836',
        edge_type: 'wasDerivedFrom', src: 'p1', tgt: 'tp-9836',
        source_label: 'Point', target_label: 'Point' },
    }));
  if (derived.length !== 1 || derived[0].src_key !== 'p2'
      || derived[0].tgt_label !== 'Point'
      || derived[0].tgt_key !== 'tp-9836') {
    throw new Error('#9836 wasDerivedFrom/Point: rows = '
      + JSON.stringify(derived) + ' — the row must MOVE to the successor, filed '
      + 'by the target Point\'s id. [] is the delete-without-insert shape; a '
      + 'src_key of p1 is the plain-upsert shape #10244 retired; a tgt_key that is '
      + 'not tp-9836 is the id-addressed arm resolving by something other than the '
      + 'id the descriptor carried');
  }

  // (14) the SAME mutation for `aboutAction` — a second rel of the family, and
  //      the one whose target has no natural key at all (`Point -> Point`,
  //      ONTOLOGY §3.2). Two rels, one rule: if only (13) ran, a fix that keyed
  //      off `wasDerivedFrom` by name would pass here and leave `aboutAction`
  //      broken.
  const actionTarget = {
    type: 'PointAdded', ts: '2026-10-25T00:12:01Z', id: 'tp-9836-action',
    point: { id: 'tp-9836-action', content: 'the legacy action', status: 'live' },
  };
  const action = await run('9836-aboutaction-point',
    supersedeRecords('p1', 'p2', 'tp-9836-action', {
      preamble: [actionTarget],
      edgeType: 'aboutAction',
      targetLabel: 'Point',
      link: { type: 'DirectEdgeCreated', ts: '2026-10-25T00:12:02Z',
        id: 'p1:aboutAction:tp-9836-action',
        edge_type: 'aboutAction', src: 'p1', tgt: 'tp-9836-action',
        source_label: 'Point', target_label: 'Point' },
    }));
  if (action.length !== 1 || action[0].src_key !== 'p2'
      || action[0].tgt_label !== 'Point'
      || action[0].tgt_key !== 'tp-9836-action') {
    throw new Error('#9836 aboutAction/Point: rows = '
      + JSON.stringify(action) + ' — `aboutAction` is the same MOVE; a rel-keyed '
      + 'fix that only named `wasDerivedFrom` leaves this family split');
  }

  // (15) the label really does come from the DESCRIPTOR: the same rel onto an
  //      OBJECT. `public.object.node_key` is the object's id (#9881), so a
  //      resolver that assumed 'Point' would match nothing and land NO row while
  //      the graph moved the edge — the exact divergence class #9836 is in.
  const derivedObject = {
    type: 'ObjectRegistered', ts: '2026-10-25T00:13:01Z',
    id: 'obj-9836-alpha', name: 'Alpha Artifact', objectKind: 'doc',
  };
  const derivedObj = await run('9836-wasderivedfrom-object',
    supersedeRecords('p1', 'p2', 'obj-9836-alpha', {
      preamble: [derivedObject],
      edgeType: 'wasDerivedFrom',
      targetLabel: 'Object',
      link: { type: 'DirectEdgeCreated', ts: '2026-10-25T00:13:02Z',
        id: 'p1:wasDerivedFrom:obj-9836-alpha',
        edge_type: 'wasDerivedFrom', src: 'p1', tgt: 'obj-9836-alpha',
        source_label: 'Point', target_label: 'Object' },
    }));
  if (derivedObj.length !== 1 || derivedObj[0].src_key !== 'p2'
      || derivedObj[0].tgt_label !== 'Object'
      || derivedObj[0].tgt_key !== 'obj-9836-alpha') {
    throw new Error('#9836 wasDerivedFrom/Object: rows = '
      + JSON.stringify(derivedObj) + ' — the label rides the descriptor, so an '
      + 'Object target must resolve through the object table (node_key = the '
      + 'object id, #9881) and be filed as Object. 0 rows is the arm hardcoding '
      + 'Point; a tgt_key holding the NAME would file an identity the fold does '
      + 'not');
  }

  // (16) #9836 review P1 — a `:Source` target IS ADDRESSED, by its `url`. An
  //      earlier revision of the arm declined this descriptor on the claim that a
  //      Source is "outside the fold's id sweep" and therefore unaddressable —
  //      which conflated `RECORD_ADDRESSABLE_EDGE_LABELS` (what pass-2b's
  //      `DirectEdgeCreated` sweep can probe by `id`) with this family's
  //      vocabulary. A Source IS addressable on the repoint route: `public.source.
  //      node_key` IS its `url` (`chk_source_node_key_is_contract_key`), the same
  //      identity `extractedFrom`/`aboutDocument` resolve by, and the graph's
  //      replay arm matches `(s:Source {url:$url})`. Declining it left the row at
  //      the superseded point while live MOVED the edge — a live ≠ record-rebuild
  //      divergence on a reachable shape (`create_edge` type-checks nothing).
  const srcRecords = supersedeRecords('p1', 'p2', 'https://x.test/9836', {
    preamble: [{ type: 'SourceCreated', ts: '2026-10-25T00:14:01Z',
      id: 'https://x.test/9836', url: 'https://x.test/9836',
      sourceKind: 'document' }],
    edgeType: 'wasDerivedFrom',
    targetLabel: 'Source',
    link: { type: 'DirectEdgeCreated', ts: '2026-10-25T00:14:02Z',
      id: 'p1:wasDerivedFrom:https://x.test/9836',
      edge_type: 'wasDerivedFrom', src: 'p1', tgt: 'https://x.test/9836',
      source_label: 'Point', target_label: 'Source' },
  });
  const sourceMoved = await run('9836-source-target', srcRecords);
  if (sourceMoved.length !== 1 || sourceMoved[0].src_key !== 'p2'
      || sourceMoved[0].tgt_label !== 'Source'
      || sourceMoved[0].tgt_key !== 'https://x.test/9836') {
    throw new Error('#9836 Source target: rows = '
      + `${JSON.stringify(sourceMoved)} — a url-keyed :Source target must MOVE `
      + 'to the successor filed as Source/url. 0 rows or a row still at p1 is the '
      + 'arm declining a descriptor BOTH routes can address (live moved the edge)');
  }

  // (17) ... while a label NEITHER route can address is still a NO-MOVE, never a
  //      DELETE-only move. ⚠️ That refusal is NOT a PGlite case, and the reason is
  //      a fact about the journal rather than an omission: a `DirectEdgeCreated`
  //      naming an unknown label is ITSELF refused at the creation leg
  //      (`_endpoint_resolution`: "edge endpoint names label 'Tag', which is not a
  //      record node label"), so a full replay of such a journal cannot exist. The
  //      guard is therefore pinned where it is reachable — at the descriptor's own
  //      plan — by `tests/test_9836_id_addressed_repoint.py::
  //      test_an_unaddressable_label_is_a_no_move`, which asserts
  //      `_structural_repoint_statements` returns `[]` — an EMPTY MUTATION LIST,
  //      the record's half of the graph's `continue` — and NOT `None`: `None` sends
  //      the descriptor back to `_declared_mutations`' plain-upsert fall-through,
  //      which has no superseded-endpoint gate, so the row would land AT the
  //      retired point (or, for a label outside the node vocabulary, the whole
  //      journal record would be refused with `RecordProjectionError`) while the
  //      graph leg `continue`s. Skip-vs-write/vs-raise is not "both routes agree
  //      on the miss", which is why that test also pins
  //      `mutations_for(<the same descriptor>, …) == []` — the CONSEQUENCE, not
  //      just the helper's return value.

  // (18) #9836 review — an `Event` target is keyed by its `eventId`, NOT by its
  //      `id`. This is the one label whose two candidate identities DIVERGE in a
  //      live-reachable shape: `entities._event_guarded_merge`'s SUFFIX branch
  //      MERGEs on the suffixed `eventId` while the props it writes keep
  //      `id = <candidate>` (`live.py::EPISTEMIC_ID_KEYS` states it and forbids
  //      using the coalesced value as an identity). The record files and resolves
  //      an Event under `node_key` = `event_id`, so a descriptor carrying the
  //      graph's `id` would resolve a DIFFERENT Event than the one the edge
  //      points at — the record richer than the graph, the one direction
  //      Interface A forbids. The descriptor here carries `eventId`
  //      (`cand-9836`), and the Event row below is filed under it; `id` is the
  //      shared candidate and must NOT be what resolves.
  //      The record below is the SDK PRODUCER's own shape — a flat `eventId` and
  //      NO `id` (`sdk.py`: `payload = {**inner, "eventId": resolved}` with `id`
  //      dropped) — so `node_key` is the resolved `eventId`. That is what makes
  //      this case discriminate: a resolver that reached for the node's `id`
  //      finds no `id` here at all (0 rows) instead of the row the graph points at.
  const eventTarget = {
    type: 'EventRecorded', ts: '2026-10-25T00:17:01Z',
    eventId: 'cand-9836-abcd1234', eventKind: 'meeting',
  };
  const eventMoved = await run('9836-wasderivedfrom-event',
    supersedeRecords('p1', 'p2', 'cand-9836-abcd1234', {
      preamble: [eventTarget],
      edgeType: 'wasDerivedFrom',
      targetLabel: 'Event',
      link: { type: 'DirectEdgeCreated', ts: '2026-10-25T00:17:02Z',
        id: 'p1:wasDerivedFrom:cand-9836-abcd1234',
        edge_type: 'wasDerivedFrom', src: 'p1', tgt: 'cand-9836-abcd1234',
        source_label: 'Point', target_label: 'Event' },
    }));
  if (eventMoved.length !== 1 || eventMoved[0].src_key !== 'p2'
      || eventMoved[0].tgt_label !== 'Event'
      || eventMoved[0].tgt_key !== 'cand-9836-abcd1234') {
    throw new Error('#9836 Event target: rows = '
      + `${JSON.stringify(eventMoved)} — an Event target is addressed by its `
      + '`eventId` (what this route files it under) and must MOVE to the '
      + 'successor filed as Event/<eventId>. 0 rows, or a row left at some other '
      + 'src_key, is the arm resolving NOTHING — the MOVE never matched; a tgt_key '
      + 'that is not the eventId is the arm resolving by `id`'
    );
  }

  // (19) #9836 review P2 — the NO-SELF-EDGE guard's `delete_only` descriptor, on
  //      the ID-ADDRESSED family, with the PRE-FIX journal run beside it. When the
  //      structural target IS the successor the 2b leg deletes the edge and
  //      transfers nothing; the graph's other two routes hold no edge afterwards
  //      (nothing re-creates it for this family), but the `DirectEdgeCreated` fold
  //      already wrote a relation row at the OLD point and the record has no
  //      superseded-endpoint skip of its own — so without this descriptor
  //      `relation` keeps an edge the graph DELETED (the pair below measures it:
  //      `{src_key:'p1', …}` survives the pre-fix journal).
  //      When the live leg deletes the edge and transfers nothing it journals a
  //      `delete_only` `DirectEdgeRepoint`. For the RECORD that descriptor is not
  //      a no-op — it is the ONLY statement that removes the row the pre-supersede
  //      `DirectEdgeCreated` wrote at the retired point (`_relation_delete_statement`
  //      honours `delete_only` for any rel). Emitted for the ID-ADDRESSED family
  //      only since the review fix; before it, the row survived at `p1`.
  //
  //      ⛔ BOTH HALVES RUN, and the first is the PRE-FIX journal: without the
  //      descriptor the row stays at the superseded point. Asserting only the
  //      post-fix half would pass against a harness that deleted the row for some
  //      other reason.
  const selfLink = {
    type: 'DirectEdgeCreated', ts: '2026-10-25T00:15:02Z',
    id: 'p1:wasDerivedFrom:p2',
    edge_type: 'wasDerivedFrom', src: 'p1', tgt: 'p2',
    source_label: 'Point', target_label: 'Point',
  };
  // The producer's order, and the pre-fix journal is the SAME list with the
  // guard's descriptor REMOVED (the `deleteOnly` flag is the only difference) —
  // built here rather than through `supersedeRecords` because that helper always
  // appends a MOVE descriptor, and a MOVE is exactly what this arm must not be.
  const selfEdgeRecords = (deleteOnly) => [
    { type: 'PointAdded', ts: '2026-10-25T00:15:00Z', id: 'p1',
      point: { id: 'p1', content: 'the claim', status: 'live' } },
    { type: 'PointAdded', ts: '2026-10-25T00:15:01Z', id: 'p2',
      point: { id: 'p2', content: 'the restatement', status: 'live' } },
    selfLink,
    { type: 'PointSuperseded', ts: '2026-10-25T00:15:03Z', id: 'p1',
      new_id: 'p2', valid_from: '2026-10-25T00:15:03Z',
      valid_to: '2026-10-25T00:15:04Z', expired_at: '2026-10-25T00:15:04Z' },
    ...(deleteOnly ? [{
      type: 'DirectEdgeRepoint', ts: '2026-10-25T00:15:04Z',
      id: 'p1->p2:wasDerivedFrom:p2:self',
      src: 'p1', tgt: 'p2', target_label: 'Point',
      edge_type: 'wasDerivedFrom', delete_only: true,
    }] : []),
  ];
  const noDescriptor = await run('9836-self-edge-prefix', selfEdgeRecords(false));
  if (noDescriptor.length !== 1 || noDescriptor[0].src_key !== 'p1') {
    throw new Error('#9836 self-edge (pre-fix journal): rows = '
      + `${JSON.stringify(noDescriptor)} — without a delete-only descriptor the `
      + 'row the pre-supersede `DirectEdgeCreated` wrote at p1 MUST survive there; '
      + 'that surviving row is the `live != record-rebuild` divergence the family '
      + 'now closes, and this half is what proves the next assertion is not vacuous');
  }
  const selfEdge = await run('9836-self-edge', selfEdgeRecords(true));
  if (selfEdge.length !== 0) {
    throw new Error('#9836 self-edge: rows = '
      + `${JSON.stringify(selfEdge)} — a \`delete_only\` descriptor must leave the `
      + 'record with NO row: live deleted the edge (a transfer would mint the '
      + '(new)->(new) phantom, E2E-11.6) and the successor is the target itself, so '
      + 'there is nothing to move. 1 row is the pre-fix shape above');
  }

  console.log('✓ #9972: the FOUR resolution arms resolve — Object and Subject by '
    + '`name`, Point by `props->>\'name\'`, Source+extractedFrom by the '
    + 'canonical triple — and a name held by 2+ carriers lands nothing (#5509)');
  console.log('✓ #9973: a supersede TRANSFERS the edge — the row leaves the '
    + 'superseded point, lands on the final successor, and re-replays idempotently');
  console.log('✓ #9836: the ID-ADDRESSED structural family (`wasDerivedFrom`, '
    + '`aboutAction`) MOVES on the record route too — the target is resolved by '
    + 'the descriptor\'s label — `id`, or `eventId` for an `Event`, or its `url` for a '
    + '`:Source` — the no-self-edge descriptor DELETEs the row the graph deleted, '
    + 'and a label outside the addressable set is a NO-MOVE, never '
    + 'a delete-without-insert');
  console.log('✓ #9836: the family\'s NO-SELF-EDGE descriptor removes the row at the '
    + 'superseded point — the pre-fix journal leaves it there and that row is the '
    + '`live != record-rebuild` divergence');
  // (12) #10139 review round 4 — the ORDERING of two descriptors that land on
  //      the same successor row. The record moves each descriptor ONE HOP, at
  //      the successor its own supersede named, exactly as the graph's replay
  //      does, so both shapes come out as live does:
  //
  //        CHAIN  (c1→c2→c3, descriptors carrying 0.42 then 0.91): the first
  //        hop's row at c2 is DELETED by the second descriptor's delete-leg and
  //        replaced at c3 by 0.91 — live's last transfer created the final
  //        edge, so its payload is the one that survives.
  //
  //        SIBLINGS (x1→z, x2→z, descriptors carrying 0.42 then 0.71): the
  //        first insert lands at z and the second hits `ON CONFLICT DO NOTHING`
  //        — live's second transfer found the edge already there, so `ON
  //        CREATE` did not fire and 0.42 stands.
  //
  //      ⛔ A move resolved to the chain's TERMINAL row cannot reproduce both:
  //      it collapses the pair onto one destination, where DO NOTHING always
  //      keeps the FIRST — right for siblings, wrong for a chain (the shape
  //      that made the record and the graph disagree at 0.42 vs 0.91).
  const orderingRecords = (edges) => {
    const ids = [...new Set(edges.flatMap((e) => [e.from, e.to]))];
    const out = [
      { type: 'ObjectRegistered', ts: '2026-10-25T00:10:00Z',
        id: 'obj-10139-order', name: 'Ordering Corp', objectKind: 'org' },
      ...ids.map((id, i) => ({
        type: 'PointAdded', ts: `2026-10-25T00:10:0${i % 10}Z`, id,
        point: { id, content: id, status: 'live' } })),
      { type: 'EntityLinked', ts: '2026-10-25T00:10:02Z', id: edges[0].from,
        source_label: 'Point', source_id: edges[0].from, target_label: 'Object',
        target_id: 'obj-10139-order', edge_type: 'aboutObject',
        confidence: edges[0].confidence },
    ];
    edges.forEach((e, i) => {
      out.push(
        { type: 'PointSuperseded', ts: `2026-10-25T00:10:2${i}Z`, id: e.from,
          new_id: e.to, valid_from: `2026-10-25T00:10:2${i}Z`,
          valid_to: `2026-10-25T00:10:2${i}Z`,
          expired_at: `2026-10-25T00:10:2${i}Z` },
        { type: 'DirectEdgeRepoint', ts: `2026-10-25T00:10:3${i}Z`,
          id: `${e.from}->${e.to}:aboutObject:Ordering Corp`,
          src: e.from, tgt: 'Ordering Corp', target_label: 'Object',
          edge_type: 'aboutObject', confidence: e.confidence });
    });
    return out;
  };
  const chainOrder = await run('10139-chain-order', orderingRecords([
    { from: 'ch1', to: 'ch2', confidence: 0.42 },
    { from: 'ch2', to: 'ch3', confidence: 0.91 },
  ]));
  if (chainOrder.length !== 1 || chainOrder[0].src_key !== 'ch3') {
    throw new Error('#10139 chain order: the chain must leave ONE row on the '
      + `FINAL successor (ch3) and none in between; rows = `
      + JSON.stringify(chainOrder));
  }
  {
    const row = await db.query(
      `SELECT confidence FROM public.relation
        WHERE org_id = '10139-chain-order-org'
          AND graph_id = '10139-chain-order-graph'
          AND rel_type = 'aboutObject'`);
    if (row.rows.length !== 1
        || Number(row.rows[0].confidence) !== 0.91) {
      throw new Error('#10139 chain order: the LAST transfer created the final '
        + 'edge live, so its payload (0.91) must survive — rows = '
        + JSON.stringify(row.rows));
    }
  }
  const siblingOrder = await run('10139-sibling-order', orderingRecords([
    { from: 'sb1', to: 'sbz', confidence: 0.42 },
    { from: 'sb2', to: 'sbz', confidence: 0.71 },
  ]));
  if (siblingOrder.length !== 1 || siblingOrder[0].src_key !== 'sbz') {
    throw new Error('#10139 sibling order: both transfers land on the shared '
      + `successor (sbz) as ONE row; rows = ${JSON.stringify(siblingOrder)}`);
  }
  {
    const row = await db.query(
      `SELECT confidence FROM public.relation
        WHERE org_id = '10139-sibling-order-org'
          AND graph_id = '10139-sibling-order-graph'
          AND rel_type = 'aboutObject'`);
    if (row.rows.length !== 1
        || Number(row.rows[0].confidence) !== 0.42) {
      throw new Error('#10139 sibling order: live\'s SECOND transfer found the '
        + 'edge already there, so `ON CREATE` did not fire and the FIRST '
        + 'creator\'s 0.42 must survive — rows = '
        + JSON.stringify(row.rows));
    }
  }

  console.log('✓ #10303: the RECORD route carries the descriptor\'s attributes to '
    + 'the moved row\'s columns, and `DO NOTHING` keeps a successor\'s own value '
    + '(0.91 over the retired 0.42) exactly as the graph\'s `ON CREATE SET` does');
} catch (e) {
  console.error(`✗ #9972/#9973 STRUCTURAL REPOINT FAILED:\n  ${e.message.split('\n').slice(0, 30).join('\n  ')}`);
  process.exit(1);
}

// ── #9559: the per-org RESIDENCY gauge — the refresh is PLANNED, not parsed ──
// `CREATE FUNCTION` does NOT plan a plpgsql body: the SQL inside it is resolved
// at FIRST CALL. So "the migration applied" says nothing about whether the
// refresh works, and a body that named a missing key, an uncast jsonb field or
// a wrong column would pass every other check here and fail in production the
// first time the snapshot ran. This calls it on a seeded two-org journal and
// asserts the four things the allowance gate depends on:
//   * one row per org, carrying the bytes the AUDIT attributed to that org;
//   * `measured_at` is the audit's OWN `captured_at` and is never in the future
//     (the gate ages the reading from it, so a future stamp would age as fresh
//     forever and defeat the bound in the fail-OPEN direction — review finding 6,
//     which measured the previous `!ga.measured_at` assertion as unable to vary
//     at all on a `timestamptz NOT NULL` column);
//   * re-running is IDEMPOTENT (the upsert, not a growing table);
//   * the per-org figure is the org's OWN rows — a second org's bytes must not
//     leak into the first, which is the split #4492 refused.
try {
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('9559-gauge-a', '9559-gauge-a', 'org_9559_gauge_a'),
             ('9559-gauge-b', '9559-gauge-b', 'org_9559_gauge_b')
      ON CONFLICT (id) DO NOTHING;
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('9559-gauge-graph-a', '9559-gauge-a', '9559-gauge-graph-a',
              'org_9559-gauge-a_9559-gauge-graph-a'),
             ('9559-gauge-graph-b', '9559-gauge-b', '9559-gauge-graph-b',
              'org_9559-gauge-b_9559-gauge-graph-b')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload)
      VALUES ('9559-gauge-a', '9559-gauge-graph-a', 1, 'PointCreated',
              jsonb_build_object('pad', repeat('a', 4000))),
             ('9559-gauge-a', '9559-gauge-graph-a', 2, 'PointCreated',
              jsonb_build_object('pad', repeat('a', 4000))),
             ('9559-gauge-b', '9559-gauge-graph-b', 1, 'PointCreated',
              jsonb_build_object('pad', repeat('b', 4000)))
      ON CONFLICT DO NOTHING;
  `);
  const refresh1 = await db.query('SELECT * FROM public.postgres_residency_snapshot()');
  const first = await db.query(`SELECT org_id, stored_bytes, rows, measured_at
      FROM public.org_postgres_residency
     WHERE org_id IN ('9559-gauge-a', '9559-gauge-b') ORDER BY org_id`);
  if (first.rows.length !== 2) {
    console.error(`✗ #9559: the snapshot did not write one row per org (rows=${first.rows.length})`);
    process.exit(1);
  }
  const [ga, gb] = first.rows;
  if (Number(ga.rows) !== 2 || Number(gb.rows) !== 1) {
    console.error(`✗ #9559: the per-org row counts are wrong — the audit attributed `
      + `a=${ga.rows}, b=${gb.rows} (expected 2, 1)`);
    process.exit(1);
  }
  if (!(Number(ga.stored_bytes) > Number(gb.stored_bytes))) {
    console.error(`✗ #9559: the org with two rows does not carry more bytes than the `
      + `org with one (a=${ga.stored_bytes}, b=${gb.stored_bytes}) — the figure is `
      + `not per-org`);
    process.exit(1);
  }
  // ⛔ AN ORG WITH NOTHING STORED MUST BE REPRESENTABLE BY ABSENCE — this is what
  // makes the reader's three answers possible. The gate SERVES an org with no
  // snapshot row as a true zero (a `absent`) only because "the gauge has
  // reported and this org holds nothing" is a real state; if the refresh wrote a
  // row for every org in `organizations` (inventing a zero), that answer would be
  // indistinguishable from a measured one and the distinction would be a fiction.
  // Asserted on a third org that exists but has NO journal rows.
  await db.exec(`INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('9559-gauge-empty', '9559-gauge-empty', 'org_9559_gauge_empty')
      ON CONFLICT (id) DO NOTHING;`);
  await db.exec('SELECT * FROM public.postgres_residency_snapshot()');
  const emptyOrg = await db.query(`SELECT count(*)::int AS n
      FROM public.org_postgres_residency WHERE org_id = '9559-gauge-empty'`);
  if (Number(emptyOrg.rows[0].n) !== 0) {
    console.error(`✗ #9559: an org with no stored rows got a snapshot row `
      + `(n=${emptyOrg.rows[0].n}) — an INVENTED zero is indistinguishable from a `
      + `measured one, so the reader could not tell "stores nothing" from `
      + `"measured as zero"`);
    process.exit(1);
  }

  // ⛔ THE TENANCY POSTURE IS EXECUTED, NOT DECLARED. Dropping `ENABLE ROW LEVEL
  // SECURITY` or the function's `REVOKE` from the migration both left this
  // harness green (measured) — and on Supabase an `anon`/`authenticated` default
  // grant plus RLS-less table means any session reads every org's footprint and
  // any anon caller can run a SECURITY DEFINER whole-table audit.
  const posture = await db.query(`SELECT
    (SELECT relrowsecurity FROM pg_catalog.pg_class
       WHERE oid = 'public.org_postgres_residency'::regclass) AS rls_on,
    pg_catalog.has_table_privilege('anon', 'public.org_postgres_residency', 'SELECT')
      AS anon_select,
    pg_catalog.has_table_privilege('authenticated', 'public.org_postgres_residency',
      'SELECT') AS authed_select,
    pg_catalog.has_function_privilege('anon',
      'public.postgres_residency_snapshot()', 'EXECUTE') AS anon_exec,
    pg_catalog.has_function_privilege('service_role',
      'public.postgres_residency_snapshot()', 'EXECUTE') AS svc_exec,
    (SELECT count(*)::int FROM pg_catalog.pg_index i
       JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
      WHERE c.relname = 'org_postgres_residency_measured_at_idx')
      AS measured_at_idx`);
  const p0 = posture.rows[0] || {};
  if (p0.rls_on !== true) {
    console.error('✗ #9559: RLS is not ENABLED on org_postgres_residency — every '
      + 'org\'s stored bytes are readable');
    process.exit(1);
  }
  if (p0.anon_select === true || p0.authed_select === true) {
    console.error(`✗ #9559: anon/authenticated can SELECT the residency table `
      + `(anon=${p0.anon_select}, authenticated=${p0.authed_select}) — the figure `
      + `is per-tenant and a neighbouring org's footprint is not its business`);
    process.exit(1);
  }
  if (p0.anon_exec === true) {
    console.error('✗ #9559: anon can EXECUTE postgres_residency_snapshot() — a '
      + 'SECURITY DEFINER whole-table audit reachable by a public caller');
    process.exit(1);
  }
  // ⛔ THE ABSENT-ORG ACCESS PATH IS PART OF THE AFFORDABILITY CLAIM, so it is
  // EXECUTED too (review finding 4): the table's only other key is `org_id`, and
  // the no-row branch reads the NEWEST `measured_at`. Without this index that
  // probe is a seq scan + sort over one row per org — O(orgs) on a gated write
  // path — while the migration header and the ops doc still call it O(1).
  if (Number(p0.measured_at_idx) !== 1) {
    console.error('✗ #9559: org_postgres_residency_measured_at_idx is MISSING — the '
      + 'absent-org probe (ORDER BY measured_at DESC LIMIT 1) is a full scan of one '
      + 'row per org on the gated write path, not the O(1) lookup the affordability '
      + 'argument claims');
    process.exit(1);
  }
  if (p0.svc_exec !== true) {
    console.error('✗ #9559: service_role CANNOT execute the refresh — the gauge '
      + 'could never be updated, so every reading would stay stale and refuse');
    process.exit(1);
  }

  // ⛔ `measured_at` MUST BE THE AUDIT'S INSTANT, AND MUST NOT BE IN THE FUTURE.
  // It used to be `if (!ga.measured_at)`, which CANNOT VARY: the column is
  // `timestamptz NOT NULL`, so no refresh can produce a NULL and no mutation of
  // this migration could ever red it (review finding 6). The property the gate
  // actually depends on is narrower and falsifiable in BOTH directions:
  //   * EQUAL to the `captured_at` the refresh itself reported — the row carries
  //     WHEN THE AUDIT MEASURED, not an independently-stamped clock, and the
  //     value is now derived from two places instead of asserted non-null; and
  //   * NOT AFTER the read — a stamp in the future ages as fresh forever, which
  //     defeats the gate's `stale_after_seconds` bound in the fail-OPEN
  //     direction (a stale figure that looks young is enforced, not refused).
  const refreshCapturedAt = refresh1.rows[0] && refresh1.rows[0].captured_at;
  if (!refreshCapturedAt) {
    console.error('✗ #9559: the refresh reported no `captured_at`, so the row\'s '
      + '`measured_at` has nothing it must agree with');
    process.exit(1);
  }
  for (const [label, row] of [['a', ga], ['b', gb]]) {
    const stamped = Date.parse(row.measured_at);
    if (!row.measured_at || Number.isNaN(stamped)) {
      console.error(`✗ #9559: the snapshot row for org ${label} carries no parseable `
        + `measured_at (${row.measured_at}) — the gate could not age it, and refuses `
        + 'an unageable reading on a bounded dimension');
      process.exit(1);
    }
    if (stamped !== Date.parse(refreshCapturedAt)) {
      console.error(`✗ #9559: org ${label}'s measured_at (${row.measured_at}) is not `
        + `the instant the refresh reported (${refreshCapturedAt}) — the row must carry `
        + 'WHEN THE AUDIT MEASURED, not a separate clock; the gate ages the reading '
        + 'from this column');
      process.exit(1);
    }
    if (stamped > Date.now()) {
      console.error(`✗ #9559: org ${label}'s measured_at (${row.measured_at}) is in the `
        + 'FUTURE — a future stamp ages as fresh forever, so the gate would ENFORCE a '
        + 'figure it can no longer defend instead of refusing it');
      process.exit(1);
    }
  }
  // The upsert must UPDATE, not append — and "count is still 2" cannot tell
  // `DO UPDATE` from `DO NOTHING` (measured: swapping them passed). So the DATA
  // changes between the two refreshes: a DO NOTHING freezes `rows`/`stored_bytes`
  // at the first run, which after `stale_after_seconds` makes every reading stale
  // and refuses every gated write PERMANENTLY — fail-closed, and self-inflicted.
  await db.exec(`
    INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload)
      VALUES ('9559-gauge-b', '9559-gauge-graph-b', 2, 'PointCreated',
              jsonb_build_object('pad', repeat('b', 4000)))
      ON CONFLICT DO NOTHING;
  `);
  await db.exec('SELECT * FROM public.postgres_residency_snapshot()');
  const again = await db.query(`SELECT org_id, stored_bytes, rows FROM public.org_postgres_residency
     WHERE org_id IN ('9559-gauge-a', '9559-gauge-b') ORDER BY org_id`);
  if (again.rows.length !== 2) {
    console.error(`✗ #9559: a re-run APPENDED instead of upserting (rows=${again.rows.length})`);
    process.exit(1);
  }
  if (Number(again.rows[1].rows) !== 2 ||
      Number(again.rows[1].stored_bytes) <= Number(gb.stored_bytes)) {
    console.error(`✗ #9559: the second refresh did NOT update: org b was 1 row / `
      + `${gb.stored_bytes} B after a new journal row, and is now `
      + `${again.rows[1].rows} row(s) / ${again.rows[1].stored_bytes} B — a `
      + `snapshot that freezes becomes permanently STALE, and the gate then refuses `
      + `every gated write`);
    process.exit(1);
  }
  // ⛔ THE PRE-STATE MUST BE A DISTINCT INSTANT, or the `measured_at` assertion
  // below cannot vary. MEASURED (this lane): with the row left at the previous
  // refresh's stamp, DELETING `measured_at = v_at` from the zeroing `UPDATE` left
  // the suite GREEN — the carried-over stamp equalled this refresh's
  // `captured_at` by coincidence and the assertion could never fire. ⛔ And the
  // coincidence is COARSER than it looks: `Date.parse` on the `Date` objects
  // pglite returns coerces through `toString`, which drops milliseconds, so these
  // comparisons resolve at ONE SECOND, not one millisecond (MEASURED:
  // `Date.parse(d)` 1794951920000 against `d.getTime()` 1794951920912 — the
  // truncation discards up to 999 ms, so two stamps INSIDE THE SAME SECOND
  // compare EQUAL, and the pair quoted here happens to be 912 ms apart). Pinning
  // the pre-state two hours back makes a carried-over stamp detectable at ANY
  // clock resolution — at second resolution two refreshes inside the same second
  // are simply indistinguishable — and it is the truthful description of the state
  // being fixed: the org's figure is as old as its last real measurement.
  await db.exec(`UPDATE public.org_postgres_residency
     SET measured_at = pg_catalog.now() - interval '2 hours'
     WHERE org_id = '9559-gauge-b'`);
  // ── #9559 (review round 8, finding 1, P1): an org the audit STOPS reporting ──
  // `postgres_per_org_bytes()` groups `journal_event` BY `org_id`, so an org whose
  // journal rows are gone but whose ORGANIZATION survives drops out of the audit's
  // `orgs` array entirely. That state is reachable: `org_postgres_residency` has no
  // FK to `organizations`, so `purge_org_record()` (which hard-deletes the org and
  // cascades to `journal_event`) leaves the residency row behind as an orphan, and
  // a reused `org_id` — or an operator journal purge that keeps the org — meets it.
  //
  // Two behaviours here are wrong and NEITHER reds without this check:
  //   * a FROZEN row keeps its old `measured_at`, so after `stale_after_seconds`
  //     the gate refuses that org for ever — the write that would re-create its
  //     journal rows is the one being refused (the fresh-tenant deadlock
  //     #13084/#13102, made permanent); and
  //   * a DELETED row empties the table in a single-tenant database, flipping
  //     every org to `unreported` and refusing everyone.
  // The shipped refresh writes a zero with a fresh instant instead, and only over
  // rows that already exist (an org the audit has never reported still gets no
  // invented row — asserted above).
  await db.exec(`SET LOCAL app.record_journal_purge = 'on';
     DELETE FROM public.journal_event WHERE org_id = '9559-gauge-b';`);
  const vanishedRefresh = await db.query('SELECT * FROM public.postgres_residency_snapshot()');
  const vanishedAt = vanishedRefresh.rows[0] && vanishedRefresh.rows[0].captured_at;
  const vanished = await db.query(`SELECT org_id, stored_bytes, rows, measured_at
      FROM public.org_postgres_residency
     WHERE org_id IN ('9559-gauge-a', '9559-gauge-b') ORDER BY org_id`);
  if (vanished.rows.length !== 2) {
    console.error(`✗ #9559: an org the audit stopped reporting LOST its row `
      + `(rows=${vanished.rows.length}) — in a single-tenant database the table then `
      + `goes EMPTY, every org reads \`unreported\`, and every gated write is refused`);
    process.exit(1);
  }
  const [va, vb] = vanished.rows;
  if (Number(vb.stored_bytes) !== 0 || Number(vb.rows) !== 0) {
    console.error(`✗ #9559: the org whose journal rows were erased still carries a `
      + `footprint (bytes=${vb.stored_bytes}, rows=${vb.rows}) — its row was FROZEN at `
      + `the last measurement, so it stays STALE for ever and refuses its own next `
      + `write, with no recovery path any doc or tool provides`);
    process.exit(1);
  }
  if (Date.parse(vb.measured_at) !== Date.parse(vanishedAt)) {
    console.error(`✗ #9559: the zeroed row's measured_at (${vb.measured_at}) is not `
      + `this refresh's instant (${vanishedAt}) — a measured zero carrying a stale age `
      + `is refused exactly as a stale figure is, which is the same deadlock`);
    process.exit(1);
  }
  if (Number(va.stored_bytes) <= 0) {
    console.error(`✗ #9559: zeroing the vanished org also zeroed a still-reported `
      + `org (a=${va.stored_bytes} B) — the zero is not org-scoped`);
    process.exit(1);
  }

  // ── ⛔⛔ AND THE ZEROING MUST NOT FIRE OVER AN EMPTY AUDIT ────────────────────
  // (review round 2 of the follow-up, P1, MEASURED). `postgres_per_org_bytes()`
  // returns `orgs: '[]'` when `journal_event` holds no rows, and an unguarded
  // `NOT EXISTS` is TRUE for EVERY residency row — so ONE refresh over an empty
  // journal would re-stamp the whole table to 0 bytes with a fresh instant. Every
  // org would then compare as 0 against any cap, and the reader's `unreported`
  // refusal — which exists for exactly this — could never fire, because the table
  // never empties and nothing ever goes stale. Measured before the guard: 28
  // residency rows zeroed in a single call while `journal_event` held **0** rows,
  // one of the zeroed rows (`9559-gauge-a`) still carrying `rows = 2` from its last
  // real measurement — that COLUMN, not a live journal row, is the figure the
  // fleet-wide zero overwrites. (The case is DEFINED by `orgs = '[]'`, which the
  // audit returns only when `journal_event` is empty, so no zeroed row can hold
  // journal rows.)
  //
  // The guard leaves the rows UNTOUCHED when the audit reports nobody, so they age
  // out under the gate's bound and the gate REFUSES (fail-closed, which is this
  // project's preferred error) instead of serving a zero it cannot defend.
  // `a` still holds its real figure immediately before this purge — that is what
  // makes the assertion discriminating.
  const beforeEmptyAudit = (await db.query(`SELECT org_id, stored_bytes, measured_at
      FROM public.org_postgres_residency WHERE org_id = '9559-gauge-a'`)).rows[0];
  // ⛔ EVERY journal row must go, not only these two: other spot checks above leave
  // their own rows in `journal_event`, so a purge scoped to a/b leaves a NON-empty
  // audit and exercises the ordinary per-org zeroing instead of the empty-audit
  // case. Only an empty `journal_event` makes `postgres_per_org_bytes()` return
  // `orgs: '[]'`. This is the last #9559 check, and the cleanup below deletes these
  // orgs anyway, so nothing downstream depends on the journal's contents.
  await db.exec(`SET LOCAL app.record_journal_purge = 'on';
     DELETE FROM public.journal_event;`);
  const auditNow = await db.query(
    "SELECT jsonb_array_length(public.postgres_per_org_bytes()->'orgs')::int AS n");
  if (Number(auditNow.rows[0].n) !== 0) {
    console.error(`✗ #9559 HARNESS: the audit still reports ${auditNow.rows[0].n} org(s) `
      + `after the purge, so the empty-audit case is not being exercised`);
    process.exit(1);
  }
  await db.exec('SELECT * FROM public.postgres_residency_snapshot()');
  const afterEmptyAudit = (await db.query(`SELECT org_id, stored_bytes, measured_at
      FROM public.org_postgres_residency WHERE org_id = '9559-gauge-a'`)).rows[0];
  if (!afterEmptyAudit) {
    console.error('✗ #9559: a refresh over an EMPTY journal DELETED the residency row '
      + '— in a single-tenant database the table then empties, every org reads '
      + '`unreported`, and every gated write is refused');
    process.exit(1);
  }
  if (Number(afterEmptyAudit.stored_bytes) !== Number(beforeEmptyAudit.stored_bytes)
      || Date.parse(afterEmptyAudit.measured_at) !== Date.parse(beforeEmptyAudit.measured_at)) {
    console.error(`✗ #9559: a refresh over an EMPTY journal RE-STAMPED org a `
      + `(${beforeEmptyAudit.stored_bytes} B @ ${beforeEmptyAudit.measured_at} -> `
      + `${afterEmptyAudit.stored_bytes} B @ ${afterEmptyAudit.measured_at}) — the audit `
      + `returns \`orgs: []\` when the journal is empty, so an unguarded zeroing `
      + `writes a FLEET-WIDE zero with a fresh instant: every org then passes every `
      + `cap, and the \`unreported\` refusal can never fire because nothing goes stale`);
    process.exit(1);
  }

  // The journal is APPEND-ONLY (a trigger refuses DELETE unless a tenant
  // erasure sets `app.record_journal_purge`), so the cleanup takes the documented
  // erasure path rather than fighting the guard it exists to prove.
  await db.exec(`DELETE FROM public.org_postgres_residency
     WHERE org_id IN ('9559-gauge-a', '9559-gauge-b');`);
  await db.exec(`SET LOCAL app.record_journal_purge = 'on';
     DELETE FROM public.journal_event
     WHERE org_id IN ('9559-gauge-a', '9559-gauge-b');
     DELETE FROM public.graphs WHERE id IN ('9559-gauge-graph-a', '9559-gauge-graph-b');
     DELETE FROM public.organizations WHERE id IN ('9559-gauge-a', '9559-gauge-b');`);
  console.log('✓ #9559: `postgres_residency_snapshot()` writes ONE row per org from '
    + 'the audit, per-org bytes never leak across orgs, `measured_at` is the '
    + "audit's own instant and never in the future, a re-run upserts instead of "
    + 'appending, and an org the audit STOPS reporting is written as a fresh measured '
    + 'ZERO rather than frozen stale or deleted');
} catch (e) {
  console.error(`✗ #9559 RESIDENCY GAUGE FAILED:\n  ${e.message.split('\n').slice(0, 20).join('\n  ')}`);
  process.exit(1);
}

// ── #13207: the point BASELINE TRIPLE against the real CHECKs ───────────────
//
// `public.point` carries two paired CHECKs and the producer satisfied neither:
// `chk_point_baseline_author_set` accepts only `baseline_source='set-by-author'`
// (the recomputable `system-default` / `inherited-from-source` are forbidden),
// and `chk_point_baseline_complete` pairs the source with
// `(baseline_alpha, baseline_beta)`. On a cut-over graph the first refused EVERY
// decide part (live production outage, 2026-12-10) and the second refused every
// point created with an explicit `credibility` — both counted `write_failed` and
// the whole batch rolled back.
//
// This is the REAL-POSTGRES half of `tests/test_record_projection.py` and
// `tests/test_13207_point_baseline_projection.py`: those pin the producer and the
// split, this proves the statements the split emits are ACCEPTED by the schema's
// own constraints — including the `ON CONFLICT DO UPDATE` path, which a second
// replay exercises.
// ⛔ NO SECOND PYTHON SNIPPET. This arm used to carry its own loader, which meant it
// also had to re-state the `sys.path` rule the shared one owns — and it did not, so
// once the plan path imported `tortoise.alias_policy` (#15708) this leg died with
// `ModuleNotFoundError: No module named 'tortoise'` while every OTHER leg stayed
// green. The records are written as JSONL instead so the SHARED `PROJECTION_PY`
// reads them: one loader, one path rule, no third copy to forget.

function pointAdded13207(id, baseline) {
  return {
    type: 'PointAdded', ts: '2026-12-10T00:00:00Z', event_id: `ev-${id}`,
    projection_version: 2, id, kind: 'statement',
    point: {
      id, content: `${id} claim`, pointKind: 'statement', status: 'live',
      createdAt: '2026-12-10T00:00:00Z', ...baseline,
    },
  };
}

try {
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('13207-org', '13207-org', 'org_13207-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('13207-graph', '13207-org', '13207-graph', 'org_13207-org_13207-graph');
  `);
  // One record per shape the producer can emit. `p-incomplete` and
  // `p-inherited` are the two the record must DECLINE without failing: they
  // land with no prior at all (store what can be stored, #11783).
  const records13207 = [
    // the NEW producer's author-set shape — the triple the record wants
    pointAdded13207('p-author', {
      baseline_source: 'set-by-author', baseline_alpha: 1.1, baseline_beta: 1.0,
      ep_alpha: 1.1, ep_beta: 1.0, baseline_set: true,
    }),
    // a HISTORICAL journal: the prior under the names the record refuses
    pointAdded13207('p-historical', {
      baseline_source: 'set-by-author', ep_alpha: 2.2, ep_beta: 1.0,
      baseline_set: true,
    }),
    // the outage half: a decide part born live, no explicit credibility
    pointAdded13207('p-default', {
      baseline_source: 'system-default', ep_alpha: 3.0, ep_beta: 1.0,
      baseline_set: true, baseline_system_default: true,
    }),
    // an author-set token with NO pair (the #13207 original report)
    pointAdded13207('p-incomplete', {baseline_source: 'set-by-author'}),
    // an inherited prior: recomputable, storable nowhere
    pointAdded13207('p-inherited', {
      baseline_source: 'inherited-from-source', ep_alpha: 2.5, ep_beta: 2.0,
      baseline_set: true,
    }),
    // THE CLEAR TRANSITION (review cycle 5, P2-3): an author-set triple that a
    // LATER snapshot moves to a recomputable token. Its statement is an
    // `ON CONFLICT DO UPDATE` that must write explicit NULLs — the omission
    // defect is satisfied by *dropping* the columns, so a same-input replay can
    // never distinguish the two. Only this transition executes the upsert CLEAR
    // against both CHECKs.
    pointAdded13207('p-cleared', {
      baseline_source: 'set-by-author', baseline_alpha: 1.9, baseline_beta: 1.0,
      ep_alpha: 1.9, ep_beta: 1.0, baseline_set: true,
    }),
    {...pointAdded13207('p-cleared', {baseline_source: 'system-default'}),
      event_id: 'ev-p-cleared-clear'},
  ];
  const recordsPath = join(tmpdir(), `13207-records-${process.pid}.jsonl`);
  writeFileSync(recordsPath, records13207.map((r) => JSON.stringify(r)).join('\n') + '\n');
  const emitted13207 = JSON.parse(execFileSync(
    'python3',
    ['-c', PROJECTION_PY, join(REPO_ROOT, 'tortoise', 'record_projection.py'),
     recordsPath, '13207-org', '13207-graph'],
    { encoding: 'utf8' },
  ));
  unlinkSync(recordsPath);
  if (!emitted13207.plan.length) {
    throw new Error('the projection emitted no statements for the baseline batch');
  }

  const apply13207 = async () => {
    await db.exec('BEGIN');
    for (const statement of emitted13207.plan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  const baselineSnapshot13207 = async () => JSON.stringify(
    (await db.query(`SELECT id, baseline_source, baseline_alpha, baseline_beta
       FROM public.point WHERE org_id = '13207-org' ORDER BY id`)).rows);

  // FIRST replay: the INSERT path. A single CHECK violation here aborts the
  // transaction — which is exactly what the production outage was.
  await apply13207();
  const first13207 = await baselineSnapshot13207();
  const rows13207 = JSON.parse(first13207);
  const points13207 = new Set(records13207.map((r) => r.id)).size;
  if (rows13207.length !== points13207) {
    throw new Error(`the record holds ${rows13207.length} of `
      + `${points13207} points — a refusal rolled the batch back`);
  }
  const byId13207 = Object.fromEntries(rows13207.map((row) => [row.id, row]));
  const triplet13207 = (row) => [row.baseline_source, row.baseline_alpha, row.baseline_beta];
  const expected13207 = {
    'p-author': ['set-by-author', 1.1, 1.0],
    'p-historical': ['set-by-author', 2.2, 1.0],
    'p-default': [null, null, null],
    'p-incomplete': [null, null, null],
    'p-inherited': [null, null, null],
    // the CLEAR: 1.9 set-by-author first, then a recomputable token in the same
    // batch — the row must hold explicit NULLs, never the superseded pair
    'p-cleared': [null, null, null],
  };
  for (const [id, expected] of Object.entries(expected13207)) {
    const got = triplet13207(byId13207[id]).map(
      (v, i) => (i === 0 || v === null ? v : Number(v)));
    if (JSON.stringify(got) !== JSON.stringify(expected)) {
      throw new Error(`${id}: stored (${JSON.stringify(got)}) but the schema `
        + `requires (${JSON.stringify(expected)}) — the row either carries a `
        + `recomputable token or an incomplete baseline triple`);
    }
  }

  // SECOND replay: the ON CONFLICT DO UPDATE path. A triple that is present in
  // the INSERT but a lone NULL in the update list would violate a CHECK HERE
  // and nowhere else, so the re-application is the half that pins the upsert.
  await apply13207();
  const second13207 = await baselineSnapshot13207();
  if (first13207 !== second13207) {
    throw new Error('a second replay CHANGED the baseline columns — the '
      + 'ON CONFLICT update path writes a shape the INSERT does not');
  }

  await db.exec(`SET LOCAL app.record_journal_purge = 'on';
     DELETE FROM public.journal_event WHERE org_id = '13207-org';
     DELETE FROM public.graphs WHERE id = '13207-graph';
     DELETE FROM public.organizations WHERE id = '13207-org';`);
  console.log('✓ #13207: both `chk_point_baseline_author_set` and '
    + '`chk_point_baseline_complete` accept every point shape the producer '
    + 'emits — an author-set prior lands as the complete PRIMARY triple '
    + '(including from a historical `ep_*` journal), a recomputable or '
    + 'incomplete baseline lands with NO prior instead of rolling the batch '
    + 'back, and an author triple a later snapshot SUPERSEDES is CLEARED to '
    + 'explicit NULLs — through both the INSERT and the `ON CONFLICT DO UPDATE` '
    + 'path');
} catch (e) {
  console.error(`✗ #13207 POINT BASELINE DRILL FAILED:\n  ${e.message.split('\n').slice(0, 12).join('\n  ')}`);
  process.exit(1);
}

// ── #16497: Pre-SKOS public.point.tags -> core:topics Concepts & TAGGED ──
try {
  const backfillSql = readFileSync(
    join(MIG_DIR, '20261216235959_record_skos_topics_backfill.sql'),
    'utf8',
  );
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('16497-org', '16497-org', 'org_16497')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('16497-main', '16497-org', '16497-main', 'org_16497_main'),
             ('16497-custom', '16497-org', '16497-custom', 'org_16497_custom'),
             ('16497-empty', '16497-org', '16497-empty', 'org_16497_empty')
      ON CONFLICT DO NOTHING;

    -- Custom scheme_id for slug core:topics on 16497-custom
    INSERT INTO public.concept_scheme (org_id, graph_id, id, slug, role, governance_mode, title)
      VALUES ('16497-org', '16497-custom', 'cs_custom_topics', 'core:topics', 'topic', 'open', 'Custom Topics')
      ON CONFLICT DO NOTHING;

    -- Pre-existing core:topics scheme + runtime ULID & superseded Concepts on 16497-main
    INSERT INTO public.concept_scheme (org_id, graph_id, id, slug, role, governance_mode, title)
      VALUES ('16497-org', '16497-main', 'cs_core:topics', 'core:topics', 'topic', 'open', 'Topics')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
      VALUES ('16497-org', '16497-main', 'Concept', 'cpt_18f0a1b2c3-ulidruntime1'),
             ('16497-org', '16497-main', 'Concept', 'cpt_sup_live'),
             ('16497-org', '16497-main', 'Concept', 'cpt_sup_mid'),
             ('16497-org', '16497-main', 'Concept', 'cpt_sup_old'),
             ('16497-org', '16497-main', 'Concept', 'cpt_sup_dangling'),
             ('16497-org', '16497-main', 'Concept', 'cpt_sup_draft_tgt'),
             ('16497-org', '16497-main', 'Concept', 'cpt_sup_draft'),
             ('16497-org', '16497-main', 'Concept', 'cpt_cyc_a'),
             ('16497-org', '16497-main', 'Concept', 'cpt_cyc_b'),
             ('16497-org', '16497-main', 'Concept', 'cpt_nlp_pack'),
             ('16497-org', '16497-main', 'Concept', 'cpt_greek_runtime')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.concept (org_id, graph_id, node_key, id, scheme_id, slug, pref_label, alt_labels, status, origin, superseded_by)
      VALUES ('16497-org', '16497-main', 'cpt_18f0a1b2c3-ulidruntime1', 'cpt_18f0a1b2c3-ulidruntime1', 'cs_core:topics', 'existing-topic', 'Existing Topic', '[]'::jsonb, 'live', 'runtime', NULL),
             ('16497-org', '16497-main', 'cpt_sup_live', 'cpt_sup_live', 'cs_core:topics', 'machine learning', 'Machine Learning', '["ML"]'::jsonb, 'live', 'runtime', NULL),
             ('16497-org', '16497-main', 'cpt_sup_mid', 'cpt_sup_mid', 'cs_core:topics', 'ml-mid', 'ML Mid', '[]'::jsonb, 'superseded', 'runtime', 'cpt_sup_live'),
             ('16497-org', '16497-main', 'cpt_sup_old', 'cpt_sup_old', 'cs_core:topics', 'legacy-ml', 'Legacy ML', '[]'::jsonb, 'superseded', 'runtime', 'cpt_sup_mid'),
             ('16497-org', '16497-main', 'cpt_sup_dangling', 'cpt_sup_dangling', 'cs_core:topics', 'dangling-sup', 'Dangling Sup', '[]'::jsonb, 'superseded', 'runtime', 'cpt_nonexistent'),
             ('16497-org', '16497-main', 'cpt_sup_draft_tgt', 'cpt_sup_draft_tgt', 'cs_core:topics', 'draft-target', 'Draft Target', '[]'::jsonb, 'draft', 'runtime', NULL),
             ('16497-org', '16497-main', 'cpt_sup_draft', 'cpt_sup_draft', 'cs_core:topics', 'draft-sup', 'Draft Sup', '[]'::jsonb, 'superseded', 'runtime', 'cpt_sup_draft_tgt'),
             ('16497-org', '16497-main', 'cpt_cyc_a', 'cpt_cyc_a', 'cs_core:topics', 'cycle-a', 'Cycle A', '[]'::jsonb, 'superseded', 'runtime', 'cpt_cyc_b'),
             ('16497-org', '16497-main', 'cpt_cyc_b', 'cpt_cyc_b', 'cs_core:topics', 'cycle-b', 'Cycle B', '[]'::jsonb, 'superseded', 'runtime', 'cpt_cyc_a'),
             ('16497-org', '16497-main', 'cpt_nlp_pack', 'cpt_nlp_pack', 'cs_core:topics', 'nlp', 'Natural Language Processing', '[]'::jsonb, 'live', 'pack', NULL),
             ('16497-org', '16497-main', 'cpt_greek_runtime', 'cpt_greek_runtime', 'cs_core:topics', 'greek-topic', 'ΟΣ', '[]'::jsonb, 'live', 'runtime', NULL)
      ON CONFLICT DO NOTHING;

    -- Points on 16497-main, 16497-custom, 16497-empty
    INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
      VALUES ('16497-org', '16497-main', 'Point', 'pt-ws'),
             ('16497-org', '16497-main', 'Point', 'pt-dirty'),
             ('16497-org', '16497-main', 'Point', 'pt-nonarray-obj'),
             ('16497-org', '16497-main', 'Point', 'pt-nonarray-str'),
             ('16497-org', '16497-main', 'Point', 'pt-null'),
             ('16497-org', '16497-main', 'Point', 'pt-reuse'),
             ('16497-org', '16497-main', 'Point', 'pt-alias-preskos'),
             ('16497-org', '16497-main', 'Point', 'pt-post-skos'),
             ('16497-org', '16497-main', 'Point', 'pt-unicode'),
             ('16497-org', '16497-custom', 'Point', 'pt-custom'),
             ('16497-org', '16497-empty', 'Point', 'pt-empty')
      ON CONFLICT DO NOTHING;
    INSERT INTO public.point (org_id, graph_id, node_key, id, content, tags)
      VALUES
        ('16497-org', '16497-main', 'pt-ws', 'pt-ws', 'ws',
         jsonb_build_array(E'  AI\u00a0Safety\t', E'\u3000ai   safety\n', E'\u2003Data\u202fOps\u205f')),
        ('16497-org', '16497-main', 'pt-dirty', 'pt-dirty', 'dirty',
         jsonb_build_array('', E' \t\r\n\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u200a\u2028\u2029\u202f\u205f\u3000', 123, true, NULL, '{"k":1}'::jsonb, '["nested"]'::jsonb, 'Clean Tag')),
        ('16497-org', '16497-main', 'pt-nonarray-obj', 'pt-nonarray-obj', 'obj', '{"not":"array"}'::jsonb),
        ('16497-org', '16497-main', 'pt-nonarray-str', 'pt-nonarray-str', 'str', '"scalar"'::jsonb),
        ('16497-org', '16497-main', 'pt-null', 'pt-null', 'null', NULL),
        ('16497-org', '16497-main', 'pt-reuse', 'pt-reuse', 'reuse',
         '["Existing-Topic", "  existing-topic  ", "LEGACY-ML", "dangling-sup", "draft-sup", "cycle-a"]'::jsonb),
        ('16497-org', '16497-main', 'pt-alias-preskos', 'pt-alias-preskos', 'alias-preskos',
         '["ML", "Natural Language Processing"]'::jsonb),
        ('16497-org', '16497-main', 'pt-post-skos', 'pt-post-skos', 'post-skos',
         '["ML", "Natural Language Processing", "Arbiter Alias"]'::jsonb),
        ('16497-org', '16497-main', 'pt-unicode', 'pt-unicode', 'unicode',
         '["ΟΣ", "İstanbul", "ΟΔΟΣ", "İΣ", "中Σ", "Ⓐ", "A\u0301\u0302\u03A3"]'::jsonb),
        ('16497-org', '16497-custom', 'pt-custom', 'pt-custom', 'custom', '["Custom Tag"]'::jsonb),
        ('16497-org', '16497-empty', 'pt-empty', 'pt-empty', 'empty', '["", "   "]'::jsonb)
      ON CONFLICT DO NOTHING;
    -- Post-SKOS Point already carries its live-resolved TAGGED edges (including an arbiter-aliased label).
    INSERT INTO public.relation (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
      VALUES ('16497-org', '16497-main', 'TAGGED', 'Point', 'pt-post-skos', 'Concept', 'cpt_sup_live', 0, '{}'::jsonb),
             ('16497-org', '16497-main', 'TAGGED', 'Point', 'pt-post-skos', 'Concept', 'cpt_nlp_pack', 0, '{}'::jsonb)
      ON CONFLICT DO NOTHING;
  `);

  const runBackfill = async () => {
    await db.exec('BEGIN');
    await db.exec(backfillSql);
    await db.exec('COMMIT');
  };
  await runBackfill();

  const pyTags = JSON.parse(execFileSync(
    'python3',
    ['-c', `import json, sys; sys.path.insert(0, sys.argv[1]); from tortoise.ids import deterministic_tag_id, normalize_tag_name; keys = sys.argv[2:]; print(json.dumps({k: {"id": deterministic_tag_id(k), "norm": normalize_tag_name(k)} for k in keys}))`,
     REPO_ROOT, '  AI\u00a0Safety\t', '\u2003Data\u202fOps\u205f', 'Clean Tag', 'Existing-Topic', 'Custom Tag', 'ΟΣ', 'İstanbul', 'ΟΔΟΣ', 'İΣ', '中Σ', 'Ⓐ', 'A\u0301\u0302\u03A3'],
    { encoding: 'utf8' },
  ));
  const aiId = pyTags['  AI\u00a0Safety\t'].id;
  const dataOpsId = pyTags['\u2003Data\u202fOps\u205f'].id;
  const cleanId = pyTags['Clean Tag'].id;
  const existingDetId = pyTags['Existing-Topic'].id;
  const customTagId = pyTags['Custom Tag'].id;
  const greekId = pyTags['ΟΣ'].id;
  const istanbulId = pyTags['İstanbul'].id;
  const odosId = pyTags['ΟΔΟΣ'].id;
  const istanbulSigmaId = pyTags['İΣ'].id;
  const cjkSigmaId = pyTags['中Σ'].id;
  const circledAId = pyTags['Ⓐ'].id;
  const multiIgnorableId = pyTags['A\u0301\u0302\u03A3'].id;

  const snapshot16497 = async () => ({
    schemes: (await db.query(
      `SELECT graph_id, id, slug FROM public.concept_scheme WHERE org_id = '16497-org' ORDER BY graph_id, id`
    )).rows,
    identities: (await db.query(
      `SELECT graph_id, node_key FROM public.node_identity WHERE org_id = '16497-org' AND node_label = 'Concept' ORDER BY graph_id, node_key`
    )).rows,
    concepts: (await db.query(
      `SELECT graph_id, node_key, scheme_id, slug, pref_label, status, origin FROM public.concept WHERE org_id = '16497-org' ORDER BY graph_id, node_key`
    )).rows,
    relations: (await db.query(
      `SELECT graph_id, src_key, tgt_key FROM public.relation WHERE org_id = '16497-org' AND rel_type = 'TAGGED' ORDER BY graph_id, src_key, tgt_key`
    )).rows,
  });

  const first16497 = await snapshot16497();
  // Untagged graph must not get a scheme; custom graph keeps its custom scheme id.
  if (JSON.stringify(first16497.schemes) !== JSON.stringify([
    { graph_id: '16497-custom', id: 'cs_custom_topics', slug: 'core:topics' },
    { graph_id: '16497-main', id: 'cs_core:topics', slug: 'core:topics' },
  ])) {
    throw new Error(`unexpected schemes: ${JSON.stringify(first16497.schemes)}`);
  }
  // Zero orphan node_identity rows: existingDetId must NOT be in node_identity.
  const mainIdentityKeys = first16497.identities
    .filter((r) => r.graph_id === '16497-main')
    .map((r) => r.node_key);
  if (mainIdentityKeys.includes(existingDetId)) {
    throw new Error(`orphan deterministic node_identity ${existingDetId} created for existing runtime ULID Concept`);
  }
  const conceptKeySet = new Set(first16497.concepts.map((r) => `${r.graph_id}:${r.node_key}`));
  for (const row of first16497.identities) {
    if (!conceptKeySet.has(`${row.graph_id}:${row.node_key}`)) {
      throw new Error(`orphan Concept node_identity: ${JSON.stringify(row)}`);
    }
  }
  const expectedRelations16497 = [
    { graph_id: '16497-custom', src_key: 'pt-custom', tgt_key: customTagId },
    { graph_id: '16497-main', src_key: 'pt-alias-preskos', tgt_key: 'cpt_nlp_pack' },
    { graph_id: '16497-main', src_key: 'pt-alias-preskos', tgt_key: 'cpt_sup_live' },
    { graph_id: '16497-main', src_key: 'pt-dirty', tgt_key: cleanId },
    { graph_id: '16497-main', src_key: 'pt-post-skos', tgt_key: 'cpt_nlp_pack' },
    { graph_id: '16497-main', src_key: 'pt-post-skos', tgt_key: 'cpt_sup_live' },
    { graph_id: '16497-main', src_key: 'pt-reuse', tgt_key: 'cpt_18f0a1b2c3-ulidruntime1' },
    { graph_id: '16497-main', src_key: 'pt-reuse', tgt_key: 'cpt_cyc_a' },
    { graph_id: '16497-main', src_key: 'pt-reuse', tgt_key: 'cpt_sup_dangling' },
    { graph_id: '16497-main', src_key: 'pt-reuse', tgt_key: 'cpt_sup_draft' },
    { graph_id: '16497-main', src_key: 'pt-reuse', tgt_key: 'cpt_sup_live' },
    { graph_id: '16497-main', src_key: 'pt-unicode', tgt_key: 'cpt_greek_runtime' },
    { graph_id: '16497-main', src_key: 'pt-unicode', tgt_key: istanbulId },
    { graph_id: '16497-main', src_key: 'pt-unicode', tgt_key: odosId },
    { graph_id: '16497-main', src_key: 'pt-unicode', tgt_key: istanbulSigmaId },
    { graph_id: '16497-main', src_key: 'pt-unicode', tgt_key: cjkSigmaId },
    { graph_id: '16497-main', src_key: 'pt-unicode', tgt_key: circledAId },
    { graph_id: '16497-main', src_key: 'pt-unicode', tgt_key: multiIgnorableId },
    { graph_id: '16497-main', src_key: 'pt-ws', tgt_key: aiId },
    { graph_id: '16497-main', src_key: 'pt-ws', tgt_key: dataOpsId },
  ].sort((a, b) =>
    `${a.graph_id}:${a.src_key}:${a.tgt_key}`.localeCompare(`${b.graph_id}:${b.src_key}:${b.tgt_key}`));
  // Post-SKOS aliased / prefLabel tags must not spawn duplicate Concepts.
  const mainSlugs = new Set(first16497.concepts.filter((r) => r.graph_id === '16497-main').map((r) => r.slug));
  for (const forbidden of ['ml', 'natural language processing', 'arbiter alias', 'ος', 'οσ']) {
    if (mainSlugs.has(forbidden)) {
      throw new Error(`backfill created duplicate Concept slug ${JSON.stringify(forbidden)} for aliased/post-SKOS tag`);
    }
  }
  if (mainIdentityKeys.includes(greekId)) {
    throw new Error(`backfill minted deterministic Greek Concept ${greekId} despite an existing Python-normalized match`);
  }
  for (const raw of ['İstanbul', 'ΟΔΟΣ', 'İΣ', '中Σ', 'Ⓐ', 'A\u0301\u0302\u03A3']) {
    const expected = pyTags[raw];
    const row = first16497.concepts.find((r) =>
      r.graph_id === '16497-main' && r.node_key === expected.id);
    if (!row) {
      throw new Error(`backfill did not mint the Python-normalized Concept ${expected.id} for ${JSON.stringify(raw)}`);
    }
    if (row.slug !== expected.norm) {
      throw new Error(`SQL/Python normalization mismatch for ${JSON.stringify(raw)}: got slug ${JSON.stringify(row.slug)}, expected ${JSON.stringify(expected.norm)}`);
    }
  }
  if (JSON.stringify(first16497.relations) !== JSON.stringify(expectedRelations16497)) {
    throw new Error(`TAGGED relations mismatch:\n  got:      ${JSON.stringify(first16497.relations)}\n  expected: ${JSON.stringify(expectedRelations16497)}`);
  }

  // Re-running the backfill migration is 100% idempotent.
  await runBackfill();
  const second16497 = await snapshot16497();
  if (JSON.stringify(second16497) !== JSON.stringify(first16497)) {
    throw new Error('re-running 20261216235959_record_skos_topics_backfill.sql changed database state');
  }

  await db.exec(`
    DELETE FROM public.graphs WHERE org_id = '16497-org';
    DELETE FROM public.organizations WHERE id = '16497-org';
  `);
  console.log('✓ #16497: pre-SKOS public.point.tags backfills core:topics Concepts and TAGGED relations with Python deterministic_tag_id parity, zero orphan node_identity rows, runtime ULID reuse, superseded_by resolution, and 100% idempotency');
} catch (e) {
  console.error(`✗ #16497 TOPICS BACKFILL DRILL FAILED:\n  ${e.message.split('\n').slice(0, 12).join('\n  ')}`);
  process.exit(1);
}

// ── #16552: EntityLinked op="unlink" deletes the concrete relation row ─────
//
try {
  const tenant = ['16552-org', '16552-graph'];
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('16552-org', '16552-org', 'org_16552-org');
    INSERT INTO public.graphs (id, org_id, name, namespace)
      VALUES ('16552-graph', '16552-org', '16552-graph',
              'org_16552-org_16552-graph');
  `);
  const fixture = join(HERE, '..', 'fixtures', 'record_projection_journal.jsonl');
  const modulePath = join(REPO_ROOT, 'tortoise', 'record_projection.py');
  const emitted = JSON.parse(execFileSync(
    'python3', ['-c', PROJECTION_PY, modulePath, fixture, ...tenant],
    { encoding: 'utf8' },
  ));
  const applyPlan = async (plan) => {
    await db.exec('BEGIN');
    for (const statement of plan) {
      await db.query(statement.sql, statement.params);
    }
    await db.exec('COMMIT');
  };
  await applyPlan(emitted.plan);
  const readEdge = async () => db.query(
    `SELECT count(*) AS n FROM public.relation
      WHERE org_id = $1 AND graph_id = $2 AND rel_type = 'aboutObject'
        AND src_label = 'Point' AND src_key = 'p1'
        AND tgt_label = 'Object' AND tgt_key = 'o1'`,
    tenant);
  if (Number((await readEdge()).rows[0].n) !== 1) {
    throw new Error('precondition: the fixture did not land the p1->o1 edge');
  }
  const unlinkFile = join(tmpdir(), `16552-unlink-${process.pid}.jsonl`);
  const writeUnlink = (targetId) => writeFileSync(unlinkFile,
    `${JSON.stringify({
      type: 'EntityLinked', ts: '2026-12-16T00:00:00Z',
      projection_version: 2, id: 'p1', source_label: 'Point',
      source_id: 'p1', target_label: 'Object', target_id: targetId,
      edge_type: 'aboutObject', op: 'unlink',
    })}\n`);
  writeUnlink('o1');
  const unlink = JSON.parse(execFileSync(
    'python3', ['-c', PROJECTION_PY, modulePath, unlinkFile, ...tenant],
    { encoding: 'utf8' },
  ));
  if (!unlink.plan.some((x) => x.sql.startsWith('DELETE FROM public.relation'))) {
    throw new Error('EntityLinked op=unlink emitted no relation DELETE');
  }
  await applyPlan(unlink.plan);
  if (Number((await readEdge()).rows[0].n) !== 0) {
    throw new Error('EntityLinked op=unlink did not delete the p1->o1 relation row');
  }
  // An absent endpoint is a 0-row SQL no-op: it must not raise or delete another row.
  const beforeAbsent = await db.query(
    `SELECT count(*) AS n FROM public.relation
      WHERE org_id = $1 AND graph_id = $2`, tenant);
  writeUnlink('no-such-object');
  const absent = JSON.parse(execFileSync(
    'python3', ['-c', PROJECTION_PY, modulePath, unlinkFile, ...tenant],
    { encoding: 'utf8' },
  ));
  await applyPlan(absent.plan);
  const afterAbsent = await db.query(
    `SELECT count(*) AS n FROM public.relation
      WHERE org_id = $1 AND graph_id = $2`, tenant);
  if (Number(afterAbsent.rows[0].n) !== Number(beforeAbsent.rows[0].n)) {
    throw new Error('an absent-endpoint EntityLinked unlink changed the relation count');
  }
  unlinkSync(unlinkFile);
  console.log('✓ #16552: EntityLinked op=unlink deletes the concrete relation row; absent endpoint is a no-op');
} catch (e) {
  console.error(`✗ #16552 EntityLinked unlink FAILED:\n  ${e.message.split('\n').slice(0, 6).join('\n  ')}`);
  process.exit(1);
}

// ── #16575: Analytic-feed staging least privilege, atomic RPC prefix/generation
//    gating, and tombstone survival across connector delete/reconnect ─────────
try {
  await db.exec(`
    INSERT INTO public.organizations (id, name, graph_name)
      VALUES ('16575-org', '16575-org', 'org_16575-org');
  `);

  // 1. Source type slug check: accepts valid provider-neutral slug, rejects invalid
  const connRes = await db.query(`
    INSERT INTO public.connectors
      (org_id, source_type, graph_id, admission_scope, config_generation, logical_source_key)
    VALUES ('16575-org', 'synthetic_feed', 'graph-16575', 'org:default', 1, 'synthetic_feed:acct_1')
    RETURNING id, config_generation, logical_source_key
  `);
  const conn1 = connRes.rows[0].id;

  let badSlugRejected = false;
  try {
    await db.exec(`
      INSERT INTO public.connectors (org_id, source_type)
      VALUES ('16575-org', 'Bad-Slug!')
    `);
  } catch {
    badSlugRejected = true;
  }
  if (!badSlugRejected) {
    throw new Error('connectors_source_type_slug_check failed to reject invalid slug');
  }

  // 2. Least-privilege grants: anon and authenticated have ZERO SELECT/INSERT/EXECUTE
  for (const tbl of [
    'public.connector_snapshot_runs',
    'public.connector_snapshot_rows',
    'public.connector_erasure_tombstones',
  ]) {
    for (const role of ['anon', 'authenticated']) {
      const priv = await db.query(
        `SELECT has_table_privilege($1, $2, 'SELECT') AS can_sel,
                has_table_privilege($1, $2, 'INSERT') AS can_ins`,
        [role, tbl],
      );
      if (priv.rows[0].can_sel || priv.rows[0].can_ins) {
        throw new Error(`${role} must have ZERO privileges on ${tbl}`);
      }
    }
  }
  for (const col of ['sync_cursor', 'last_error', 'graph_id', 'admission_scope', 'logical_source_key']) {
    const colPriv = await db.query(
      `SELECT has_column_privilege('authenticated', 'public.connectors', $1, 'SELECT') AS can_sel`,
      [col],
    );
    if (colPriv.rows[0].can_sel) {
      throw new Error(`authenticated must NOT have SELECT on public.connectors.${col}`);
    }
  }
  for (const role of ['anon', 'authenticated']) {
    for (const sig of [
      'public.complete_connector_snapshot_run(uuid,text,uuid,integer,jsonb)',
      'public.fail_connector_snapshot_run(text,uuid,uuid,integer,text)',
      'public.renew_oauth_org_and_connector(text,text,text,text,text,jsonb,text,text,text,integer)',
    ]) {
      const fnPriv = await db.query(
        `SELECT has_function_privilege($1, $2, 'EXECUTE') AS can_exec`,
        [role, sig],
      );
      if (fnPriv.rows[0].can_exec) {
        throw new Error(`${role} must NOT have EXECUTE on ${sig}`);
      }
    }
  }

  // Verify authenticated actually receives permission denied on SELECT for
  // ALL THREE staging/tombstone tables AND restricted connectors columns.
  for (const tbl of [
    'public.connector_snapshot_runs',
    'public.connector_snapshot_rows',
    'public.connector_erasure_tombstones',
  ]) {
    let authDenied = false;
    try {
      await db.exec(`BEGIN; SET LOCAL ROLE authenticated; SELECT count(*) FROM ${tbl}; COMMIT;`);
    } catch {
      authDenied = true;
      await db.exec('ROLLBACK;');
    }
    if (!authDenied) {
      throw new Error(`authenticated role was able to SELECT ${tbl}`);
    }
  }
  let connColDenied = false;
  try {
    await db.exec(`BEGIN; SET LOCAL ROLE authenticated; SELECT sync_cursor FROM public.connectors; COMMIT;`);
  } catch {
    connColDenied = true;
    await db.exec('ROLLBACK;');
  }
  if (!connColDenied) {
    throw new Error('authenticated role was able to SELECT public.connectors.sync_cursor');
  }
  // Safe columns on connectors remain readable by authenticated (20260922000001_connectors.sql parity)
  await db.exec(`BEGIN; SET LOCAL ROLE authenticated; SELECT count(id), count(config), count(sync_status) FROM public.connectors; COMMIT;`);

  // Unknown run_id FK violation (23503) on connector_snapshot_rows
  let fkCode = null;
  try {
    await db.query(`
      INSERT INTO public.connector_snapshot_rows
        (run_id, org_id, connector_id, provider, entity_kind, external_coordinate, effective_at)
      VALUES ('00000000-0000-4000-8000-000000000099', '16575-org', $1, 'synthetic_feed', 'customer', 'cust_fk', now())
    `, [conn1]);
  } catch (err) {
    fkCode = err.code;
  }
  if (fkCode !== '23503') {
    throw new Error(`expected 23503 FK error for unknown run_id, got ${fkCode}`);
  }

  // 3. Atomic RPC: generation fence + failed/running gap gating + simultaneous retry + non-clobber
  const r1 = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z', 'hash-1', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;

  const r2 = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-02T00:00:00Z', '2026-12-03T00:00:00Z', 'hash-2', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;

  // Stale generation refused without mutating run or connector
  const staleRes = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 99, '{"page": 2}'::jsonb) AS res`,
    [r2, conn1],
  )).rows[0].res;
  if (staleRes.committed !== false || staleRes.reason !== 'stale_config_generation') {
    throw new Error(`expected stale_config_generation, got ${JSON.stringify(staleRes)}`);
  }

  // Mark Window 1 failed -> Window 2 commits cleanly WITHOUT advancing cursor across the failed gap
  const failR1 = (await db.query(
    `SELECT public.fail_connector_snapshot_run('16575-org', $1, $2, 1, 'upstream 503') AS res`,
    [conn1, r1],
  )).rows[0].res;
  if (!failR1.failed || !failR1.connector_marked_error) {
    throw new Error(`expected failed=true, got ${JSON.stringify(failR1)}`);
  }
  const commitFailedRes = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"window": 1}'::jsonb) AS res`,
    [r1, conn1],
  )).rows[0].res;
  if (commitFailedRes.committed !== false || commitFailedRes.reason !== 'invalid_run_status') {
    throw new Error(`expected invalid_run_status committing failed run, got ${JSON.stringify(commitFailedRes)}`);
  }

  const gapRes = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"window": 2}'::jsonb) AS res`,
    [r2, conn1],
  )).rows[0].res;
  if (gapRes.committed !== true || gapRes.cursor_advanced !== false || gapRes.reason !== 'earlier_incomplete_run') {
    throw new Error(`expected earlier_incomplete_run across failed r1, got ${JSON.stringify(gapRes)}`);
  }
  const connAfterGap = (await db.query(
    `SELECT sync_status, sync_cursor FROM public.connectors WHERE id = $1`,
    [conn1],
  )).rows[0];
  if (connAfterGap.sync_status === 'completed' || connAfterGap.sync_cursor !== null) {
    throw new Error(`cursor/status advanced across gap: ${JSON.stringify(connAfterGap)}`);
  }

  // Late fail_run against already-committed r2 must be refused cleanly
  const lateFailR2 = (await db.query(
    `SELECT public.fail_connector_snapshot_run('16575-org', $1, $2, 1, 'forged fail') AS res`,
    [conn1, r2],
  )).rows[0].res;
  if (lateFailR2.failed !== false || lateFailR2.reason !== 'invalid_run_status') {
    throw new Error(`fail_run clobbered committed r2: ${JSON.stringify(lateFailR2)}`);
  }

  // Simultaneous retries of Window 1 (one wins & commits while duplicate stays 'running'):
  // failed r1 AND running r1_dup must NOT permanently stall cursor once Window 1 has a committed replacement!
  const r1Retry = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z', 'hash-1r', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;
  await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z', 'hash-1d', 'running')
  `, [conn1]);

  const closeRes = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"window": 1}'::jsonb) AS res`,
    [r1Retry, conn1],
  )).rows[0].res;
  if (closeRes.committed !== true || closeRes.cursor_advanced !== true) {
    throw new Error(`expected cursor advance on retry gap close, got ${JSON.stringify(closeRes)}`);
  }
  const connAfterClose = (await db.query(
    `SELECT sync_status, sync_cursor, last_error FROM public.connectors WHERE id = $1`,
    [conn1],
  )).rows[0];
  if (connAfterClose.sync_status !== 'completed' || connAfterClose.sync_cursor?.window !== 2 || connAfterClose.last_error !== null) {
    throw new Error(`expected contiguous frontier cursor window=2 and cleared error, got ${JSON.stringify(connAfterClose)}`);
  }

  // Pending 'running' earlier window blocks cursor advance, and late fail_run on it
  // does NOT clobber connector sync_status/last_error when a newer window already committed.
  const rRunEarly = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-03T00:00:00Z', '2026-12-04T00:00:00Z', 'hash-re', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;
  const rRunLater = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-04T00:00:00Z', '2026-12-05T00:00:00Z', 'hash-rl', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;

  const runningGapRes = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"window": 4}'::jsonb) AS res`,
    [rRunLater, conn1],
  )).rows[0].res;
  if (runningGapRes.committed !== true || runningGapRes.cursor_advanced !== false || runningGapRes.reason !== 'earlier_incomplete_run') {
    throw new Error(`expected earlier_incomplete_run across running rRunEarly, got ${JSON.stringify(runningGapRes)}`);
  }
  const lateFailEarlyRes = (await db.query(
    `SELECT public.fail_connector_snapshot_run('16575-org', $1, $2, 1, 'late-fail-after-later-commit') AS res`,
    [conn1, rRunEarly],
  )).rows[0].res;
  if (lateFailEarlyRes.failed !== true || lateFailEarlyRes.connector_marked_error !== false) {
    throw new Error(`expected failed=true, connector_marked_error=false, got ${JSON.stringify(lateFailEarlyRes)}`);
  }
  const connAfterLateFail = (await db.query(
    `SELECT sync_status, last_error, sync_cursor FROM public.connectors WHERE id = $1`,
    [conn1],
  )).rows[0];
  if (connAfterLateFail.sync_status === 'error' || connAfterLateFail.last_error !== null || connAfterLateFail.sync_cursor?.window !== 2) {
    throw new Error(`late fail_run clobbered connector state: ${JSON.stringify(connAfterLateFail)}`);
  }
  const rRunEarlyRetry = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-03T00:00:00Z', '2026-12-04T00:00:00Z', 'hash-rer', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;
  const closeRunningGap = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"window": 3}'::jsonb) AS res`,
    [rRunEarlyRetry, conn1],
  )).rows[0].res;
  if (closeRunningGap.committed !== true || closeRunningGap.cursor_advanced !== true || closeRunningGap.sync_cursor?.window !== 4) {
    throw new Error(`expected frontier advance to window=4, got ${JSON.stringify(closeRunningGap)}`);
  }

  // 4. Tombstone trigger + cursor suffix/frontier checks + disconnect/reconnect survival + OAuth atomic RPC
  await db.query(`
    INSERT INTO public.connector_erasure_tombstones
      (org_id, connector_id, logical_source_key, external_coordinate, reason)
    VALUES ('16575-org', $1, 'synthetic_feed:acct_1', 'cust_1', 'gdpr_erasure'),
           ('16575-org', $1, 'synthetic_feed:acct_1', 'synthetic_feed:acct_1:cust_suf1', 'gdpr_erasure')
  `, [conn1]);

  // Trigger rejects staging row for 'cust_1' (P0001) while allowing 'cust_10'
  let trigCode = null;
  try {
    await db.query(`
      INSERT INTO public.connector_snapshot_rows
        (run_id, org_id, connector_id, provider, entity_kind, external_coordinate, effective_at)
      VALUES ($1, '16575-org', $2, 'synthetic_feed', 'customer', 'cust_1', now())
    `, [r1Retry, conn1]);
  } catch (err) {
    trigCode = err.code;
  }
  if (trigCode !== 'P0001') {
    throw new Error(`expected P0001 trigger refusal on tombstoned cust_1, got ${trigCode}`);
  }
  await db.query(`
    INSERT INTO public.connector_snapshot_rows
      (run_id, org_id, connector_id, provider, entity_kind, external_coordinate, effective_at)
    VALUES ($1, '16575-org', $2, 'synthetic_feed', 'customer', 'cust_10', now())
  `, [r1Retry, conn1]);

  // Checkpoint boundary rejects tombstoned token 'cust_1' and ':'-suffix 'cust_suf1' in cursor, allows 'cust_10'/'cust_suf10'
  const r3 = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-05T00:00:00Z', '2026-12-06T00:00:00Z', 'hash-3', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;
  const badCursorCommit = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"last": "cust_1"}'::jsonb) AS res`,
    [r3, conn1],
  )).rows[0].res;
  if (badCursorCommit.committed !== false || badCursorCommit.reason !== 'erased_cursor_tombstoned') {
    throw new Error(`expected erased_cursor_tombstoned, got ${JSON.stringify(badCursorCommit)}`);
  }
  const badSuffixCommit = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"starting_after": "cust_suf1"}'::jsonb) AS res`,
    [r3, conn1],
  )).rows[0].res;
  if (badSuffixCommit.committed !== false || badSuffixCommit.reason !== 'erased_cursor_tombstoned') {
    throw new Error(`expected erased_cursor_tombstoned on ':' suffix, got ${JSON.stringify(badSuffixCommit)}`);
  }
  const okSuffixCommit = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"starting_after": "cust_suf10"}'::jsonb) AS res`,
    [r3, conn1],
  )).rows[0].res;
  if (okSuffixCommit.committed !== true || okSuffixCommit.cursor_advanced !== true) {
    throw new Error(`cust_suf1 tombstone false-matched cust_suf10 cursor: ${JSON.stringify(okSuffixCommit)}`);
  }

  // Frontier cursor tombstone check: previously-committed later window carrying newly-tombstoned suffix
  // blocks advancing earlier window into connectors.sync_cursor and restores earlier run status to 'running'.
  const r4Early = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-06T00:00:00Z', '2026-12-07T00:00:00Z', 'hash-4e', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;
  const r4Later = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-07T00:00:00Z', '2026-12-08T00:00:00Z', 'hash-4l', 'running')
    RETURNING run_id
  `, [conn1])).rows[0].run_id;
  const laterPreTombstone = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"starting_after": "cust_frontier1"}'::jsonb) AS res`,
    [r4Later, conn1],
  )).rows[0].res;
  if (laterPreTombstone.committed !== true || laterPreTombstone.cursor_advanced !== false) {
    throw new Error(`expected laterPreTombstone blocked behind r4Early, got ${JSON.stringify(laterPreTombstone)}`);
  }
  await db.query(`
    INSERT INTO public.connector_erasure_tombstones
      (org_id, connector_id, logical_source_key, external_coordinate, reason)
    VALUES ('16575-org', $1, 'synthetic_feed:acct_1', 'synthetic_feed:acct_1:cust_frontier1', 'gdpr_erasure')
  `, [conn1]);
  const blockedFrontier = (await db.query(
    `SELECT public.complete_connector_snapshot_run($1, '16575-org', $2, 1, '{"starting_after": "cust_clean"}'::jsonb) AS res`,
    [r4Early, conn1],
  )).rows[0].res;
  if (blockedFrontier.committed !== false || blockedFrontier.reason !== 'erased_cursor_tombstoned') {
    throw new Error(`expected v_frontier_cursor tombstone refusal, got ${JSON.stringify(blockedFrontier)}`);
  }
  const r4EarlyRow = (await db.query(
    `SELECT status FROM public.connector_snapshot_runs WHERE run_id = $1`,
    [r4Early],
  )).rows[0];
  if (r4EarlyRow.status !== 'running') {
    throw new Error(`expected r4Early status restored to running, got ${JSON.stringify(r4EarlyRow)}`);
  }

  // OAuth atomic RPC CAS conflict leaves BOTH organizations and connectors unchanged
  await db.query(`UPDATE public.organizations SET github_token_enc = 'tok-orig', github_org = 'orig-gh' WHERE id = '16575-org'`);
  const casConflict = (await db.query(`
    SELECT public.renew_oauth_org_and_connector(
      '16575-org', 'tok-forged', 'forged-gh', 'synthetic_feed', 'cred-forged',
      '{"rotated": true}'::jsonb, 'graph-16575', 'org:default', 'synthetic_feed:acct_1', 99
    ) AS res
  `)).rows[0].res;
  if (casConflict.ok !== false || casConflict.reason !== 'stale_config_generation') {
    throw new Error(`expected OAuth stale_config_generation, got ${JSON.stringify(casConflict)}`);
  }
  const orgUnchanged = (await db.query(`SELECT github_token_enc, github_org FROM public.organizations WHERE id = '16575-org'`)).rows[0];
  if (orgUnchanged.github_token_enc !== 'tok-orig' || orgUnchanged.github_org !== 'orig-gh') {
    throw new Error(`organizations mutated on CAS conflict: ${JSON.stringify(orgUnchanged)}`);
  }
  // Valid OAuth rotation bumps gen -> 2 and resets sync_cursor/last_error/sync_status atomically
  const oauthOk = (await db.query(`
    SELECT public.renew_oauth_org_and_connector(
      '16575-org', 'tok-new', 'new-gh', 'synthetic_feed', 'cred-new',
      '{"rotated": true}'::jsonb, 'graph-16575', 'org:default', 'synthetic_feed:acct_1', 1
    ) AS res
  `)).rows[0].res;
  if (oauthOk.ok !== true || oauthOk.action !== 'rotated' || oauthOk.connector?.config_generation !== 2 || oauthOk.connector?.sync_cursor !== null) {
    throw new Error(`OAuth atomic rotation mismatch: ${JSON.stringify(oauthOk)}`);
  }
  const orgUpdated = (await db.query(`SELECT github_token_enc, github_org FROM public.organizations WHERE id = '16575-org'`)).rows[0];
  if (orgUpdated.github_token_enc !== 'tok-new' || orgUpdated.github_org !== 'new-gh') {
    throw new Error(`organizations not updated atomically on OAuth rotation: ${JSON.stringify(orgUpdated)}`);
  }

  await db.query(`DELETE FROM public.connectors WHERE id = $1`, [conn1]);

  const surviving = (await db.query(`
    SELECT connector_id, logical_source_key, external_coordinate
      FROM public.connector_erasure_tombstones
     WHERE org_id = '16575-org' AND logical_source_key = 'synthetic_feed:acct_1'
     ORDER BY external_coordinate
  `)).rows;
  const survivingCoords = surviving.map((r) => r.external_coordinate);
  if (
    surviving.length !== 3
    || surviving.some((r) => r.connector_id !== null)
    || !survivingCoords.includes('cust_1')
    || !survivingCoords.includes('synthetic_feed:acct_1:cust_suf1')
  ) {
    throw new Error(`tombstones did not survive connector delete cleanly: ${JSON.stringify(surviving)}`);
  }

  // Reconnect under new connector_id with same logical_source_key; duplicate tombstone still raises 23505
  const conn2 = (await db.query(`
    INSERT INTO public.connectors
      (org_id, source_type, graph_id, admission_scope, config_generation, logical_source_key)
    VALUES ('16575-org', 'synthetic_feed', 'graph-16575', 'org:default', 1, 'synthetic_feed:acct_1')
    RETURNING id
  `)).rows[0].id;
  let dupCode = null;
  try {
    await db.query(`
      INSERT INTO public.connector_erasure_tombstones
        (org_id, connector_id, logical_source_key, external_coordinate)
      VALUES ('16575-org', $1, 'synthetic_feed:acct_1', 'cust_1')
    `, [conn2]);
  } catch (err) {
    dupCode = err.code;
  }
  if (dupCode !== '23505') {
    throw new Error(`expected 23505 on duplicate logical_source_key tombstone after reconnect, got ${dupCode}`);
  }

  // Stale-generation fail_connector_snapshot_run marks matching old-gen running run failed without touching bumped connector.
  const staleRunId = (await db.query(`
    INSERT INTO public.connector_snapshot_runs
      (org_id, graph_id, connector_id, config_generation, provider,
       period_start, period_end, payload_hash, status)
    VALUES ('16575-org', 'graph-16575', $1, 1, 'synthetic_feed',
            '2026-12-05T00:00:00Z', '2026-12-06T00:00:00Z', 'hash-stale-fail', 'running')
    RETURNING run_id
  `, [conn2])).rows[0].run_id;
  await db.query(
    `UPDATE public.connectors SET config_generation = 2, sync_status = 'idle', last_error = NULL WHERE id = $1`,
    [conn2],
  );
  const forgedFail = (await db.query(
    `SELECT public.fail_connector_snapshot_run('16575-org', $1, $2, 99, 'forged') AS res`,
    [conn2, staleRunId],
  )).rows[0].res;
  if (forgedFail.failed !== false || forgedFail.reason !== 'stale_config_generation') {
    throw new Error(`expected forged fail_connector_snapshot_run rejected, got ${JSON.stringify(forgedFail)}`);
  }
  const staleFailRes = (await db.query(
    `SELECT public.fail_connector_snapshot_run('16575-org', $1, $2, 1, 'gen-bumped') AS res`,
    [conn2, staleRunId],
  )).rows[0].res;
  if (
    staleFailRes.failed !== true
    || staleFailRes.connector_marked_error !== false
    || staleFailRes.stale_config_generation !== true
    || staleFailRes.reason !== 'stale_config_generation'
    || staleFailRes.actual_config_generation !== 2
  ) {
    throw new Error(`expected stale-gen cleanup without connector mutation, got ${JSON.stringify(staleFailRes)}`);
  }
  const staleRunAfter = (await db.query(
    `SELECT status, error_summary FROM public.connector_snapshot_runs WHERE run_id = $1`,
    [staleRunId],
  )).rows[0];
  const conn2After = (await db.query(
    `SELECT config_generation, sync_status, last_error FROM public.connectors WHERE id = $1`,
    [conn2],
  )).rows[0];
  if (
    staleRunAfter.status !== 'failed'
    || staleRunAfter.error_summary !== 'gen-bumped'
    || conn2After.config_generation !== 2
    || conn2After.sync_status !== 'idle'
    || conn2After.last_error !== null
  ) {
    throw new Error(`stale-gen fail_connector_snapshot_run state mismatch: run=${JSON.stringify(staleRunAfter)} conn=${JSON.stringify(conn2After)}`);
  }

  await db.exec(`
    DELETE FROM public.connector_erasure_tombstones WHERE org_id = '16575-org';
    DELETE FROM public.connectors WHERE org_id = '16575-org';
    DELETE FROM public.organizations WHERE id = '16575-org';
  `);
  console.log('✓ #16575: analytic-feed staging least-privilege grants, atomic RPC generation/prefix gating, and tombstone survival across disconnect/reconnect');
} catch (e) {
  console.error(`✗ #16575 ANALYTIC FEED STAGING DRILL FAILED:\n  ${e.message.split('\n').slice(0, 10).join('\n  ')}`);
  process.exit(1);
}


console.log('✅ ALL MIGRATIONS + BOTH TEST SUITES + SPOT CHECKS PASSED');
await db.close();
