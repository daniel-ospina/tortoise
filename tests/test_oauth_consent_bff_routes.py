"""The BFF half of the consent bridge — routes, and the wire format ACROSS both halves.

WHY THIS FILE EXISTS (#3524 §9 step 3)
--------------------------------------
Step 1 (the shared `jti` register) is proved in `tests/test_oauth_consent_jti_store.py`. This
file proves the OTHER end of the contract: the dashboard Pages Functions that MINT the
assertion, and — the point of the whole bridge — that what TypeScript mints is what Python
verifies. Two unit tests that agree with each other would not prove that; a token minted by
`consent-bridge.ts::mintConsentToken` is fed to `tortoise.consent_token.verify_consent_token`
here, so a drift in the header/payload shape, the base64url encoding, the HMAC or the key
handling is a red test rather than a dead production flow.

WHAT IS ASSERTED ABOUT THE ROUTES
  * `POST /api/consent/token` refuses without `__Host-session` (401, never 503: the #3485
    split, one layer along);
  * it refuses a request whose authorize attempt this BFF never started (403) — the token is
    bound to a RECORDED flow, not to whatever the caller put in the body;
  * it refuses an `Origin` that is not the AS origin (403) — this route is credentialed and
    host-only, so it is the one place an exact-origin allowlist is load-bearing;
  * it answers 503 — never 401 — when the signing key is unprovisioned (§2.3: no default
    secret, because a default secret is a forgeable consent);
  * `GET /api/consent/start` records the attempt, then advances to the AS authorize URL
    rebuilt from validated params; a cold browser is bounced to `/auth` with this same flow as
    the return target carrying `consent_retry=1`; and a return leg that STILL has no session is
    terminal 200 rather than a second hop.

TOOLCHAIN — same harness contract as `tests/test_oauth_session_flow_properties.py`: Node with
built-in type stripping, a resolver hook for extensionless `./x` imports, and a D1 stand-in.
The fakes substitute the STORE and the PROVIDER only; the route modules under test are the
shipped ones.

WHAT THIS FILE PINS, AND WHAT IT DOES NOT (#10487 residual)
-----------------------------------------------------------
The PRESENTATION half is now delivered (#10865 arm B): `/api/consent/start` renders a page
for every REFUSAL arm instead of raw JSON, with the status unchanged and the machine reason in
`x-consent-refusal` — `test_every_REFUSAL_arm_of_the_carriage_is_a_page_and_keeps_its_status`
enumerates ALL of them, not the four either issue names by line. Two `json(...)` returns survive on
purpose and are classified in the guard's own docstring
(`test_the_route_keeps_exactly_TWO_json_arms_and_NO_refusal_arm_left`):
the `400 invalid_request` caller error, and the terminal `200` flow state (#10865 records that as a
different contract). Under the owner-approved Option A those two arms are CONTENT-NEGOTIATED:
`Accept` preferring `text/html` returns a safe HTML page, while API/non-HTML callers keep the exact
JSON body and status byte-for-byte.

The STORE FAULT ITSELF is still unfixed, and that is a different question from its face. Which
store call raises, and why, is **not determinable from outside** (#10487's body said so; #10865
records it), so naming it honestly still needs the Pages Function logs
(`wrangler pages deployment tail`). A lane without those logs would be guessing at the store's
failure mode, so the CONDITION stays tracked OPEN on #10865 rather than guessed at — and the mint
leg (`token.ts`) legitimately keeps answering JSON for it, because that route is called by the AS
page's `fetch()` and the page — not the visitor — is its reader; the page renders the human copy
there (`showError(...)` + its retry button). #10487 (whose title names the raw-JSON arm) and its
keyless-re-entry sibling
are retired by the fold that lands this hop, so #10865 — not the closed thread — is the OPEN
home; `tortoise/oauth.py` points at it from both residual docstrings.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import urllib.parse
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tests.test_session_bridge_fragment_retention import _require_node

REPO = Path(__file__).resolve().parent.parent
FUNCTIONS = REPO / "website/apps/dashboard/functions"
CONSENT_DIR = FUNCTIONS / "api/consent"
DASHBOARD = FUNCTIONS.parent
SIGNUP_HTML = DASHBOARD / "public/signup.html"
AUTH_BOUNCE = DASHBOARD / "src/authBounce.js"

_TEST_SECRET = "test-consent-secret-0123456789abcdef"
_ISSUER = "https://app.premiselabs.co"
_AS_ORIGIN = "https://api.premiselabs.co"
_PARAMS = {
    "client_id": "client-abc",
    "redirect_uri": "https://client.example/cb",
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "code_challenge_method": "S256",
    "state": "state-xyz",
    "scope": "mcp",
}
_FLOW = {k: _PARAMS[k] for k in ("state", "client_id", "redirect_uri")}

# A `resource` (RFC 8707) audience in a NON-http scheme. It is a real destination the page could be
# talked into carrying and one the `http://`/`https://` origin assertion cannot see, which is why it
# gets its own row in the echoed-value tuple below.
_RESOURCE = "cursor://tools.internal/v1"

# The OTHER destination the origin assertion cannot see, and the reason `resource` is NOT the only
# parameter that can name one: `redirect_uri` accepts this exact shape — `consent-bridge.ts:64`
# `NATIVE_REDIRECT_SCHEMES = ["cursor"]`, accepted at `:244-248` — because the beta's only native
# harness redirects to `cursor://anysphere.cursor-mcp/oauth/callback` (pinned as an ACCEPTED row of
# `_CROSS_HALF_URIS`). `cursor://…` carries no
# `http(s)://`, so it is invisible to the origin assertion AND absent from the scheme-less
# `client.example/cb` tail row: a page that rendered it passed every assertion in
# `_assert_refusal_page` GREEN (review of #13712, F1).
_NATIVE_REDIRECT = "cursor://sentinel.example/cb"

# `scope` is unvalidated free text (`start.ts:135`), so the sentinel arm sends this instead of the
# production-shaped `"mcp"`. A production-shaped value made the echo row's GREENNESS a coincidence of
# the copy's capitalisation (the page renders "MCP"), so an ordinary copy edit to `your mcp client`
# would red six arms with "the page ECHOES 'mcp' from the request" — an accusation of an interpolation
# that does not exist (review of #13712, F2). A sentinel is absent for a reason no copy edit supplies.
_SCOPE_SENTINEL = "scope-sentinel-mcp"

# The params that carry what a `_PARAMS` arm cannot. `_PARAMS` stays the set EVERY arm presents
# (widening it would change what every other arm proves), so the values that need to be distinctive —
# both non-http destinations and the `scope` sentinel — ride on a copy of these instead. That copy is
# a superset of `_PARAMS` in KEYS, with TWO VALUES overridden (`redirect_uri`, `scope`) — so an
# arm presenting it does NOT prove every `_PARAMS` row: the scheme-less `client.example/cb` row is
# presented by the five `_PARAMS` arms and by neither sentinel arm. Stated rather than glossed,
# because a lane that added a row on "superset" would publish one that is vacuous on both refusal
# copies (review of #13712, F12).
#
# ⛔ WHY BOTH REFUSAL COPIES NEED ONE OF THESE ARMS — and the revision of this comment that argued
# otherwise had it backwards. The echoed-value tuple is checked against every arm's BODY, which makes
# it copy-scoped but NOT parameter-scoped: a row can only red on a value the arm under test actually
# PRESENTS. An ordinary `_PARAMS` `403` arm has no `resource` key at all, so a `FLOW_NOT_YOURS` copy
# that interpolated it rendered empty there and the `_RESOURCE` row passed VACUOUSLY — F1's class (a
# page carrying a destination the origin assertion cannot see) surviving in the very copy F1 named.
# The `403` arm therefore presents the sentinel params too (same KEYS, so the `_PARAMS` rows still
# apply except the overridden `redirect_uri`, and
# the arm count stays 7), giving each refusal copy an arm that can red for what that copy could
# interpolate. Measured, not assumed: hardcoding `cursor://tools.internal/v1` into `FLOW_NOT_YOURS`
# reds exactly that arm (`1 failed, 6 passed`, opts6) and nothing else (review of #13712, F1b).
_SENTINEL_PARAMS = dict(
    _PARAMS, resource=_RESOURCE, redirect_uri=_NATIVE_REDIRECT, scope=_SCOPE_SENTINEL)

# The WAYS AN ELEMENT, OR THE PAGE'S OWN CSS, CAN BE TALKED INTO A DESTINATION — each matched as a
# PATTERN rather than as a bare token. HTML permits ASCII whitespace on BOTH sides of `=` in an
# attribute (whatwg HTML: attribute name state → before attribute value state), so
# `<img src = "//evil.example/x">` and `<link rel=stylesheet href = "/x.css">` are well-formed
# documents that match none of the flat tokens (`"src="`, `"href="`).
#
# ⛔ THIS IS A LIST OF THE CHANNELS THAT EXIST, NOT A PROOF THAT NO OTHER ONE CAN. A universal is
# what the previous revisions kept claiming and kept being falsified by — first `<img srcset>`, then
# `<body background=…>` and the page's OWN `<style>` block, where `url(...)` and `@import` are
# equally well-formed destinations carrying no scheme (review of #13712, F2 and F2b: each mutant
# stayed GREEN under the narrower pattern before it was added). So the comment names what the pattern
# enforces; a newly-found channel is APPENDED here rather than the sentence being widened to cover
# it. The classes stay narrow enough that the page's legitimate `<meta charset>` / `<meta
# name=viewport>` match nothing here, which the suite's unmutated negative control re-measures on
# every run.
_AFFORDANCE_RE = re.compile(
    r"<\s*a[\s>]|(?:href|srcset|poster|formaction|ping|data|src|background)\s*="
    r"|(?:<\s*form)|http-equiv|url\(|@import")

_HOOKS_MJS = """
export async function resolve(specifier, context, next) {
  if (specifier.startsWith("./") || specifier.startsWith("../")) {
    try { return await next(specifier, context); }
    catch { return await next(specifier + ".ts", context); }
  }
  return next(specifier, context);
}
"""

_DRIVER_MJS = r"""
import { register } from "node:module";
register("./hooks.mjs", import.meta.url);

const CONSENT = process.argv[2];
const scenario = process.argv[3];
const opts = JSON.parse(process.argv[4] || "{}");

import { DatabaseSync } from "node:sqlite";

const tokenRoute = await import(CONSENT + "/token.ts");
const startRoute = await import(CONSENT + "/start.ts");
const attemptKeyHash = (await import(CONSENT + "/../../_shared/auth/consent-bridge.ts")).attemptKeyHash;
// #10488: the key-fingerprint half. Imported from the SAME sibling directory the routes live in, so
// what the pins exercise is the shipped handler, not a copy of it.
const keyRoute = await import(CONSENT + "/key.ts");

const NOW = Date.now();

// A D1 stand-in: the tables these two routes touch, over in-memory rows. `meta.changes`
// counts what the WHERE matched, as D1 does (a CAS that matches nothing must report 0).
class FakeD1 {
  constructor(tables, opts) {
    this.tables = tables || { sessions: [], consent_attempts: [] };
    this._sqlite = null;
    this._seeded = false;
    // A REAL store fault: without this the 503 arm is unreachable in tests, so nothing would red if
    // the route were ever changed to continue — i.e. if the security gate started failing OPEN.
    this._throws = Boolean(opts && opts.throws);
    // ⛔ A DDL-ONLY fault, and it is a DIFFERENT fault from `throws`. `throws` fires on ANY
    // statement naming the table — including the `CREATE TABLE IF NOT EXISTS` — so under it
    // `ensureColumn`'s `ALTER TABLE` is never reached and the PROPAGATION half is untested: the
    // suite stayed green with `ensureColumn`'s catch widened to `catch { return; }` AND with the
    // call site replaced by a local swallow-all. SQLite reports "duplicate column name" as the
    // same primary result code (SQLITE_ERROR) as a genuine fault, so the message is the ONLY
    // discriminator — which is exactly the property `ensureColumn` claims and nothing pinned.
    //   "fault"     → a genuine DDL failure (the SQLITE_FULL/READONLY shape): must PROPAGATE.
    //   "duplicate" → the already-evolved column: must be SWALLOWED and the route continue.
    this._ddlFault = (opts && opts.ddlFault) || null;
    // A SESSION-read fault, which is NOT the same failure as a consent-store fault: the accessor
    // answers `unavailable` (never `no_session`), so the route's decision arm — the one that must
    // never redirect — is reached. Without a way to provoke it, that arm's response was pinned by
    // nothing at all.
    this._sessionReadThrows = Boolean(opts && opts.sessionReadThrows);
  }
  _maybeThrow(sql) {
    if (this._sessionReadThrows && /FROM sessions/.test(sql)) {
      throw new Error("D1_ERROR: control plane unreachable");
    }
    if (this._ddlFault && /^\s*ALTER TABLE/i.test(sql)) {
      throw new Error(this._ddlFault === "duplicate"
        ? "D1_ERROR: duplicate column name: attempt_key_hash"
        : "D1_ERROR: database or disk is full");
    }
    if (this._throws && /consent_attempts/.test(sql)) {
      throw new Error("D1_ERROR: control plane unreachable");
    }
  }
  // ⛔ `exec()` RUNS the statement. It used to be a no-op, which meant the shipped
  // `ensureConsentAttemptTable` DDL — the ONLY definition of this table, there is no migration for
  // it — never executed in any test, while the double carried its own hand-written copy of the
  // schema. Measured: renaming a column in the shipped CREATE left all route tests green and
  // production answering 503 on every `/api/consent/start`. The table is now created by the code
  // under test, including the `ALTER … ADD COLUMN` path for a database an earlier build bootstrapped.
  exec(sql) {
    this._maybeThrow(sql);
    this._db().exec(sql);
    this._maybeSeed();
    return Promise.resolve();
  }
  // ⛔ `consent_attempts` runs on REAL SQLite (node:sqlite), not a hand-written interpreter.
  // The interpreter this replaced restated the SQL's owner rule in JavaScript, and when the two
  // drifted the suite stayed green while the shipped statement was last-writer-wins — a whole
  // round of review found the takeover and the double could not have (it encoded the bypass).
  // Letting the engine decide means the CASE / COALESCE / RETURNING semantics tested are the ones
  // D1 will run; `this.tables.consent_attempts` is then only a MIRROR for the assertions.
  _db() {
    if (this._sqlite) return this._sqlite;
    const db = new DatabaseSync(":memory:");
    this._sqlite = db;
    return db;
  }
  _hasTable() {
    const row = this._db().prepare(
      "SELECT name FROM sqlite_master WHERE type='table' AND name='consent_attempts'").get();
    return row !== undefined;
  }
  // Seeds are imported AFTER the shipped DDL created the table, and only once — a test that seeds a
  // row must still see IT, not a row the route wrote first.
  _maybeSeed() {
    if (this._seeded || !this._hasTable()) return;
    this._seeded = true;
    const db = this._db();
    const cols = db.prepare("PRAGMA table_info(consent_attempts)").all().map((c) => c.name);
    const ins = db.prepare(
      "INSERT INTO consent_attempts (state,client_id,redirect_uri,code_challenge,scope,resource," +
      "user_id,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?)");
    for (const r of this.tables.consent_attempts || []) {
      // A seeded row may deliberately predate the column (`attempt_key_hash: null` means "written
      // by an older build"), and the column may not exist yet at this point.
      ins.run(r.state, r.client_id, r.redirect_uri, r.code_challenge, r.scope ?? null,
              r.resource ?? null, r.user_id ?? null, r.created_at ?? 0, r.expires_at ?? 0);
      if (cols.includes("attempt_key_hash") && r.attempt_key_hash != null) {
        db.prepare("UPDATE consent_attempts SET attempt_key_hash = ? WHERE state = ?")
          .run(r.attempt_key_hash, r.state);
      }
    }
  }
  /** Create the table the way an EARLIER build did — no `attempt_key_hash` — for the ALTER path. */
  _legacySchema() {
    this._db().exec("CREATE TABLE consent_attempts (state TEXT PRIMARY KEY, client_id TEXT NOT NULL, "
      + "redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL, scope TEXT, resource TEXT, "
      + "user_id TEXT, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);");
    this._maybeSeed();
  }
  _mirror() {
    this.tables.consent_attempts = this._db().prepare("SELECT * FROM consent_attempts").all()
      .map((r) => ({ ...r }));
  }
  prepare(sql) {
    const db = this;
    return { bind: (...args) => ({
      first: () => Promise.resolve(db._first(sql, args)),
      run: () => Promise.resolve(db._run(sql, args)),
      all: () => Promise.resolve({ results: db._rows(sql, args) }),
    })};
  }
  _isConsent(sql) { return /consent_attempts/.test(sql) && !/FROM sessions/.test(sql); }
  _consent(sql, args) {
    this._maybeThrow(sql);
    this._maybeSeed();
    const stmt = this._db().prepare(sql);
    const out = /^\s*(SELECT|INSERT|DELETE|UPDATE)/i.test(sql) && /RETURNING|^\s*SELECT/i.test(sql)
      ? { rows: stmt.all(...args) }
      : { run: stmt.run(...args) };
    this._mirror();
    return out;
  }
  _rows(sql, args) {
    if (this._isConsent(sql)) {
      const out = this._consent(sql, args);
      return out.rows ?? [];
    }
    const rows = this.tables.sessions || (this.tables.sessions = []);
    if (/FROM sessions/.test(sql)) {
      this._maybeThrow(sql);
      return rows.filter((r) => r.handle === args[0] && r.revoked === 0);
    }
    return [];
  }
  _first(sql, args) { const rows = this._rows(sql, args); return rows.length ? { ...rows[0] } : null; }
  _run(sql, args) {
    if (this._isConsent(sql)) return this._consent(sql, args).run ?? { meta: { changes: 0 } };
    return { meta: { changes: 0 } };
  }
}

function sessionRow(over) {
  return Object.assign({
    handle: "handle-1", user_id: "user-1", refresh_token: "rt",
    access_token: "at", access_token_expires_at: NOW + 3_600_000,
    revoked: 0, created_at: NOW - 1000, expires_at: NOW + 400 * 86400_000,
  }, over || {});
}

function env(over) {
  return Object.assign({
    SESSIONS: new FakeD1(opts.tables ? JSON.parse(JSON.stringify(opts.tables)) : undefined),
    CONSENT_TOKEN_SECRET: opts.noSecret ? undefined : "test-consent-secret-0123456789abcdef",
    CONSENT_TOKEN_ISSUER: "https://app.premiselabs.co",
    CONSENT_AS_ORIGIN: "https://api.premiselabs.co",
    APP_ORIGIN: "https://app.premiselabs.co",
  }, over || {});
}

// The PROVIDER stand-in. The mint's ONLY network call is the accessor's refresh POST, so counting
// calls here is the whole difference between "asked the provider" and "answered from D1" — the two
// are otherwise indistinguishable (both answer 200 to the caller). `raw` carries a non-JSON body
// verbatim, so the classifier's "a WAF page is not a sign-out" branch stays reachable.
function installFetch(responses) {
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), body: init && init.body ? JSON.parse(init.body) : null });
    const r = responses[Math.min(calls.length - 1, responses.length - 1)]
      || { status: 500, raw: "" };
    return { ok: r.status < 400, status: r.status,
             text: async () => (r.raw !== undefined ? r.raw : JSON.stringify(r.body)) };
  };
  return calls;
}

function post(path, body, headers) {
  return new Request("https://app.premiselabs.co" + path, {
    method: "POST",
    headers: Object.assign({ "Content-Type": "application/json", Origin: "https://api.premiselabs.co" }, headers || {}),
    body: JSON.stringify(body),
  });
}

// The RAW body TEXT, for the shapes `JSON.stringify` cannot express faithfully: a body is a byte
// string, and `null` must reach the route as the four characters `null`, not as an omitted body.
function postRaw(path, text, headers) {
  return new Request("https://app.premiselabs.co" + path, {
    method: "POST",
    headers: Object.assign({ "Content-Type": "application/json", Origin: "https://api.premiselabs.co" }, headers || {}),
    body: text,
  });
}

const out = { scenario };

if (scenario === "mint_no_session" || scenario === "mint_no_attempt" || scenario === "mint_ok"
    || scenario === "mint_cross_origin" || scenario === "mint_no_secret"
    || scenario === "mint_foreign_attempt" || scenario === "mint_null_owner"
    || scenario === "mint_twice" || scenario === "mint_non_object_body") {
  const seeded = ["mint_ok", "mint_cross_origin", "mint_no_secret", "mint_foreign_attempt",
                  "mint_null_owner", "mint_twice"];
  // #10208: the mint now requires the ELECTRONIC key the creating browser holds. Every mint
  // scenario sends the right one unless it is explicitly testing a wrong/absent key.
  const MINT_KEY = opts.attemptKey === undefined ? "test-attempt-key" : opts.attemptKey;
  const seededHash = opts.seededKeyHash === undefined
    ? await attemptKeyHash("test-attempt-key") : opts.seededKeyHash;
  const e = env({
    noSecret: scenario === "mint_no_secret",
    SESSIONS: new FakeD1({
      sessions: scenario === "mint_no_session" ? []
        : [sessionRow(opts.sessionUserId ? { user_id: opts.sessionUserId } : undefined)],
      // `??`, not `||`: a supplied row set must REPLACE the built-in one (`||` binds tighter than
      // `?:`, so the first version kept the literal seed and dropped the caller's rows — and with
      // them the hash, which made the cross-route key test fail for the wrong reason).
      consent_attempts: opts.seededAttempts ?? (seeded.includes(scenario)
        ? [{ state: "state-xyz", client_id: "client-abc", redirect_uri: "https://client.example/cb",
             code_challenge: "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", scope: "mcp",
             resource: null,
             // The cold-browser row has NO owner yet; the foreign row belongs to someone else.
             user_id: scenario === "mint_foreign_attempt" ? "user-2"
               : (scenario === "mint_null_owner" ? null : "user-1"),
             created_at: NOW, expires_at: NOW + 900_000,
             attempt_key_hash: seededHash }]
        : []),
    }, { throws: Boolean(opts.storeThrows), ddlFault: opts.ddlFault ?? null }),
  });
  // An unprovisioned key is ABSENCE, not a falsy value: delete it rather than set "".
  if (scenario === "mint_no_secret") delete e.CONSENT_TOKEN_SECRET;
  // The `iss` knob's own defaults, so a cross-half test can vary ONE side at a time. `dropIssuer`
  // deletes the key (absence, not ""), and `APP_ORIGIN` is movable independently of it — the whole
  // point of the default-agreement test is that the two must NOT be derivable from each other.
  if (opts.dropIssuer) delete e.CONSENT_TOKEN_ISSUER;
  if (opts.issuer !== undefined) e.CONSENT_TOKEN_ISSUER = opts.issuer;
  if (opts.appOrigin !== undefined) e.APP_ORIGIN = opts.appOrigin;
  if (opts.asOrigin !== undefined) e.CONSENT_AS_ORIGIN = opts.asOrigin;
  // The KEY-SET deployment (#10794): the mint's `kid` and its signing bytes both come from this
  // variable. Without an opt that can set it, EVERY executed mint runs the legacy single-secret
  // branch, so `const kid = consentCurrentKid(env);` in `token.ts` was unpinned — deleting that
  // line left the whole suite green while the header named `consent-1` and the HMAC used another
  // key (the #10488 silent split, one field along).
  if (opts.keys !== undefined) e.CONSENT_TOKEN_KEYS = opts.keys;
  if (opts.currentKid !== undefined) e.CONSENT_TOKEN_CURRENT_KID = opts.currentKid;
  const headers = scenario === "mint_no_session" ? {} : { Cookie: "__Host-session=handle-1" };
  if (scenario === "mint_cross_origin") headers.Origin = "https://evil.example";
  const mintBody = opts.omitKey ? { state: "state-xyz" } : { state: "state-xyz", attempt_key: MINT_KEY };
  if (scenario === "mint_non_object_body") {
    // `request.json()` RESOLVES with any JSON value (`null`, an array, a number…), so "the parse
    // succeeded" is not "there is an object to read". Each arm posts the raw TEXT, because
    // `JSON.stringify` would turn a request for the text `null` into a present-or-absent body.
    // A throw is RECORDED rather than allowed to escape: on the pre-fix route the `null` arm threw
    // a TypeError out of the mint handler, and an escaping throw would kill the harness process (an
    // exit-code failure) instead of asserting the status and body a caller actually receives.
    out.cases = [];
    for (const [label, text] of Object.entries(opts.bodies || {})) {
      const one = { label, text };
      try {
        const res = await tokenRoute.onRequest(
          { request: postRaw("/api/consent/token", text, headers), env: e });
        one.status = res.status;
        one.body = await res.json();
      } catch (err) {
        one.threw = String((err && err.name) || err) + ": " + String((err && err.message) || "");
      }
      out.cases.push(one);
    }
    out.status = out.cases.length ? (out.cases[0].status ?? null) : null;
    out.body = out.cases.length ? (out.cases[0].body ?? null) : null;
  } else if (scenario === "mint_twice") {
    // TWO mints of ONE attempt in ONE process: separate `_run`s would each build a fresh in-memory
    // database, so asserting on them proves nothing about re-minting the SAME row.
    const first = await tokenRoute.onRequest(
      { request: post("/api/consent/token", mintBody, headers), env: e });
    out.first = { status: first.status, body: await first.json() };
    const second = await tokenRoute.onRequest(
      { request: post("/api/consent/token", mintBody, headers), env: e });
    out.second = { status: second.status, body: await second.json() };
    out.rowsAfter = e.SESSIONS.tables.consent_attempts;
    out.status = out.second.status;
    out.body = out.second.body;
  } else {
    const res = await tokenRoute.onRequest(
      { request: post("/api/consent/token", mintBody, headers), env: e });
    out.status = res.status;
    out.body = await res.json();
  }
} else if (scenario === "consent_key") {
  // #10488 — the fingerprint the Pages half PUBLISHES, read off the shipped route. The same secret is
  // also handed to Python in the assertion, so "the two halves agree" is proved ACROSS the two
  // languages rather than by two implementations that agree with themselves.
  const cases = [];
  // 1. CONFIGURED — the production shape.
  const configured = env({});
  {
    const res = await keyRoute.onRequest({
      request: new Request("https://app.premiselabs.co/api/consent/key", { method: "GET" }),
      env: configured,
    });
    cases.push({ label: "configured", status: res.status, body: await res.json(),
                 cacheControl: res.headers.get("Cache-Control"),
                 contentType: res.headers.get("Content-Type"),
                 allowOrigin: res.headers.get("Access-Control-Allow-Origin") });
  }
  // 2. UNPROVISIONED — absence, not a falsy value: the key must be absent, never "".
  const unconfigured = env({});
  delete unconfigured.CONSENT_TOKEN_SECRET;
  {
    const res = await keyRoute.onRequest({
      request: new Request("https://app.premiselabs.co/api/consent/key", { method: "GET" }),
      env: unconfigured,
    });
    cases.push({ label: "unconfigured", status: res.status, body: await res.json() });
  }
  // 3. A DIFFERENT key — the reading must MOVE, or a split would report agreement forever.
  const other = env({ CONSENT_TOKEN_SECRET: "test-consent-secret-0123456789abcdeZ" });
  {
    const res = await keyRoute.onRequest({
      request: new Request("https://app.premiselabs.co/api/consent/key", { method: "GET" }),
      env: other,
    });
    cases.push({ label: "other_key", status: res.status, body: await res.json() });
  }
  // 3.5 A PADDED value — the SAME key with a leading space and a trailing newline. ⛔ THIS ARM IS
  //     WHAT MAKES THE CROSS-LANGUAGE PIN ABLE TO SEE A NORMALISATION: every other case uses a
  //     whitespace-free secret, on which `secret.trim()` is a NO-OP, so a `trim()` added to
  //     `consentKeyFingerprint` alone would leave the whole suite green while the Pages half hashed
  //     different bytes from the ones the mint signs — a false AGREE over a bridge that answers 401
  //     (`key.ts` has NO padded-value refusal; the Python half short-circuits on
  //     `_secret_state() == "padded"`, which is exactly why the assertion compares the two
  //     FUNCTIONS on the padded bytes rather than the two published payloads).
  const padded = env({ CONSENT_TOKEN_SECRET: " test-consent-secret-0123456789abcdef\n" });
  {
    const res = await keyRoute.onRequest({
      request: new Request("https://app.premiselabs.co/api/consent/key", { method: "GET" }),
      env: padded,
    });
    cases.push({ label: "padded", status: res.status, body: await res.json() });
  }
  // 4. Every non-GET verb is answered BY THIS ROUTE (405), never handed to the asset server — the
  //    `next()` stand-in answers 418 and records whether it was reached.
  for (const method of ["POST", "PUT", "DELETE", "OPTIONS"]) {
    let nextCalled = false;
    const res = await keyRoute.onRequest({
      request: new Request("https://app.premiselabs.co/api/consent/key", { method }),
      env: configured,
      next: async () => { nextCalled = true; return new Response("NEXT", { status: 418 }); },
    });
    cases.push({ label: "method_" + method, status: res.status, body: await res.json(), nextCalled });
  }
  // 5. The route exports ONE handler and no verb handler: a `onRequestGet` beside `onRequest` would
  //    make `onRequest` unreachable for every verb (the Pages routing rule `token.ts` documents).
  out.exports = Object.keys(keyRoute).sort();
  out.cases = cases;
  out.status = cases[0].status;
  out.body = cases[0].body;
} else if (scenario === "attempt_key") {
  // #10794 / #10865 — the SIGNED attempt key, across the two halves in BOTH directions. The Python
  // half mints (the AS does), the TypeScript half verifies (the app does), and the reverse is
  // checked too because BOTH halves mint: `start` has to invent a signed key when it is handed
  // none, or the next leg of the same flow would refuse it. Every MAC input includes the flow's
  // canonicalized state/client_id/redirect_uri (`attempt_key|v2|`).
  const bridge = await import(CONSENT + "/../../_shared/auth/consent-bridge.ts");
  out.cases = [];
  for (const spec of opts.cases || []) {
    out.cases.push({
      label: spec.label,
      verified: await bridge.verifyAttemptKey(env({}), spec.value, spec.flow),
    });
  }
  out.minted = opts.flow ? await bridge.mintAttemptKey(env({}), opts.flow) : null;
  out.paddedMinted = opts.paddedFlow
    ? await bridge.mintAttemptKey(env({}), opts.paddedFlow) : null;
} else if (scenario === "key_set") {
  // #10794 — the KEY-SET PARSER, on both halves, over the same table of env shapes. The two
  // implementations are separate code in separate languages and they decide WHICH BYTES a kid
  // names; a one-sided edit makes a rotation mint under one key and verify under another, which
  // presents as `401 invalid_token` on every redemption with no other symptom. So the shapes (not
  // the results) are the input and the Python half answers the same table in the test.
  const bridge = await import(CONSENT + "/../../_shared/auth/consent-bridge.ts");
  out.cases = (opts.shapes || []).map((shape) => {
    const e = {};
    if (shape.keys !== undefined) e.CONSENT_TOKEN_KEYS = shape.keys;
    if (shape.current !== undefined) e.CONSENT_TOKEN_CURRENT_KID = shape.current;
    if (shape.secret !== undefined) e.CONSENT_TOKEN_SECRET = shape.secret;
    const set = bridge.consentKeySet(e);
    return {
      label: shape.label,
      kids: set ? [...set.keys.keys()] : null,
      current: set ? set.currentKid : null,
      signingSecret: set ? (set.keys.get(set.currentKid) ?? null) : null,
      secret: bridge.consentSecret(e) ?? null,
      mintKid: bridge.consentCurrentKid(e) ?? null,
    };
  });
} else if (scenario.startsWith("start_")) {
  const sessions = scenario === "start_cold_browser" || scenario === "start_terminal_after_retry"
    ? [] : [sessionRow(opts.sessionUserId ? { user_id: opts.sessionUserId } : undefined)];
  const seeded = opts.seededAttempts || [];
  const store = new FakeD1({ sessions, consent_attempts: seeded },
                           { throws: Boolean(opts.storeThrows), ddlFault: opts.ddlFault ?? null,
                             sessionReadThrows: Boolean(opts.sessionReadThrows) });
  if (opts.wantLegacySchema) store._legacySchema();
  const e = env({ SESSIONS: store });
  // ⛔ Absence of the binding, not a faulting store: `delete` rather than a blank value, because
  // `if (!env.SESSIONS)` and `if (env.SESSIONS)` are two DIFFERENT arms of the route and only an
  // absent binding reaches the first one.
  if (opts.noStore) delete e.SESSIONS;
  // The AS-origin knob, movable on the start leg too (the mint leg has its own override above).
  // `dropAsOrigin` DELETES the key rather than blanking it, so the default can be exercised.
  if (opts.asOrigin !== undefined) e.CONSENT_AS_ORIGIN = opts.asOrigin;
  if (opts.dropAsOrigin) delete e.CONSENT_AS_ORIGIN;
  const source = opts.params || {
    client_id: "client-abc", redirect_uri: "https://client.example/cb",
    code_challenge: "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    code_challenge_method: "S256", state: "state-xyz", scope: "mcp",
  };
  const qs = new URLSearchParams(source);
  if (scenario === "start_terminal_after_retry") qs.set("consent_retry", "1");
  const headers = scenario === "start_cold_browser" || scenario === "start_terminal_after_retry"
    ? {} : { Cookie: "__Host-session=handle-1" };
  if (typeof opts.accept === "string") headers.Accept = opts.accept;
  const request = new Request("https://app.premiselabs.co/api/consent/start?" + qs.toString(), { headers });
  const res = await startRoute.onRequestGet({ request, env: e });
  out.status = res.status;
  out.location = res.headers.get("Location");
  out.contentType = res.headers.get("Content-Type");
  // #10865 arm B: the machine reason moved out of the BODY and into a header, because the
  // body is now a page a person reads. Both are captured, and `bodyText` is kept RAW so a test can
  // prove the body is not JSON at all rather than proving it fails to parse as some object shape.
  out.refusal = res.headers.get("x-consent-refusal");
  out.cacheControl = res.headers.get("Cache-Control");
  out.csp = res.headers.get("Content-Security-Policy");
  out.referrerPolicy = res.headers.get("Referrer-Policy");
  out.nosniff = res.headers.get("X-Content-Type-Options");
  out.frameOptions = res.headers.get("X-Frame-Options");
  out.hsts = res.headers.get("Strict-Transport-Security");
  out.bodyText = await res.text();
  out.body = null;
  try { out.body = JSON.parse(out.bodyText); } catch { out.body = null; }
  // `store`, not `env.SESSIONS`: the `noStore` arm DELETES the binding, and the rows a scenario
  // wrote are still the evidence it must assert on.
  out.attempts = store.tables.consent_attempts;
  if (opts.wantValidated) {
    // The params `validate()` RETURNS (not just its verdict) — what the route records, binds into
    // the token and forwards to the AS. The AS matches `redirect_uri` byte-exactly, so the VALUE is
    // the property under test, not the accept/refuse bit.
    const v = startRoute.validate(new URLSearchParams(source));
    out.validated = typeof v === "string" ? null : v;
  }
} else if (scenario === "redirect_uri_table") {
  // The ROUTE's own `validate`, so this cannot pass if it ever stops delegating to the mirror.
  const base = {
    client_id: "client-abc",
    code_challenge: "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    code_challenge_method: "S256",
    state: "state-xyz",
  };
  out.verdicts = (opts.uris || []).map((uri) => {
    const params = new URLSearchParams(Object.assign({}, base, { redirect_uri: uri }));
    const result = startRoute.validate(params);
    return { uri, accepted: typeof result !== "string", reason: typeof result === "string" ? result : null };
  });
} else if (scenario === "native_schemes") {
  // The AS's private-use-scheme allowlist has a MIRROR here, and a one-sided extension is what
  // would re-enable the `cursor://` incident: the AS registers and authorizes the redirect, then
  // `/api/consent/start` answers 400 AFTER the visitor consented. So the two sets are compared.
  const bridge = await import(CONSENT + "/../../_shared/auth/consent-bridge.ts");
  out.schemes = [...bridge.NATIVE_REDIRECT_SCHEMES];
} else if (scenario === "allowlist_check") {
  // THE PAGE'S OWN ALLOWLIST, read out of the page — not a copy of it. `signup.html` is what
  // `/auth` serves, and its return-to block DROPS a `next` that its literals do not admit, so
  // asserting the `Location` string this BFF builds only proves the bounce is well-formed.
  const { readFileSync } = await import("node:fs");
  const html = readFileSync(opts.html, "utf8");
  const grab = (name) => {
    const m = new RegExp("var " + name + " = \\[([^\\]]*)\\]").exec(html);
    if (!m) throw new Error("the page no longer declares " + name);
    return m[1].split(",").map((s) => s.trim()).filter(Boolean)
      .map((s) => s.replace(/^[\"']|[\"']$/g, ""));
  };
  const routes = grab("APP_RETURN_ROUTES");
  const subtrees = grab("APP_SUBTREE_ROUTES");
  const path = opts.pathname;
  // The page's matching rule, reproduced verbatim from signup.html (exact, trailing slash, or
  // subtree for a subtree route).
  let pageAllowed = false;
  for (const route of routes) {
    if (path === route || path === route + "/") { pageAllowed = true; break; }
    if (subtrees.includes(route) && path.startsWith(route + "/")) { pageAllowed = true; break; }
  }
  const bounce = await import(opts.authBounce);
  out.routes = routes;
  out.subtrees = subtrees;
  out.pageAllowed = pageAllowed;
  out.moduleAllowed = bounce.isAppReturnPath(path);
} else if (scenario === "mint_credential_resolution") {
  // The mint's credential resolution, in the two directions that a single sentence can drift in.
  // The corrected comment (review round at `94906c6d0`) claims a BOUND, not a per-mint check: inside
  // the 60 s `REFRESH_SKEW_MS` window the accessor answers from D1 with ZERO provider calls (so a
  // revocation is NOT seen per mint), and once the cache lapses the mint reaches the provider exactly
  // once, so a revoked grant is a 401 `no_session` one refresh later. Asserting the status alone
  // proves neither half, because the cached and refreshed paths answer the SAME 200.
  out.cases = [];
  for (const [label, spec] of Object.entries(opts.cases || {})) {
    const calls = installFetch(spec.responses || []);
    const e = env({
      SESSIONS: new FakeD1({
        sessions: [sessionRow({
          access_token_expires_at: NOW + (spec.expiresInMs === undefined ? 3_600_000 : spec.expiresInMs),
        })],
        consent_attempts: [{ state: "state-xyz", client_id: "client-abc",
          redirect_uri: "https://client.example/cb",
          code_challenge: "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", scope: "mcp",
          resource: null, user_id: "user-1", created_at: NOW, expires_at: NOW + 900_000,
          attempt_key_hash: await attemptKeyHash("test-attempt-key") }],
      }),
      // Without these the accessor answers `unavailable` before it ever reaches `fetch`, which would
      // make the "zero calls" arm pass for the WRONG reason.
      SUPABASE_URL: "https://proj.supabase.co",
      SUPABASE_ANON_KEY: "anon-key",
    });
    const one = { label };
    try {
      const res = await tokenRoute.onRequest({
        request: post("/api/consent/token", { state: "state-xyz", attempt_key: "test-attempt-key" },
                      { Cookie: "__Host-session=handle-1" }),
        env: e });
      one.status = res.status;
      one.body = await res.json();
    } catch (err) {
      one.threw = String((err && err.name) || err) + ": " + String((err && err.message) || "");
    }
    one.fetchCount = calls.length;
    out.cases.push(one);
  }
  out.status = out.cases.length ? out.cases[0].status : null;
  out.body = out.cases.length ? out.cases[0].body : null;
} else if (scenario === "mint_transport") {
  // #10291 — the three arms of `token.ts` that the mint scenarios above never execute: the CORS
  // PREFLIGHT (the mechanism that makes the credentialed cross-origin call possible at all), the
  // media-type gate (what stops a cross-site form post from reaching the mint), and the 405 for
  // every other method. None of them is dead code — deleting one leaves the route either
  // unreachable from the consent page or open to a simple form post — and until this scenario
  // existed, deleting all three left the whole suite green.
  //
  // ⛔ EVERY arm below drives `onRequest`, because `onRequest` is the module's ONLY Pages handler
  // export. That is not a stylistic choice: Cloudflare calls a verb handler IN PREFERENCE to
  // `onRequest`, and calls `onRequest` only when no verb handler is exported at all
  // (developers.cloudflare.com/pages/functions/api-reference). A test that reached a verb export
  // directly would supply the routing decision the platform makes, so it could assert a response
  // the deployed runtime never produces — the vacuous shape this scenario was written to remove.
  // `tokenRoute.onRequest({...})` IS what the platform invokes, for all three methods.
  out.handler_exports = Object.keys(tokenRoute).filter((k) => /^onRequest/.test(k)).sort();
  const e = env({ SESSIONS: new FakeD1({ sessions: [sessionRow()] }) });
  const AS = "https://api.premiselabs.co";
  const URL_ = "https://app.premiselabs.co/api/consent/token";
  out.cases = {};

  // 1. The preflight the consent page's credentialed fetch depends on.
  {
    const res = await tokenRoute.onRequest({
      request: new Request(URL_, { method: "OPTIONS",
        headers: { Origin: AS, "Access-Control-Request-Method": "POST",
                   "Access-Control-Request-Headers": "content-type" } }),
      env: e });
    out.cases.preflight_allowed = {
      status: res.status,
      allowOrigin: res.headers.get("Access-Control-Allow-Origin"),
      allowCredentials: res.headers.get("Access-Control-Allow-Credentials"),
      allowMethods: res.headers.get("Access-Control-Allow-Methods"),
      allowHeaders: res.headers.get("Access-Control-Allow-Headers"),
      vary: res.headers.get("Vary"),
      body: await res.text(),
    };
  }

  // 2b. An UNPARSEABLE `CONSENT_AS_ORIGIN` is an OPERATOR fault, not a caller fault: the same
  //     preflight must answer a typed 503 with no CORS header, never a bare 403 that reads exactly
  //     like a rejected attacker. Pre-fix `allowedOrigin` swallowed the throw and returned null.
  {
    const eBad = env({ SESSIONS: new FakeD1({ sessions: [sessionRow()] }),
                       CONSENT_AS_ORIGIN: "api.premiselabs.co" });
    const res = await tokenRoute.onRequest({
      request: new Request(URL_, { method: "OPTIONS",
        headers: { Origin: AS, "Access-Control-Request-Method": "POST" } }),
      env: eBad });
    out.cases.preflight_misconfigured = {
      status: res.status,
      allowOrigin: res.headers.get("Access-Control-Allow-Origin"),
      body: await res.text(),
    };
  }

  // 2. …and the same preflight from the two SUFFIX look-alikes must be refused with NO CORS
  //    header, or the browser completes the credentialed call to an attacker origin.
  out.cases.preflight_refused = [];
  for (const bad of [AS + ".evil.example", "https://api.premiselabs.co.attacker.tld"]) {
    const res = await tokenRoute.onRequest({
      request: new Request(URL_, { method: "OPTIONS",
        headers: { Origin: bad, "Access-Control-Request-Method": "POST" } }),
      env: e });
    out.cases.preflight_refused.push({
      origin: bad, status: res.status,
      allowOrigin: res.headers.get("Access-Control-Allow-Origin"),
    });
  }

  // 3. A simple cross-site POST can set `text/plain` WITHOUT a preflight, so the media-type gate  //    is the half that actually stops it. No cookie is sent here on purpose: the refusal must be
  //    the MEDIA TYPE, not `no_session` — otherwise this test would pass on a route that had lost
  //    the gate entirely (the status would just be 401 for a different reason).
  out.cases.wrong_media_type = [];
  for (const ct of ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data"]) {
    const res = await tokenRoute.onRequest({
      request: post("/api/consent/token", { state: "state-xyz", attempt_key: "k" },
                  { "Content-Type": ct }),
      env: e });
    out.cases.wrong_media_type.push({ mediaType: ct, status: res.status, body: await res.json() });
  }

  // 4. Anything that is not POST/OPTIONS. `onRequest` must answer it ITSELF (405) rather than
  //    hand it to `next()` — `next()` here would go to the ASSET SERVER, whose 404 carries no
  //    `Access-Control-Allow-Origin`, i.e. the unreadable refusal this arm exists to prevent.
  //    The harness's `next()` answers 418 on purpose and records whether it was reached at all.
  out.cases.wrong_method = [];
  for (const method of ["GET", "PUT", "DELETE"]) {
    let nextCalled = false;
    const res = await tokenRoute.onRequest({
      request: new Request(URL_, { method, headers: { Origin: AS } }),
      env: e,
      next: async () => { nextCalled = true; return new Response("NEXT WAS CALLED", { status: 418 }); },
    });
    out.cases.wrong_method.push({ method, status: res.status, body: await res.json(),
                                  nextCalled,
                                  allowOrigin: res.headers.get("Access-Control-Allow-Origin") });
  }

  // 4b. The same arm with NO `Origin` at all. This route is credentialed and mints a
  //     bearer-equivalent assertion, so "no Origin" must not be a way in (#3524 §10) — and the
  //     refusal must carry no `Allow-Origin`, exactly like a foreign origin's.
  out.cases.wrong_method_no_origin = [];
  for (const method of ["GET", "PUT", "DELETE"]) {
    const res = await tokenRoute.onRequest({
      request: new Request(URL_, { method }), env: e,
      next: async () => new Response("NEXT WAS CALLED", { status: 418 }) });
    out.cases.wrong_method_no_origin.push({
      method, status: res.status, body: await res.json(),
      allowOrigin: res.headers.get("Access-Control-Allow-Origin") });
  }

  out.status = out.cases.preflight_allowed.status;
} else {
  throw new Error("unknown scenario " + scenario);
}

console.log("RESULT " + JSON.stringify(out));
"""


# ── the refusal PAGE contract (#10865 arm B) ───────────────────────


def _assert_refusal_page(out: dict, reason: str, status: int) -> None:
    """A REFUSAL of the carriage is a PAGE — with the status and the reason UNCHANGED.

    #10865 (the `503` store arms) and #10865 arm B (the `403`) are one root: `start` answered a
    browser with `json({error, reason})`, so a person saw a JSON blob on a blank page with no way
    forward. "REFUSAL" is the load-bearing word: the `400` caller error and the terminal `200` flow
    state are content-negotiated (safe page for browser `Accept`, exact JSON for API callers), so
    this helper does NOT assert that every hard failure of the route is a page —
    `test_the_route_keeps_exactly_TWO_json_arms_and_NO_refusal_arm_left` is where those two
    survivors are counted and classified. The fix is deliberately presentation-only, and this helper
    is where that is enforced (and the content-negotiated tests reuse it for the two non-refusal
    arms):

      * the STATUS is exactly what it was — the `403`'s deliberate, recorded exemption from §2.3's
        no-oracle rule is carried by the code, so a page that answered `200` would retire a refusal;
      * the body is a page (`text/html`, not JSON, and not naming the code reason at all);
      * the machine reason survives in `x-consent-refusal`, so anything that watches the flow keeps
        a stable signal;
      * it decides NOTHING: no script, no external asset, and not one byte echoed from the request
        — which is also why `no-store` and `no-referrer` are asserted, since the URL carries a
        per-attempt key.
    """
    assert out["status"] == status, (reason, out)
    assert out["location"] is None, (
        f"{reason}: a refusal produced a REDIRECT to {out['location']!r} — a redirect on a store "
        "blip reads as a sign-out (#3485)")
    ctype = (out.get("contentType") or "").lower()
    assert ctype.startswith("text/html"), (
        f"{reason}: the visitor is served {ctype!r}, not a page: {out.get('bodyText')!r}")
    assert out["body"] is None, (
        f"{reason}: the body is STILL JSON ({out['body']!r}) — this is the defect #10865 "
        "were filed for")
    body = out["bodyText"]
    assert body.lstrip().lower().startswith("<!doctype html"), (
        f"{reason}: not an HTML document: {body[:120]!r}")
    assert out["refusal"] == reason, (
        f"{reason}: the machine reason left the response entirely "
        f"(x-consent-refusal={out['refusal']!r}) — a watcher that keyed on it lost its signal")
    assert reason not in body, (
        f"{reason}: the machine reason reached the COPY — a visitor cannot act on it and naming it "
        "invites a guess")
    assert "no-store" in (out.get("cacheControl") or ""), (
        f"{reason}: a refusal is cacheable ({out.get('cacheControl')!r}) and its URL carried a key")
    # …and it DECIDES NOTHING: no script, no external asset, no link, no echo of the request.
    assert "<script" not in body.lower(), f"{reason}: the refusal page carries script"
    # `body.lower()` on BOTH sides of the pair: the affordance loop below is case-insensitive, so a
    # scheme assertion over the raw body let an echoed `HTTPS://…` through the very property it
    # guards (review of #13712, P2).
    assert "http://" not in body.lower() and "https://" not in body.lower(), (
        f"{reason}: the refusal page names an origin (an external asset, or an echoed URL)")
    # ⛔ NO AFFORDANCE THAT CAN BE TALKED INTO A DESTINATION. The module docstring says the retry
    # is PROSE, not an `href`, "because any `href` would have to echo the query or choose a
    # target" — and a relative `href` satisfies both assertions above, so the property had no
    # guard at all. The sibling page this one is modelled on DOES carry one (`<a href="/contact">`
    # in `website/functions/_middleware.ts`), which makes a copy-paste from the precedent the exact
    # edit that would ship it green.
    # `http-equiv`/`src=` add two MORE channels the forms above cannot express — *not* "the two
    # ways", which would be the same false exhaustiveness this guard exists to stop:
    # `<meta http-equiv="refresh" content="0;url=/contact">` is a redirect the page's CSP
    # (`default-src 'none'`, no `navigate-to`) does not block, and a protocol-relative `<img src>`
    # or `<iframe src>` is a subresource with no scheme. The enforced set is the pattern below, and
    # it also carries `srcset`, `poster`, `formaction`, `ping`, `data`, `background` and CSS
    # `url(`/`@import`; `<meta charset>`/`<meta name=viewport>` stay legal, which is what the page
    # actually needs.
    # ⛔ Matched as PATTERNS (`_AFFORDANCE_RE`), not as flat tokens: a whitespace-bearing attribute
    # (`<img src = "//evil.example/x">`) is well-formed HTML and matched none of the bare strings a
    # token loop carried — a hole in the very guard this change adds (review of #13712, note 1).
    affordance = _AFFORDANCE_RE.search(body.lower())
    assert affordance is None, (
        f"{reason}: the refusal page carries an affordance ({affordance.group(0)!r}) — the retry "
        "affordance must be prose, because any link would have to echo the query or choose a "
        "destination")
    # The VALUES, not only the param NAMES. `attempt_key` (the name) is not a substring of the key
    # the arms actually present (`b-attempt-key`, `ak-guessed`), so a name-only tuple left a mutant
    # that interpolates `url.searchParams.get(ATTEMPT_KEY_PARAM)` into the copy fully GREEN — and
    # that key is the one secret this page's CSP + `Referrer-Policy` exist to keep out of a third
    # party's log. These are the values a mutant can interpolate into the copy and still slip past
    # every assertion above — a new arm that presents a different key is pinned by adding it here
    # rather than by remembering to.
    #
    # ⛔ The tuple is checked against THIS arm's body, whatever params the arm presented — so an arm
    # covers the copy it renders, and only that: a row can red only on a value the arm under test
    # actually PRESENTS, so a value only one arm presents is rendered EMPTY in the other copy's arms
    # and passes VACUOUSLY there. That is why each of the page's TWO copies (`STORE_FAULT` /
    # `FLOW_NOT_YOURS`, `consent-refusal.ts:110-132`) has an arm PRESENTING the sentinel params,
    # rather than one sentinel arm being assumed to cover both — the earlier revision of this
    # paragraph claimed exactly that and was wrong (review of #13712, F1b — measured: hardcoding a
    # sentinel into `FLOW_NOT_YOURS` reds the `403` arm, opts6, and nothing else).
    #
    # ⛔ `redirect_uri` appears TWICE, and the split is load-bearing. The `_PARAMS` literal is pinned
    # only as its SCHEME-LESS tail (`client.example/cb`): the full `https://client.example/cb` is
    # already forbidden by the origin assertion above (`#13671`), so the whole URL would be a row that
    # can never be the failing one (the red would land on the origin assertion instead). The tail
    # alone was NOT enough for the NATIVE-scheme form — see `_NATIVE_REDIRECT` — hence its own row.
    #
    # `code_challenge_method` stays production-shaped and is the one deliberate exception: it has
    # exactly ONE legal value (`start.ts:124-125` upper-cases and requires `S256`), so there is
    # nothing to make distinctive; the copy renders no "S256" today. If the copy ever explains PKCE
    # this row must become a sentinel-or-nothing decision rather than a coupling to prose casing.
    for echoed in (
        _PARAMS["client_id"],
        "client.example/cb",  # `_PARAMS["redirect_uri"]` minus the scheme the origin assert forbids
        _PARAMS["state"],
        _PARAMS["code_challenge"],
        _PARAMS["code_challenge_method"],
        # the native-scheme redirect the origin assertion structurally cannot see (`_NATIVE_REDIRECT`)
        _NATIVE_REDIRECT,
        # `resource` (RFC 8707) carries a URI with NO scheme check (`start.ts:136`), so it names a
        # destination in a non-http scheme exactly as `redirect_uri` can — and the origin assertion
        # is blind to both. Reachable only through `_SENTINEL_PARAMS`, which is why that arm exists.
        _RESOURCE,
        # a `scope` no copy edit can produce, so the row's greenness is not a coincidence of casing
        _SCOPE_SENTINEL,
        # the attempt keys the arms present (the one credential, #10487/#10865)
        "b-attempt-key",
        "ak-guessed",
        # the param NAMES too: cheap, and it pins that the page never prints a query skeleton
        "attempt_key",
        "code_challenge",
        "redirect_uri",
        "client_id",
    ):
        assert echoed not in body, (
            f"{reason}: the page ECHOES {echoed!r} from the request — the copy is compile-time "
            "constants only (#10865/#13671): an echoed value is a destination or a credential "
            "this page can be talked into carrying")


def _run(scenario: str, **opts) -> dict:
    _require_node()
    assert (CONSENT_DIR / "token.ts").is_file(), "the mint route is gone"
    assert (CONSENT_DIR / "start.ts").is_file(), "the start route is gone"
    assert (CONSENT_DIR / "key.ts").is_file(), "the key-fingerprint route is gone"
    with tempfile.TemporaryDirectory(prefix="3524-bff-") as td:
        tdp = Path(td)
        (tdp / "hooks.mjs").write_text(_HOOKS_MJS)
        (tdp / "driver.mjs").write_text(_DRIVER_MJS)
        proc = subprocess.run(
            ["node", str(tdp / "driver.mjs"), str(CONSENT_DIR), scenario, json.dumps(opts)],
            capture_output=True, text=True, timeout=120, cwd=str(tdp),
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"harness scenario {scenario!r} failed (exit {proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    found = re.findall(r"^RESULT (\{.*\})$", proc.stdout, re.MULTILINE)
    assert found, f"no RESULT line for {scenario!r}:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads(found[-1])
    # The worker's `console.error` is a production SIGNAL, not noise: a propagated DDL failure is
    # NOT a transient blip, so a log line is the only thing an operator can ever act on.
    out["stderr"] = proc.stderr
    return out


# ── the mint route's refusals ───────────────────────────────────────────────

def test_the_mint_route_refuses_without_the_host_session_cookie() -> None:
    """401 `no_session` — and NOT 503. The split is property 3's whole value.

    A route that answered 503 here would be indistinguishable from a store outage, and the
    page's remedy ("go and sign in") would be attempted against a broken backend.
    """
    out = _run("mint_no_session")
    assert out["status"] == 401
    assert out["body"]["error"] == "no_session"


def test_the_mint_route_refuses_a_flow_this_bff_never_started() -> None:
    """The bind comes from the RECORDED attempt, so an unstarted flow cannot be minted for.

    Without this, the mint would be a general "sign any bind you like with the visitor's
    identity" oracle — which is not what an identity assertion may be.
    """
    out = _run("mint_no_attempt")
    assert out["status"] == 403
    assert out["body"]["error"] == "no_authorize_attempt"


def test_the_mint_route_refuses_a_flow_a_DIFFERENT_identity_started() -> None:
    """`consent_attempts.user_id` is load-bearing, not decorative.

    Without this refusal, a visitor signed in as B could mint an assertion into a flow A began
    — i.e. assert B's identity into A's approval. Deleting the branch used to leave the suite
    green, so this pins it.
    """
    out = _run("mint_foreign_attempt")
    assert out["status"] == 403, out
    assert out["body"]["error"] == "no_authorize_attempt"


def test_the_mint_scenario_actually_runs_as_the_identity_it_is_given() -> None:
    """The refusal above is only meaningful if the caller really IS somebody else.

    The mint scenarios ignored `sessionUserId` and always ran as `user-1`, so "B is refused" was
    measured with B replaced by the legitimate owner — an assertion that passes for the wrong
    reason (and would hide a threading regression). The SAME seeded row, owned by `user-2`, mints
    when the caller IS `user-2`: that is the positive half that proves the identity is threaded.
    """
    as_owner = _run("mint_foreign_attempt", sessionUserId="user-2")
    assert as_owner["status"] == 200, (
        "the owner of the flow was refused its own mint — the scenario is not running as the "
        f"identity it was given: {as_owner}")
    assert _run("mint_foreign_attempt", sessionUserId="user-1")["status"] == 403


def test_the_CORS_preflight_is_the_one_that_makes_the_credentialed_mint_reachable() -> None:
    """#10291 — the preflight was executed by no test, and it is the reachability half.

    The consent page mints from the AS origin with `credentials: "include"`. That call only happens
    if THIS route answers the preflight with the exact AS origin (never `*`), credentials allowed, and
    `POST` in the method list — so deleting or narrowing `preflight` makes the mint
    unreachable from the page while every other test in this file stays green. The arm drives the
    route's one exported handler (`onRequest`), which is what Pages invokes for an OPTIONS request.
    The two suffix
    look-alikes are pinned in the same arm because the refusal must carry NO
    `Access-Control-Allow-Origin`: a 403 with the header set still completes the browser call.
    """
    out = _run("mint_transport")
    allowed = out["cases"]["preflight_allowed"]
    assert allowed["status"] == 204, allowed
    assert allowed["allowOrigin"] == _AS_ORIGIN, (
        f"the preflight answered {allowed['allowOrigin']!r} — a wildcard or a misconfigured origin "
        "either breaks the credentialed mint (browsers refuse `*` with credentials) or opens it"
    )
    assert allowed["allowCredentials"] == "true", allowed
    assert "POST" in (allowed["allowMethods"] or ""), allowed
    assert "Content-Type" in (allowed["allowHeaders"] or ""), allowed
    assert allowed["vary"] == "Origin", (
        "a preflight answer that varies with the Origin header must say so, or a cache can serve "
        "one origin's answer to another"
    )
    for refused in out["cases"]["preflight_refused"]:
        assert refused["status"] == 403, refused
        assert refused["allowOrigin"] is None, (
            f"{refused['origin']} was refused 403 but handed an Allow-Origin header — with the "
            "header present the browser completes the credentialed call anyway"
        )


def test_the_mint_refuses_a_simple_cross_site_POST_by_MEDIA_TYPE_not_by_cookie() -> None:
    """#10291 — the 415 gate: the arm that stops a form post, which no preflight protects.

    `text/plain`, `application/x-www-form-urlencoded` and `multipart/form-data` are the three media
    types a cross-site HTML form can send WITHOUT a preflight, so the media-type check is the control
    that keeps a hostile page from reaching the mint with the visitor's cookie. Every case here is
    driven with **no** session cookie on purpose: the answer must be `415 unsupported_media_type`,
    never `401 no_session`, or the test would pass on a route that had lost the gate and refused for
    an unrelated reason.
    """
    out = _run("mint_transport")
    assert [c["mediaType"] for c in out["cases"]["wrong_media_type"]] == [
        "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"
    ]
    for case in out["cases"]["wrong_media_type"]:
        assert case["status"] == 415, case
        assert case["body"]["error"] == "unsupported_media_type", case


def test_a_method_that_is_neither_POST_nor_OPTIONS_is_answered_405_by_this_route() -> None:
    """#10291 — `onRequest` must own the refusal, not forward it.

    `next()` here would reach the ASSET SERVER (there is no other Function to chain to), whose 404
    carries no `Access-Control-Allow-Origin` — so the arm is driven with a `next()` that is
    FORBIDDEN to succeed: the harness records whether it was reached and answers 418 if it was.
    The 405 is where the refusal's CORS headers are attached, so without them the page sees a CORS
    failure instead of the refusal.
    """
    out = _run("mint_transport")
    for case in out["cases"]["wrong_method"]:
        assert case["status"] == 405, case
        assert case["body"]["error"] == "method_not_allowed", case
        assert case["nextCalled"] is False, (
            "the 405 forwarded to `next()`, which in Pages reaches the static asset server — its "
            f"404 carries no CORS header: {case}"
        )
        assert case["allowOrigin"] == _AS_ORIGIN, (
            "the 405 carries no Allow-Origin, so the page sees a CORS failure instead of the "
            "refusal"
        )


def test_a_non_POST_method_with_NO_origin_is_refused_instead_of_reflected() -> None:
    """The 405 path runs the exact-origin gate FIRST, so a caller with no `Origin` is refused.

    This route is credentialed and mints a bearer-equivalent assertion; §10 records that an absent
    `Origin` is refused here (unlike the BFF's other routes). The 403 must also carry no
    `Allow-Origin` — a refusal that reflects the caller's origin still completes the browser call.
    """
    out = _run("mint_transport")
    for case in out["cases"]["wrong_method_no_origin"]:
        assert case["status"] == 403, case
        assert case["body"]["error"] == "forbidden_origin", case
        assert case["allowOrigin"] is None, case


def test_the_token_route_exports_onRequest_and_no_verb_handler() -> None:
    """⛔ THE ROUTING CONTRACT: `onRequest` is the ONLY Pages handler `token.ts` may export.

    PRIMARY SOURCE — developers.cloudflare.com/pages/functions/api-reference: "The `onRequest`
    method will be called **unless a more specific `onRequestVerb` method is exported**. For
    example, if both `onRequest` and `onRequestGet` are exported, only `onRequestGet` will be
    called for GET requests." And: `onRequest` "will be invoked on all requests no matter what the
    request method is, as long as no specific request verb … is exported."

    So exporting a verb handler is not "a fast path apart" from `onRequest` — it TAKES the verb
    away from `onRequest`. At `cf6ccc129` this route exported `onRequestPost` + `onRequestOptions`
    + `onRequest`, and the 405 arm lived in the last of the three: for `GET`/`PUT`/`DELETE` the
    platform answered with a static 404 carrying no `Access-Control-Allow-Origin`, while the
    suite stayed green because it called `onRequest` directly and supplied the routing decision
    the platform makes. This pin exists because that mutation is INVISIBLE from the responses: no
    behavioural arm can distinguish "the 405 ran" from "the platform answered instead".

    Non-vacuity: at the pre-fix head this set was `['onRequest', 'onRequestOptions',
    'onRequestPost']` and the assertion fails on the first extra entry.
    """
    out = _run("mint_transport")
    assert out["handler_exports"] == ["onRequest"], (
        "the mint route exports a Pages handler besides `onRequest`: "
        f"{out['handler_exports']}. Cloudflare calls a verb export INSTEAD OF `onRequest`, so the "
        "405 arm in `onRequest` is dead for that verb and the refusal degrades to the platform's "
        "static 404 with no CORS header. Keep `mint`/`preflight` module-private and dispatch them "
        "from `onRequest`."
    )


def test_the_mint_route_allows_an_attempt_row_with_NO_owner_yet() -> None:
    """The cold-browser row is deliberately ownerless — pinning it stops a "fix" that refuses.

    A start runs BEFORE sign-in (that is the whole reason the hop exists), so its row cannot
    carry an owner. Refusing a NULL owner would break every cold browser; the null arm is
    therefore an intended pass, and the foreign-identity test above is what bounds it.
    """
    out = _run("mint_null_owner")
    assert out["status"] == 200, out
    assert out["body"]["token"].count(".") == 2


def test_the_mint_does_NOT_revalidate_the_grant_per_call_and_the_accessor_bounds_it() -> None:
    """The mint's comment claimed a provider-liveness check that the cached path never performs.

    Raised at `94906c6d0` as a P2 claim mismatch: the comment said the accessor "proves the session is
    LIVE against the provider, not merely un-expired in D1", while `getAccessTokenForSession` answers
    from D1 whenever the provider-issued token has more than `REFRESH_SKEW_MS` (60 s) left. The
    direction mattered — the claim was wrong in the PERMISSIVE direction, and it is the sentence a
    reader would lean on when deciding where a revoked grant is caught.

    Both halves are pinned, because a comment-only fix would leave either free to drift:
      * `cached_fresh` — inside the window the mint answers 200 with ZERO provider calls, i.e. a
        revocation is NOT detected per mint (the residual now recorded in the spec's §2.3);
      * `cached_then_refreshed` / `cached_then_revoked` — once the cache lapses the mint DOES reach the
        provider exactly once, and a revoked grant (`invalid_grant`) is a 401 `no_session`. That is the
        "detected at the next refresh" half of the corrected comment.

    The status alone would prove nothing: the cached and the refreshed path both answer 200, so the
    fetch COUNT is the only observable that separates them.
    """
    out = _run("mint_credential_resolution", cases={
        "cached_fresh": {"expiresInMs": 3_600_000, "responses": []},
        "cached_then_refreshed": {"expiresInMs": 1_000, "responses": [{"status": 200, "body": {
            "access_token": "a1", "refresh_token": "r1", "expires_in": 3600,
            "user": {"id": "user-1"}}}]},
        "cached_then_revoked": {"expiresInMs": 1_000,
                               "responses": [{"status": 400, "body": {"error": "invalid_grant"}}]},
    })
    by = {case["label"]: case for case in out["cases"]}
    assert set(by) == {"cached_fresh", "cached_then_refreshed", "cached_then_revoked"}, out

    assert "threw" not in by["cached_fresh"], by["cached_fresh"]
    assert by["cached_fresh"]["status"] == 200, by["cached_fresh"]
    assert by["cached_fresh"]["fetchCount"] == 0, (
        "the mint called the provider with a still-fresh cached access token — either "
        "`REFRESH_SKEW_MS` shrank to nothing or the accessor stopped answering from D1; the "
        "comment and the spec both state that this is the cached path, so a provider call here "
        f"means one of them is now wrong: {by['cached_fresh']}")

    assert by["cached_then_refreshed"]["fetchCount"] == 1, (
        "a stale cached token must reach the provider EXACTLY once — zero means the mint never "
        "checks the grant at all (revocation would never be detected), two means a refresh "
        f"stampede: {by['cached_then_refreshed']}")
    assert by["cached_then_refreshed"]["status"] == 200, by["cached_then_refreshed"]

    assert by["cached_then_revoked"]["fetchCount"] == 1, by["cached_then_revoked"]
    assert by["cached_then_revoked"]["status"] == 401, by["cached_then_revoked"]
    assert by["cached_then_revoked"]["body"]["error"] == "no_session", by["cached_then_revoked"]


def test_the_mints_comment_states_the_credential_bound_it_actually_has() -> None:
    """The claim lives in a COMMENT, so the file is where a revert would show up.

    The behavioural test above pins what the code does; this one pins that the sentence a reviewer
    reads says the same thing. The pre-fix text ("LIVE against the provider … a revoked provider
    grant would otherwise still mint") is asserted ABSENT by name, because that is the exact
    wording a future edit would restore from git history — and an over-strong claim here is how a
    real residual stops being looked for.
    """
    lines = (CONSENT_DIR / "token.ts").read_text().splitlines()
    call = next((i for i, line in enumerate(lines)
                 if "await getAccessTokenForSession(" in line), None)
    assert call is not None, "the mint no longer resolves the credential with the accessor"
    block: list[str] = []
    for line in reversed(lines[:call]):
        if not line.strip().startswith("//"):
            break
        block.insert(0, line)
    comment = "\n".join(block)
    assert comment, "no comment explains what the accessor buys at the mint site"
    assert "REFRESH_SKEW_MS" in comment, (
        "the comment must name the cache window it depends on, so the bound is checkable: "
        f"{comment}")
    assert "refresh" in comment.lower(), comment
    for stale_claim in ("LIVE against the provider",
                        "revoked provider grant would otherwise still mint"):
        assert stale_claim not in comment, (
            f"the comment restored the claim the cached path does not honour ({stale_claim!r}); "
            f"the accessor answers from D1 for up to one access-token lifetime: {comment}")


def test_the_mint_route_refuses_an_origin_that_is_not_the_as() -> None:
    """This is the one route the BFF opens cross-origin, so its allowlist is load-bearing."""
    out = _run("mint_cross_origin")
    assert out["status"] == 403
    assert out["body"]["error"] == "forbidden_origin"


def test_a_misconfigured_AS_origin_is_a_TYPED_503_at_the_MINT_too() -> None:
    """ONE binding, ONE treatment: the mint must not report an operator fault as a caller fault.

    PRE-FIX (measured at `cf6ccc129`'s successor): `token.ts::allowedOrigin` parsed
    `CONSENT_AS_ORIGIN` inside a `catch` that returned `null`, so a scheme-less binding — the
    natural slip for a knob this project tells operators to set per deployment — was
    indistinguishable from a HOSTILE caller: `403 forbidden_origin`, with nothing in the response
    and nothing in the logs naming the binding. `start.ts::parseAsOrigin` refuses the same value
    with a typed `503 as_origin_misconfigured` plus one log line (the cd340c836 fix); this arm is
    the mint's half of that parity, so an operator sees ONE answer for one mistake.

    The client-fault refusals are deliberately NOT changed by this: a genuinely hostile origin still
    gets the same `403 forbidden_origin` body (pinned by the test above), and the four
    byte-identical refusals the mint emits stay theirs to emit.
    """
    for bad in (
        "api.premiselabs.co",              # scheme-less: the operator slip
        "not a url at all",                # unparseable
        "javascript:alert(1)",             # parses alone, but is not an http(s) origin
    ):
        out = _run("mint_ok", asOrigin=bad)
        assert out["status"] == 503, (bad, out)
        assert out["body"] == {"error": "unavailable", "reason": "as_origin_misconfigured"}, (
            bad, out["body"])
        # ...and the operator's only signal. A silent refusal is indistinguishable from an outage.
        assert "CONSENT_AS_ORIGIN" in out["stderr"], (bad, out["stderr"][-600:])


def test_a_misconfigured_AS_origin_on_the_PREFLIGHT_is_a_503_with_no_CORS_header() -> None:
    """The preflight is a third call site, so it is pinned separately: a typed 503, no Allow-Origin.

    Reaching the credentialed mint requires THIS answer, so an unparseable binding must fail closed
    there too — and it must not hand a CORS header to a caller it has not verified.
    """
    out = _run("mint_transport")
    case = out["cases"]["preflight_misconfigured"]
    assert case["status"] == 503, case
    assert case["allowOrigin"] is None, case
    assert case["body"] == "", case


def test_the_mint_route_fails_closed_when_the_signing_key_is_absent() -> None:
    """§2.3: no default secret. Absent ⇒ 503 with a NAMED reason, never a minted token."""
    out = _run("mint_no_secret")
    assert out["status"] == 503, "an unprovisioned key must not mint anything"
    assert out["body"]["reason"] == "not_configured"


# ── the bridge itself: what TS mints, Python verifies ──────────────────────

def test_a_token_minted_by_the_bff_is_accepted_by_the_AS(monkeypatch) -> None:
    """THE test of this file, and the one that proves a BRIDGE rather than two agreeing mocks.

    The mint happens in TypeScript (the shipped `consent-bridge.ts::mintConsentToken` — NOT
    `consent-flow.ts`, which the purity guard forbids from holding an `async` function), the
    verification in Python
    (the shipped `tortoise/consent_token.py`). Any drift between them — the key order, the
    base64url encoding, the `aud`, the bind set, the HMAC input — reds this, where two
    same-language unit tests would both stay green and production would answer `invalid_token`
    with no other symptom.
    """
    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.setenv("CONSENT_TOKEN_ISSUER", _ISSUER)

    out = _run("mint_ok")
    assert out["status"] == 200, out
    token = out["body"]["token"]
    assert token.count(".") == 2, f"not a compact JWS: {token[:40]}"
    # `exp` is echoed so the page can show a stale-approval notice; it must match §2.2's TTL.
    assert isinstance(out["body"]["exp"], int)

    from tortoise.consent_token import verify_consent_token

    assertion = verify_consent_token(token, presented={
        "client_id": _PARAMS["client_id"],
        "redirect_uri": _PARAMS["redirect_uri"],
        "code_challenge": _PARAMS["code_challenge"],
        "state": _PARAMS["state"],
    })
    # Identity is the SESSION's user, never anything the caller sent.
    assert assertion["sub"] == "user-1"
    # ...and the token is bound to the flow the BFF recorded.
    assert assertion["bind"] == {
        "client_id": _PARAMS["client_id"],
        "redirect_uri": _PARAMS["redirect_uri"],
        "code_challenge": _PARAMS["code_challenge"],
        "state": _PARAMS["state"],
    }
    assert assertion["email"] is None, "email is display-only and must not be invented"


def test_the_mint_stamps_the_CURRENT_kid_and_the_AS_verifies_it_under_the_same_set(monkeypatch) -> None:
    """`token.ts`'s `kid` line is LOAD-BEARING, and this is the only arm that executes it.

    A key set on both halves makes the minter stamp the CURRENT kid and sign with that kid's bytes.
    If the route stamps anything else — `LEGACY_KID` via a deleted `const kid = consentCurrentKid(env);`
    — the AS selects a key by a name it does not hold and answers `401 invalid_token` on every
    redemption while the mint still answers `200`: the #10488 silent split, one field along, and
    invisible to the fingerprint (§2.5). Every other mint scenario builds its env through `env()`,
    which never sets `CONSENT_TOKEN_KEYS`, so `input.kid ?? LEGACY_KID` answered `"consent-1"` with
    or without that line — the mutant left the whole suite green, which is why the pin exists.
    """
    keys = f"old={_KEY_SET_OLD},new={_KEY_SET_NEW}"
    monkeypatch.setenv("CONSENT_TOKEN_KEYS", keys)
    monkeypatch.setenv("CONSENT_TOKEN_CURRENT_KID", "new")
    monkeypatch.setenv("CONSENT_TOKEN_ISSUER", _ISSUER)
    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)

    out = _run("mint_ok", keys=keys, currentKid="new")
    assert out["status"] == 200, out
    token = out["body"]["token"]

    import base64

    header_seg = token.split(".")[0]
    header = json.loads(base64.urlsafe_b64decode(header_seg + "=" * (-len(header_seg) % 4)))
    assert header["kid"] == "new", (
        f"the mint stamped kid {header['kid']!r} while resolving its signing key from a set whose "
        "current kid is 'new' — the AS selects the verification key BY that name, so every "
        "redemption would be refused with the mint still answering 200")

    # …and the OTHER half accepts it, under the same set: the stamp and the bytes agree ACROSS the
    # two languages, which is the property the split breaks and neither half can check alone.
    from tortoise.consent_token import verify_consent_token

    assertion = verify_consent_token(token, presented=_presented())
    assert assertion["sub"] == "user-1"


def _issuer_claim(token: str) -> str:
    """The minted token's `iss`, decoded but unverified — the exact bytes the AS compares."""
    import base64

    seg = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))["iss"]


def _presented() -> dict:
    return {
        "client_id": _PARAMS["client_id"],
        "redirect_uri": _PARAMS["redirect_uri"],
        "code_challenge": _PARAMS["code_challenge"],
        "state": _PARAMS["state"],
    }


def test_the_issuer_default_is_the_SAME_on_both_halves_and_ignores_APP_ORIGIN(monkeypatch) -> None:
    """`iss` has ONE knob and ONE default on both halves — and it is NOT `APP_ORIGIN`.

    `APP_ORIGIN` is a declared, `recommended` binding of this project, so an operator may set it
    explicitly. While the minter read it as an `iss` fallback and `consent_token_issuer()` did not,
    pointing it at any other host minted a token the AS then refused: the mint answered `200` and
    every redemption a silent `401 invalid_token`, with no other symptom. This runs the mint with
    `CONSENT_TOKEN_ISSUER` ABSENT and `APP_ORIGIN` set elsewhere, then hands the token to the
    shipped verifier (whose own `CONSENT_TOKEN_ISSUER` is unset too) — acceptance IS the agreement.
    """
    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.delenv("CONSENT_TOKEN_ISSUER", raising=False)

    out = _run("mint_ok", dropIssuer=True, appOrigin="https://preview.example")
    assert out["status"] == 200, out
    token = out["body"]["token"]
    assert _issuer_claim(token) == _ISSUER, (
        f"the minter stamped iss={_issuer_claim(token)!r}; it must default to the SAME literal the "
        "AS does, never to APP_ORIGIN — the AS does not read that binding, so deriving `iss` from it "
        "makes the mint succeed and every redemption fail")

    from tortoise.consent_token import verify_consent_token

    # Raises `401 invalid_token` if the two halves' defaults disagree. This is the assertion the
    # finding was about: the cross-half pin above it hardcodes both sides to the same value, so its
    # `??` short-circuited on `CONSENT_TOKEN_ISSUER` and never exercised a default at all.
    verify_consent_token(token, presented=_presented())


def test_a_padded_issuer_is_normalised_on_BOTH_halves(monkeypatch) -> None:
    """`consent_token_issuer()` does `.strip()`; the minter must trim too.

    The AS compares `iss` byte-exactly, so a padded `CONSENT_TOKEN_ISSUER` on the Pages side is
    another silent `401` — the same rule `CONSENT_TOKEN_SECRET`'s provenance documents at length,
    one field over.
    """
    padded = "  https://app.premiselabs.co  "
    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.setenv("CONSENT_TOKEN_ISSUER", padded)

    out = _run("mint_ok", issuer=padded)
    assert out["status"] == 200, out
    token = out["body"]["token"]
    assert _issuer_claim(token) == _ISSUER, (
        f"a padded issuer was stamped verbatim ({_issuer_claim(token)!r}) — the minter does not "
        "trim, so it disagrees with the AS the moment the value carries whitespace")

    from tortoise.consent_token import verify_consent_token

    verify_consent_token(token, presented=_presented())


def test_an_EMPTY_issuer_falls_through_to_the_default_on_BOTH_halves(monkeypatch) -> None:
    """An empty `CONSENT_TOKEN_ISSUER` is `or`-fallback, not `??`-fallback, on both sides.

    `"" ?? literal` yields `""` (a falsy value already set), while the AS's `configured or DEFAULT`
    yields the literal — so a `??` here would stamp `iss: ""` and fail every redemption. Absence and
    emptiness must resolve identically.
    """
    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.setenv("CONSENT_TOKEN_ISSUER", "")

    out = _run("mint_ok", issuer="")
    assert out["status"] == 200, out
    token = out["body"]["token"]
    assert _issuer_claim(token) == _ISSUER, (
        f"an empty issuer stamped {_issuer_claim(token)!r} instead of falling through to the "
        "default the AS uses")

    from tortoise.consent_token import verify_consent_token

    verify_consent_token(token, presented=_presented())


def test_the_minted_token_carries_a_fresh_single_use_nonce() -> None:
    """Two mints must never share a `jti`; reusing one would make the second redemption a replay.

    Cheap to check and expensive to get wrong: a constant/derived `jti` (e.g. hashed from the
    bind) would make every consent after the first answer "already redeemed".
    """
    first = _run("mint_ok")["body"]["token"]
    second = _run("mint_ok")["body"]["token"]
    import base64

    def payload(tok: str) -> dict:
        seg = tok.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))

    assert payload(first)["jti"] != payload(second)["jti"]


# ── the start route: record, advance, bounce, terminate ────────────────────

def test_start_advances_to_the_as_authorize_url_rebuilt_from_validated_params() -> None:
    """The advance target is the AS route, never this route.

    Advancing to the caller re-enters it and 302s forever (`ERR_TOO_MANY_REDIRECTS`) — the
    third P1 that shipped from PR #8438. This pins the target's origin and path.
    """
    out = _run("start_advance")
    assert out["status"] == 302
    location = out["location"]
    assert location.startswith(_AS_ORIGIN + "/oauth/authorize?"), location
    # The PKCE challenge and state survive the hop — losing either breaks the flow silently.
    assert "code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM" in location
    assert "state=state-xyz" in location
    assert "code_challenge_method=S256" in location
    # ...and the attempt was RECORDED, with the owner taken from the session.
    assert len(out["attempts"]) == 1
    assert out["attempts"][0]["user_id"] == "user-1"


def test_start_bounces_a_cold_browser_to_sign_in_and_returns_to_this_flow() -> None:
    """The case #3524 was reopened for: no cookies at all.

    The bounce must be same-origin and must carry this flow back as the return target, with
    `consent_retry=1` as the loop guard's carrier — so the return leg can tell "first attempt"
    from "we already tried and failed".
    """
    out = _run("start_cold_browser")
    assert out["status"] == 302
    location = out["location"]
    assert location.startswith("https://app.premiselabs.co/auth?"), location
    assert "consent_retry%3D1" in location or "consent_retry=1" in location
    assert "state%3Dstate-xyz" in location or "state=state-xyz" in location


def test_the_sign_in_bounce_lands_on_a_path_the_AUTH_PAGE_actually_keeps() -> None:
    """The bounce is only a bounce if the page it hands the visitor to KEEPS the return target.

    THIS IS THE TEST THAT WAS MISSING. The previous one asserts the `Location` string this route
    builds — which proves the bounce is well-formed and nothing about whether it survives. It did
    not: `/auth` serves `public/signup.html`, whose return-to block is allowlist-only and DROPS any
    `next` it does not admit, so a cold browser signed in and landed on the app root with the
    consent flow abandoned and `consent_retry=1` never coming back (the terminal-loop guard could
    therefore never fire). "Verify the artifact, not the send", one layer along.

    So this reads the ALLOWLIST OUT OF THE PAGE (the `var APP_RETURN_ROUTES`/`APP_SUBTREE_ROUTES`
    literals in `signup.html`, matched by the page's own rule) and asserts the exact pathname this
    route emits is admitted — plus that the SPA mirror agrees. It reds if the route's return target
    changes, or if the page's list loses it.
    """
    out = _run("start_cold_browser")
    assert out["status"] == 302, out
    next_value = parse_qs(urlparse(out["location"]).query)["next"][0]
    return_path = urlparse(next_value)
    assert return_path.path.startswith("/api/consent/start"), next_value

    verdict = _run(
        "allowlist_check",
        html=str(SIGNUP_HTML),
        authBounce=str(AUTH_BOUNCE),
        pathname=return_path.path,
    )
    assert verdict["pageAllowed"], (
        f"`/auth` (public/signup.html) DROPS the return target {return_path.path!r}; its allowlist "
        f"is {verdict['routes']} (subtrees {verdict['subtrees']}). The visitor signs in and lands "
        "on the app root with the consent flow abandoned."
    )
    assert verdict["moduleAllowed"], (
        "the SPA mirror (src/authBounce.js) disagrees with the page it mirrors"
    )


def test_start_is_terminal_on_the_return_leg_when_still_unsigned() -> None:
    """A second hop can only bounce, so it stops — terminal 200, never another 302 (#3485)."""
    out = _run("start_terminal_after_retry")
    assert out["status"] == 200, "a signed-out return leg must not bounce again"
    assert out["body"]["action"] == "terminal"
    assert out["body"]["reason"] == "loop"


# #10865 Option A: the two non-refusal JSON arms are content-negotiated. Both present sentinel query
# values so the HTML pages are proved to echo ZERO request bytes.
_NEGOTIATED_ARMS = [
    (
        "start_validate",
        dict(
            _PARAMS,
            client_id="echo-sentinel-client",
            state="echo-sentinel-state" + "x" * 600,
            attempt_key="echo-sentinel-attempt",
        ),
        400,
        "invalid_request",
        '{"error":"invalid_request","message":"state is too long"}',
    ),
    (
        "start_terminal_after_retry",
        dict(
            _PARAMS,
            client_id="echo-sentinel-client",
            state="echo-sentinel-state",
            attempt_key="echo-sentinel-attempt",
        ),
        200,
        "terminal",
        '{"action":"terminal","reason":"loop"}',
    ),
]

_HTML_PREF_ACCEPTS = [
    "text/html",
    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "text/html;q=1, application/json;q=0.5",
    "application/json;q=0.5, text/html;q=1",
    "text/*",
    "TEXT/HTML",
    "text/html;q=0.9, application/json;q=0.8",
    # Specificity beats a wildcard's higher q: exact text/html (0.5) and exact application/json
    # (0.1) both override */* (0.9), so HTML wins. This row discriminates RFC 9110 §12.5.1
    # specificity from a highest-q-wins or first-match-wins parser.
    "*/*;q=0.9, text/html;q=0.5, application/json;q=0.1",
]

_NON_HTML_ACCEPTS = [
    None,  # missing Accept
    "",
    "application/json",
    "*/*",
    "application/json, text/html",  # tie -> keep the existing JSON contract
    "text/html;q=0.8, application/json;q=0.8",  # quality tie -> JSON
    "application/json;q=1, text/html;q=0.5",
    "text/html;q=0.5, application/json;q=1",
    "text/html;q=0, */*;q=1",  # text/html explicitly refused
    # Distinguishes an honoured q=0 from a parser that defaults an explicit 0 to 1: with HTML
    # refused and JSON acceptable at 0.5, the JSON contract must survive.
    "text/html;q=0, application/json;q=0.5",
    "application/xhtml+xml",
    "garbage",
]


@pytest.mark.parametrize("accept", _HTML_PREF_ACCEPTS)
@pytest.mark.parametrize("scenario,params,status,reason,json_body", _NEGOTIATED_ARMS)
def test_content_negotiation_returns_a_safe_page_when_accept_prefers_html(
    scenario: str, params: dict, status: int, reason: str, json_body: str, accept: str,
) -> None:
    """A browser `Accept` preferring text/html gets a safe page, with status and reason kept."""
    out = _run(scenario, params=params, accept=accept)
    # Same page contract as the refusal arms: status unchanged, machine reason in the header,
    # no script/link/origin, no request bytes echoed, no-store, and no affordance/redirect.
    _assert_refusal_page(out, reason, status)
    assert out["nosniff"] == "nosniff", (accept, out)
    assert out["frameOptions"] == "DENY", (accept, out)
    assert out["hsts"] == "max-age=31536000; includeSubDomains", (accept, out)
    assert (out["referrerPolicy"] or "").lower() == "no-referrer", (accept, out)
    csp = out["csp"] or ""
    assert "default-src 'none'" in csp, (accept, csp)
    assert "http://" not in csp and "https://" not in csp and "*" not in csp, (accept, csp)
    body = out["bodyText"]
    for sentinel in (
        "echo-sentinel-client",
        "echo-sentinel-state",
        "echo-sentinel-attempt",
    ):
        assert sentinel not in body, (
            f"the negotiated page echoes {sentinel!r} from the request — {accept!r}")
    assert "start the connection again" in body, (
        f"the negotiated page offers no way forward for Accept: {accept!r}")
    if reason == "terminal":
        assert "sign-in" in body.lower(), (
            f"the terminal page does not name the failed sign-in for Accept: {accept!r}")
        assert "reloading this page will not help" in body.lower(), (
            f"the terminal page offers a dead-end reload for Accept: {accept!r}")
    else:
        assert "incomplete" in body.lower(), (
            f"the invalid_request page does not name the incomplete link for Accept: {accept!r}")


@pytest.mark.parametrize("accept", _NON_HTML_ACCEPTS)
@pytest.mark.parametrize("scenario,params,status,reason,json_body", _NEGOTIATED_ARMS)
def test_content_negotiation_preserves_exact_json_for_non_html_callers(
    scenario: str, params: dict, status: int, reason: str, json_body: str, accept: str | None,
) -> None:
    """Every non-HTML caller gets the exact pre-existing JSON body and status byte-for-byte."""
    out = _run(scenario, params=params, accept=accept)
    assert out["status"] == status, (accept, out)
    assert out["location"] is None, (accept, out)
    assert out["bodyText"] == json_body, (
        f"the JSON contract changed for Accept={accept!r}: {out['bodyText']!r} != {json_body!r}")
    assert out["body"] == json.loads(json_body), (accept, out["body"])
    assert (out["contentType"] or "").lower().startswith("application/json"), (
        accept, out["contentType"])
    assert out["refusal"] is None, (
        f"a JSON response carried x-consent-refusal for Accept={accept!r}: {out['refusal']!r}")


_CROSS_HALF_URIS = [
    # https — the ordinary case
    "https://client.example/cb",
    # RFC 8252 §7.3 loopback, in every form the AS accepts
    "http://localhost:6277/cb",
    "http://127.0.0.1:1234/cb",
    "http://127.0.0.5:9999/cb",          # anywhere in 127.0.0.0/8, not just .0.0.1
    "http://[::1]:6277/cb",              # WHATWG keeps the brackets: `=== "::1"` is dead code
    "http://[0:0:0:0:0:0:0:1]:6277/cb",  # expanded IPv6 loopback
    # the beta's only native-scheme harness (oauth.py::_NATIVE_REDIRECT_SCHEMES)
    "cursor://anysphere.cursor-mcp/oauth/callback",
    # refused by both — http on a non-loopback host
    "http://client.example/cb",
    # refused by both — schemes that are neither https, loopback http, nor allowlisted native
    "ftp://client.example/cb",
    "javascript:alert(1)",
    "data:text/html,x",
    "https://",
    # refused by both — a fragment is never a valid redirect component (RFC 6749 §3.1.2),
    # including the BARE trailing `#` whose fragment parses as empty
    "https://client.example/cb#frag",
    "https://client.example/cb#",
    # refused by both — bytes we refuse to reason about (a real parser differential)
    "https://client.example/cb\\x",
    # refused by both — unspecified, not loopback
    "http://0.0.0.0:1/cb",
    # ── the IPv4-MAPPED IPv6 forms: the AS ACCEPTS these (`ipaddress.is_loopback` is True), so a
    # mirror that only knew `::1` refused a redirect the client had already registered.
    "http://[::ffff:127.0.0.1]:1234/cb",
    "http://[::ffff:7f00:1]:1234/cb",
    "http://[::ffff:127.1.2.3]/cb",
    # ⛔ EVERY zero-padded / compressed spelling of `::1` must be accepted, because `ipaddress`
    # normalises before it decides. Enumeration is unbounded, so the code expands the address —
    # these rows are what makes that observable (13 spellings were refused while the table stayed
    # green, which is how the enumerated version survived a review round).
    "http://[::01]:6277/cb",
    "http://[::0001]:6277/cb",
    "http://[0::1]:6277/cb",
    "http://[::0:0:1]:6277/cb",
    "http://[0000::1]:6277/cb",
    "http://[0:0:0:0:0:0:0:01]:6277/cb",
    "http://[0:0:0:0:0:ffff:127.0.0.1]:6277/cb",
    # `fill = 1` — the maximally compressed spelling, which is the boundary of the `::` expansion
    "http://[::0:0:0:0:0:0:1]:6277/cb",
    # the mapped rule's REFUSAL half: without these, `return isV6Loopback || mapped` keeps the suite
    # green while accepting `http://[::ffff:126.0.0.1]/cb` — an http redirect to a NON-loopback host
    # that the AS refuses.
    "http://[::ffff:126.0.0.1]/cb",
    "http://[::ffff:10.0.0.1]/cb",
    # leading/trailing SPACES are stripped by BOTH parsers, so these must be ACCEPTED (refusing
    # them was a real divergence: the AS registers and accepts the uri, and a browser navigates it).
    " https://client.example/cb",
    "http://127.0.0.1:1234/cb ",
    # the USERINFO/HOST boundary is the LAST `@` (`urlsplit` and WHATWG agree). A single-`@` row
    # cannot pin that: both choices give the same verdict, so `indexOf("@")` survived the suite
    # while refusing a registrable loopback redirect.
    "http://a@b@127.0.0.1:6277/cb",
    "http://localhost@evil.example/cb",
    # stray brackets in the authority: `urlsplit` RAISES, so the AS refuses; WHATWG parses it, so an
    # unguarded mirror ACCEPTED it and 302d to an AS that answers 400.
    "http://u[ser@127.0.0.1/cb",
    "https://u[ser:pw@client.example/cb",
    # a native scheme must NAME a destination, or the consent page navigates an app handler to
    # nothing. These are refused by both; without them the whole branch could be deleted verbosely.
    "cursor:",
    "cursor://",
    "cursor:?q",
    # the IPv4 guards: leading-zero octets are ambiguous to `ipaddress` (it REFUSES them) while
    # WHATWG reads them as decimal, and an octet above 255 makes WHATWG refuse the parse entirely.
    "http://127.000.000.001/cb",
    "http://127.0.0.256/cb",
    # ── spellings where WHATWG and `urlsplit` see DIFFERENT HOSTS. For **http** that changes the
    # verdict: `new URL` rewrites these into 127.0.0.1, but `urlsplit` reports them verbatim so
    # `_is_loopback` says no and the AS REFUSES — a BFF that accepted one would advance a flow the
    # AS then refuses.
    "http://127.1/cb",
    "http://2130706433/cb",
    "http://127.0.0.1./cb",
    "http://0.0.0.0x7f000001/cb",
    "https:client.example/cb",
    "http:localhost:6277/cb",
    # ⛔ ...but for **https** it does NOT: the AS's https branch only requires a truthy hostname and
    # never consults `_is_loopback`, so it accepts every normalised spelling. Refusing them here
    # was a real defect (round 4): a client that registered one could never start the bridge, and
    # the message blamed its `redirect_uri`. Same family, opposite verdict — so both are pinned.
    "https://127.1/cb",
    "https://2130706433/cb",
    "https://127.0.0.1./cb",
    "https://client%2Eexample/cb",
    "https://münchen.example/cb",
    # both accept (case, userinfo and an explicit default port are read the same by both)
    "HTTP://LOCALHOST:6277/cb",
    "https://user:pw@client.example/cb",
]

# ⛔ DELIBERATELY ONE-DIRECTIONAL, and named rather than tolerated. `urlsplit` never validates the
# port, so the AS accepts a URI no browser can navigate (WHATWG refuses to parse it, which is why
# the BFF answers "must be an absolute URI"). Being STRICTER here costs a client a 400 at consent
# start; being laxer would hand the browser a target it cannot reach. Asserted in the direction that
# matters (BFF refuses, AS accepts) so the divergence cannot silently grow into a class.
_BFF_STRICTER_THAN_AS = [
    "https://client.example:99999/cb",
    "https://client.example:abc/cb",
    "https://127.0.0.256:6277/cb",
]


def test_the_redirect_uri_rule_agrees_with_the_AS() -> None:
    """ONE table, BOTH halves. A BFF that refuses what the AS accepts kills a consented flow.

    The BFF's first predicate was an approximation of `tortoise/oauth.py::_valid_redirect_uri`,
    and every way it differed was silent in the same direction: it refused `cursor://` (so the
    beta's only native-scheme harness could not use the bridge AT ALL), it was dead code on IPv6
    loopback (`new URL("http://[::1]:9/cb").hostname` is `"[::1]"`, brackets included), and it
    dropped the rest of `127.0.0.0/8`. The visitor consents, then the flow dies at the BFF with a
    message blaming their redirect URI.

    Two copies cannot be prevented — Python cannot import TypeScript — so the pair is pinned HERE:
    hand the same list to both and require the same verdict. Adding a scheme to one side alone now
    reds this test instead of producing that silent refusal.
    """
    from tortoise.oauth import _valid_redirect_uri

    out = _run("redirect_uri_table", uris=_CROSS_HALF_URIS)
    disagreements = []
    for row in out["verdicts"]:
        as_verdict = _valid_redirect_uri(row["uri"])
        if bool(row["accepted"]) != as_verdict:
            disagreements.append((row["uri"], row["accepted"], as_verdict, row["reason"]))
    assert not disagreements, (
        "the BFF's redirect_uri rule disagrees with the AS's on: "
        + ", ".join(
            f"{uri!r} (BFF accepted={bff}, AS accepted={as_}){'' if bff else f' — {why}'}"
            for uri, bff, as_, why in disagreements
        )
    )
    # NON-VACUITY: the table must contain both verdicts, or it proves only one direction.
    accepted = {row["accepted"] for row in out["verdicts"]}
    assert accepted == {True, False}, f"the table is one-sided: {accepted}"


def test_the_loopback_verdict_does_not_depend_on_the_interpreter_patch_level(monkeypatch) -> None:
    """The mapped-loopback verdict is OURS, not the interpreter's (gh-117566).

    `test_the_redirect_uri_rule_agrees_with_the_AS` above carries the mapped-loopback rows, and it is
    therefore only a real guard on interpreters where the stdlib is WRONG. Before CPython 3.12.7
    `IPv6Address.is_loopback` was `self._ip == 1`, so `::ffff:127.0.0.1` was NOT loopback; from 3.12.7
    it is. CI resolves `python-version: '3.12'` to the LATEST patch, i.e. the fixed one — so without
    this test, deleting `_is_loopback`'s `ipv4_mapped` normalisation reds nothing anywhere and the
    regression returns invisibly.

    Pin the VERDICT, not the interpreter: force the pre-3.12.7 semantics and require our rule to be
    unaffected in both directions (a mapped loopback is loopback; a mapped private address is not).
    """
    import ipaddress

    from tortoise.oauth import _is_loopback

    monkeypatch.setattr(ipaddress.IPv6Address, "is_loopback", property(lambda self: self._ip == 1))
    assert _is_loopback("::ffff:127.0.0.1") is True, (
        "a mapped loopback was refused on the interpreter's say-so — `_is_loopback` no longer "
        "normalises `ipv4_mapped` itself, so the verdict returns to depending on the PATCH level"
    )
    assert _is_loopback("::ffff:10.0.0.1") is False, (
        "a mapped private address was accepted as loopback — the normalisation over-reached"
    )


def test_the_BFF_is_stricter_than_the_AS_only_where_a_parse_differs_hopelessly() -> None:
    """The named, one-directional divergence — pinned so it cannot grow into a class.

    A row exists here only if a browser could not navigate the URI either, and the check below
    proves that CLAIM rather than restating it: the last assertion requires WHATWG (the parser every
    one of those browsers runs) to refuse the uri outright. Stricter-then costs a client a 400 at
    start; laxer would hand the browser a target it cannot parse.
    """
    from tortoise.oauth import _valid_redirect_uri

    out = _run("redirect_uri_table", uris=_BFF_STRICTER_THAN_AS)
    for row in out["verdicts"]:
        assert not row["accepted"], f"expected the BFF to refuse {row['uri']!r}: {row}"
        assert _valid_redirect_uri(row["uri"]), (
            f"{row['uri']!r} is no longer accepted by the AS either — remove it from "
            "_BFF_STRICTER_THAN_AS, it is no longer a divergence"
        )
        parsed = subprocess.run(
            ["node", "-e", "try{new URL(process.argv[1]);console.log('PARSED')}"
             "catch(e){console.log('REFUSED')}", row["uri"]],
            capture_output=True, text=True, timeout=60,
        )
        assert parsed.stdout.strip() == "REFUSED", (
            f"{row['uri']!r} IS parseable by WHATWG, so a browser can navigate it — refusing it "
            "is a real divergence, not the tolerated kind"
        )


def test_the_return_leg_never_nulls_a_recorded_owner() -> None:
    """A re-entry WITHOUT a session must not erase the owner an earlier leg recorded.

    The start route records the attempt on BOTH legs, and on the return leg it re-records the SAME
    row keyed by `state`. The write is `user_id=COALESCE(consent_attempts.user_id, excluded.user_id)`
    — EXISTING first — precisely so a cold-browser re-entry (or a stale tab) cannot null a known
    owner: with a plain assignment, the next person to arrive signed in as someone else passes the mint's
    `attempt.user_id !== row.user_id` check — which is the check
    `test_the_mint_route_refuses_a_flow_a_DIFFERENT_identity_started` exists to prove — and mints an
    assertion into a flow another identity began. Nothing pinned that COALESCE before: the D1
    double restated the rule in JavaScript, so deleting it from the SQL left every test green.
    """
    owner = "user-1"
    seeded = [{
        "state": "state-xyz", "client_id": "client-abc",
        "redirect_uri": "https://client.example/cb",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "scope": "mcp", "resource": None, "user_id": owner,
        "created_at": 0, "expires_at": 9_999_999_999_999,
    }]
    out = _run("start_terminal_after_retry", seededAttempts=seeded)
    assert out["status"] == 200, out
    rows = [r for r in out["attempts"] if r["state"] == "state-xyz"]
    assert len(rows) == 1, rows
    assert rows[0]["user_id"] == owner, (
        f"the return leg nulled the owner ({rows[0]['user_id']!r}) — a different identity could "
        "then mint into this flow, which is what the mint's foreign-owner refusal prevents"
    )


def test_the_native_scheme_allowlist_is_the_same_set_on_both_halves() -> None:
    """A one-sided extension of `_NATIVE_REDIRECT_SCHEMES` must red HERE, not in production.

    The table below cannot catch it: it only covers the schemes already in it, so adding `vscode`
    to one half alone left every test green — and the incident that shape re-enables is `cursor://`:
    the AS registers and authorizes the native-scheme redirect, then `/api/consent/start` answers
    400 "must use https" AFTER the visitor has consented. `oauth.py`'s own note invites the one-line
    extension ("Extending it is a reviewed one-line change with a test"), so the test has to exist.
    """
    from tortoise.oauth import _NATIVE_REDIRECT_SCHEMES

    out = _run("native_schemes")
    ts_schemes = set(out["schemes"])
    as_schemes = set(_NATIVE_REDIRECT_SCHEMES)
    assert ts_schemes == as_schemes, (
        "the private-use scheme allowlist drifted between the halves: "
        f"BFF-only={sorted(ts_schemes - as_schemes)}, AS-only={sorted(as_schemes - ts_schemes)}. "
        "An AS-only scheme means /api/consent/start refuses a redirect the AS just authorized."
    )
    # ...and each one must actually be ACCEPTED by the BFF, so the set equality cannot hold over a
    # rule that refuses natives outright.
    uris = [f"{scheme}://client.example/cb" for scheme in sorted(as_schemes)]
    for row in _run("redirect_uri_table", uris=uris)["verdicts"]:
        assert row["accepted"], f"the BFF refuses the AS's own native scheme: {row}"


def _key_from_authorize(location: str | None) -> str:
    """The attempt key on the AS authorize URL — the carriage the MINT's caller actually has."""
    assert location, "an advance must answer a redirect to the AS"
    keys = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query).get("attempt_key")
    assert keys, (
        "the authorize URL carries NO attempt key — the consent page (the mint's ONLY documented "
        f"caller, §2.3) could never present one, so every mint would answer 403: {location!r}")
    return keys[0]


def test_the_key_the_page_receives_is_the_key_the_mint_accepts() -> None:
    """THE end-to-end carriage: `start` → the AS page's URL → `POST /api/consent/token` → 200.

    Nothing pinned this before. The mint tests seeded their own row and hash, and `start`'s tests
    only checked that SOME key came back in the app-origin return target — so a key that never
    reached the page (the mint's only caller) would have failed every real mint with
    `403 no_authorize_attempt` the moment step 4 wired the call: the visitor approves, the flow dies
    after consent. Measured here across the two routes, which is the only place the property lives.
    """
    advanced = _run("start_signed_in")            # signed in: the decision is `advance`
    assert advanced["status"] == 302, advanced
    key = _key_from_authorize(advanced["location"])

    minted = _run("mint_ok", seededAttempts=advanced["attempts"], attemptKey=key)
    assert minted["status"] == 200, (
        f"the key handed to the AS page was REFUSED by the mint: {minted['body']}")


def test_the_mints_store_fault_is_also_a_typed_503_with_a_log_line() -> None:
    """The read-fault arm of the MINT, pinned separately from `start`'s.

    Only `start_*` scenarios could throw, so deleting the mint's `console.error` (or turning its
    typed 503 into a 500) left the whole file green: a failed `ALTER TABLE` would then leave every
    `/api/consent/token` answering 503 with nothing in the logs to act on — the symptom the
    DDL-propagation fix exists to remove.
    """
    out = _run("mint_ok", storeThrows=True)
    assert out["status"] == 503, out
    assert out["body"] == {"error": "unavailable", "reason": "consent_store_unavailable"}, out["body"]
    assert "consent attempt read failed" in out["stderr"], (
        f"the mint's store fault was SILENT: {out['stderr'][-600:]!r}")


def test_a_GENUINE_DDL_fault_PROPAGATES_and_the_duplicate_column_does_not() -> None:
    """`ensureColumn` swallows ONLY `duplicate column name` — the mint half of that property.

    The tests above (and `test_a_store_fault_is_a_typed_503_and_never_a_redirect`) pin the
    OBSERVABILITY half of a store fault: the log line, the typed body, the missing `Location`. They
    cannot pin the PROPAGATION half, because `FakeD1`'s `storeThrows` fires on ANY statement naming
    the table — including the `CREATE TABLE IF NOT EXISTS` — so `ensureColumn`'s `ALTER TABLE` is
    never even reached. Measured: with the old double both of these left the file fully green: (a)
    `ensureColumn`'s catch widened to `catch { return; }`, (b) the call site replaced by a local
    swallow-all. Both are the same shipped regression — a genuinely failed `ALTER TABLE` swallowed,
    leaving a half-evolved schema that 503s with nothing anywhere to act on, which is precisely the
    silence `start.ts`'s ATTEMPT-WRITE `try`/`catch` exists to break (it logs `consent attempt write
    failed`; the session-read catch above it exists for a different reason - an untyped 500).

    SQLite makes this a MESSAGE question and not a code one: a duplicate column and a genuine DDL
    failure both surface as SQLITE_ERROR (https://sqlite.org/rescode.html §4 — the primary result
    code is the same; only the text differs), so `ddlFault` injects both texts on `ALTER TABLE`
    only, and the two arms below are the two directions of the `only`.
    """
    # A genuine fault must PROPAGATE to the route's own catch — typed 503, logged, never a mint.
    faulted = _run("mint_ok", ddlFault="fault")
    assert faulted["status"] == 503, (
        f"a genuine DDL failure was SWALLOWED and the mint carried on: {faulted}")
    assert faulted["body"] == {
        "error": "unavailable", "reason": "consent_store_unavailable"}, faulted["body"]
    assert "consent attempt read failed" in faulted["stderr"], (
        f"a propagated DDL failure answered 503 with NO log line: {faulted['stderr'][-600:]!r}")
    # ... and the duplicate-column error (what every already-evolved database produces) must NOT be
    # propagated: it is the normal path, so swallowing it is load-bearing in its own direction.
    evolved = _run("mint_ok", ddlFault="duplicate")
    assert evolved["status"] == 200, (
        f"`duplicate column name` was PROPAGATED, so an already-evolved database could never mint: {evolved}")


def test_the_keys_HOLDER_renews_the_attempt(monkeypatch) -> None:
    """The mirror of the test below, and the half nothing pinned.

    `CONSENT_ATTEMPT_TTL_S` exists to outlive the sign-in round trip, and the return leg's renewal
    is the only thing that gives a slow round trip that window. Measured gap: setting the renewal
    arm to a no-op (`THEN consent_attempts.expires_at`) left every route test green, so a visitor
    whose provider round trip outlived 15 minutes would come back to an expired row and get
    `403 no_authorize_attempt` AFTER approving — with no test able to red it.
    """
    # The hash is plain SHA-256 hex — computed here independently of the shipped helper, so this
    # also pins the digest choice the row is keyed on.
    #
    # ⛔ The key is a MINTED one (#10794): `expires_at` is refreshed only when the presented key
    # proves ownership, and `start.ts` now establishes that with a MAC. An arbitrary literal here
    # would be treated as absent — the row would not renew, and this test would red for a reason it
    # is not about (the refusal arm has its own test).
    import hashlib
    holder_key = _as_minted_key(monkeypatch)
    from_hash = hashlib.sha256(holder_key.encode()).hexdigest()
    seeded = [{
        "state": "state-xyz", "client_id": "client-abc",
        "redirect_uri": "https://client.example/cb",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "scope": "mcp", "resource": None, "user_id": None,
        "created_at": 0, "expires_at": 1_000, "attempt_key_hash": from_hash,
    }]
    out = _run("start_signed_in", seededAttempts=seeded, sessionUserId="user-1",
               params=dict(_PARAMS, attempt_key=holder_key))
    row = out["attempts"][0]
    assert row["expires_at"] > 1_000, (
        "the key's HOLDER did not renew the attempt — a sign-in round trip that outlives the TTL "
        f"returns to a dead row and the visitor is refused after approving: {row}")


def test_a_keyless_re_entry_does_not_renew_the_attempt() -> None:
    """`expires_at` is refreshed only by the key's holder.

    Refreshing it unconditionally made every TTL a lie in one direction: any caller naming a `state`
    — including a DEAD pre-column row's — could keep the row alive forever, so "expires in 15
    minutes" bounded nothing and a dead row shadowed the visitor's retries indefinitely.
    """
    seeded = [{
        "state": "state-xyz", "client_id": "client-abc",
        "redirect_uri": "https://client.example/cb",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "scope": "mcp", "resource": None, "user_id": "user-1",
        "created_at": 0, "expires_at": 9_999_999_999_998, "attempt_key_hash": "a" * 64,
    }]
    out = _run("start_signed_in", seededAttempts=seeded, sessionUserId="user-2",
               params=dict(_PARAMS, attempt_key="b-attempt-key"))
    assert out["attempts"][0]["expires_at"] == 9_999_999_999_998, (
        "a caller holding no valid key RENEWED the attempt's lifetime "
        f"({out['attempts'][0]['expires_at']}) — a dead or foreign row can then be kept alive forever")


def test_the_attempt_can_be_MINTED_AGAIN_for_step_4s_recovery() -> None:
    """The residual, PINNED so it can be neither claimed away nor narrowed silently.

    `jti` bounds a TOKEN: one token cannot yield two authorization codes. It does NOT bound the
    APPROVAL — this route does not consume the attempt — and that is deliberate, because step 2
    spends the nonce BEFORE the insert and therefore costs a RE-MINT rather than a re-login when
    `issue_auth_code` refuses afterwards (`hosted_api.py`: "step 4's page mints again on load").
    A second mint for the same attempt is the recovery path, so it must keep working; the comment on
    the `jti` field and `consent_token.py`'s docstring now say exactly that instead of claiming the
    stronger bound. Making the attempt single-use would be a step-2/step-3 contract change, and this
    test is what forces that to be a decision rather than an accident.
    """
    out = _run("mint_twice")
    first, second = out["first"], out["second"]
    assert first["status"] == 200, first
    assert second["status"] == 200, (
        f"a re-mint of the SAME attempt was refused, so step 4's post-spend recovery is broken: "
        f"{second['body']}")
    assert first["body"]["token"] != second["body"]["token"], (
        "the same assertion was returned twice — a replayed token, not a fresh jti")
    assert len(out["rowsAfter"]) == 1, (
        "the second mint created a second attempt row — the re-mint must reuse the recorded one")

    # ⚠️ ONE PROCESS, ONE DATABASE. This test previously called `_run("mint_ok")` twice, which spawns
    # a fresh Node process and a fresh in-memory `DatabaseSync` per call — it asserted 200/200 about
    # two UNRELATED flows and could never red for a single-use mutation. `mint_twice` drives both
    # requests inside one driver run, so this now pins the real behaviour: the attempt is not
    # consumed, and making it single-use (the deferred contract change named in §2.2 and
    # `consent_token.py`) would red this instead of shipping silently into step 4.


def test_a_json_body_that_is_not_an_object_is_a_typed_400_not_an_untyped_500() -> None:
    """`request.json()` resolves with ANY JSON value — `null` included — so "the parse succeeded"
    is not "there is an object to read".

    The route's own contract is typed refusals (`401 no_session` / `503 unavailable` + named 4xx),
    and the sibling route names an untyped 500 as the state a page cannot tell apart from a bug in
    itself. The body is read BEFORE the session cookie, so this arm is reachable with no credential
    at all: `Origin` (an ordinary request header) plus `Content-Type: application/json` and the
    four bytes `null`. Pre-fix that last shape threw `TypeError: Cannot read properties of null`
    out of the mint handler, which Pages answers as an untyped 500.

    The message is pinned, not just the status: the simpler-looking fix
    `((await request.json()) ?? {}) as Record<string, unknown>` also stops the throw, but it reports
    a *missing `state`* for a body that was the wrong SHAPE — so a revert to it reds here even
    though it would pass a status-only assertion.

    Nothing in the suite sent such a body before (every mint scenario supplies a well-formed
    object), so this arm was unpinned in both directions.
    """
    bodies = {
        "null": "null",
        "array": "[]",
        "number": "5",
        "string": '"state-xyz"',
        "boolean": "true",
    }
    out = _run("mint_non_object_body", bodies=bodies)
    assert len(out["cases"]) == len(bodies), out
    for case in out["cases"]:
        assert "threw" not in case, (
            f"the mint THREW on the JSON body {case['text']!r} instead of refusing it "
            f"({case.get('threw')}) — an uncaught throw out of the handler is an UNTYPED 500, and "
            "this route answers a caller who holds no credential")
        assert case["status"] == 400, (
            f"JSON body {case['text']!r} answered {case['status']}, not a typed 400: {case}")
        assert case["body"] == {
            "error": "invalid_request", "message": "Body must be a JSON object."}, (
            f"JSON body {case['text']!r} was refused for the wrong reason: {case['body']}")
    # …and the guard is not a blanket refusal of the route: the object form still mints.
    assert _run("mint_ok")["status"] == 200


def test_the_four_refusals_are_byte_identical() -> None:
    """Same-403-is-not-an-oracle, pinned by BODY, not by status.

    A mutant that answered a distinguishable body for the mismatch arm (`attempt_key_mismatch`)
    passed the status-only assertions while handing a `state`-guesser a way to tell a real flow from
    a guess. All four arms — no key, wrong key, a pre-column row, an unrecorded `state` — must be
    the same bytes.
    """
    arms = {
        "absent": _run("mint_ok", omitKey=True),
        "wrong": _run("mint_ok", attemptKey="not-the-key"),
        "pre_column": _run("mint_ok", seededKeyHash=None),
        "unknown_state": _run("mint_no_attempt"),
    }
    bodies = {}
    for name, out in arms.items():
        assert out["status"] == 403, (name, out)
        bodies[name] = json.dumps(out["body"], sort_keys=True)
    assert len(set(bodies.values())) == 1, (
        f"the refusals are DISTINGUISHABLE, so the mint is a `state`/key oracle: {bodies}")


def test_a_store_fault_is_a_typed_503_and_never_a_redirect() -> None:
    """The gate must fail CLOSED when the store cannot answer.

    `FakeD1` never threw, so nothing redded if the route were changed to continue past a store
    fault — which would make the ownership check fail OPEN (no row read, no key verified). The
    contract is the same as every other store path here: typed 503, named reason, and NO Location
    header (a redirect on an infrastructure blip reads as a sign-out, #3485).
    """
    out = _run("start_signed_in", storeThrows=True)
    assert "consent attempt write failed" in out["stderr"], (
        "a store fault answered 503 with NO log line anywhere — a genuinely failed ALTER TABLE is "
        "indistinguishable from a transient blip and nothing in the logs can ever flag it: "
        f"{out['stderr'][-600:]!r}")
    _assert_refusal_page(out, "consent_store_unavailable", 503)


def test_a_GENUINE_DDL_fault_PROPAGATES_on_start_too() -> None:
    """The `start` half of the same property — `ensureColumn` must not swallow a real DDL failure.

    Same gap and same double, stated once at the mint arm above: `storeThrows` throws on the
    `CREATE TABLE` so the `ALTER TABLE` never runs, which is why widening `ensureColumn`'s catch (or
    a local swallow-all at the call site) left this file green. `start` is the route that RECORDS,
    so it is the leg where a swallowed DDL failure would leave the flow half-written and every
    later mint 403 on a missing column.
    """
    faulted = _run("start_signed_in", ddlFault="fault")
    assert faulted["status"] == 503, (
        f"a genuine DDL failure was SWALLOWED and `start` carried on to a redirect: {faulted}")
    _assert_refusal_page(faulted, "consent_store_unavailable", 503)
    assert "consent attempt write failed" in faulted["stderr"], (
        f"a propagated DDL failure answered 503 with NO log line: {faulted['stderr'][-600:]!r}")
    # The duplicate-column error is the NORMAL path on every already-evolved database: swallowed.
    evolved = _run("start_signed_in", ddlFault="duplicate")
    assert evolved["status"] == 302, (
        f"`duplicate column name` was PROPAGATED, so an already-evolved database could never start: {evolved}")


# A row this browser does NOT hold the key for — the `403 flow_not_yours` precondition, as a
# module-level literal so the parametrisation below stays a literal too.
_FOREIGN_OWNED_ROW = [{
    "state": "state-xyz", "client_id": "client-abc",
    "redirect_uri": "https://client.example/cb",
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "scope": "mcp", "resource": None, "user_id": "user-1",
    "created_at": 0, "expires_at": 9_999_999_999_999, "attempt_key_hash": "a" * 64,
}]


@pytest.mark.parametrize(("scenario", "opts", "reason", "status"), [
    # #10865 — the store arms. Three DISTINCT faults reach three distinct code paths (the write
    # raising, a DDL failure propagating, the binding being ABSENT), and the decision arm is a
    # fourth: a session READ that faults answers `unavailable` rather than `no_session`, and that
    # path must never redirect (#3485). Nothing pinned that arm's response before.
    ("start_signed_in", {"storeThrows": True}, "consent_store_unavailable", 503),
    ("start_signed_in", {"ddlFault": "fault"}, "consent_store_unavailable", 503),
    ("start_signed_in", {"noStore": True}, "session_store_unavailable", 503),
    ("start_signed_in", {"sessionReadThrows": True}, "session_store_unavailable", 503),
    ("start_signed_in", {"asOrigin": "api.premiselabs.co"}, "as_origin_misconfigured", 503),
    # The SENTINEL arm for a store fault — one of the TWO refusal copies that present the values a
    # `_PARAMS` arm cannot (the `403` below is the other), all of them
    # `cursor://`-class destinations or distinctive sentinels (see `_SENTINEL_PARAMS`). It matters
    # because `resource` and `redirect_uri` are both DESTINATIONS that may carry a non-http scheme —
    # `cursor://…` is not `http(s)://`, and this repo accepts exactly that scheme for `redirect_uri`
    # in `NATIVE_REDIRECT_SCHEMES` — so a refusal page that interpolated either one would carry a
    # target the `http://`/`https://` check cannot see. `_PARAMS` deliberately stays unnarrowed: it is
    # the set EVERY arm presents, so widening it would change what every other arm proves.
    ("start_signed_in", {"storeThrows": True, "params": _SENTINEL_PARAMS},
     "consent_store_unavailable", 503),
    # #10865 arm B — the `403`. It presents the SENTINEL params (the same KEYS as `_PARAMS`, with
    # `redirect_uri`/`scope` overridden, so the `_PARAMS` rows apply to this copy except that one),
    # because a row can only red on a value the arm
    # PRESENTS: an ordinary `_PARAMS` arm has no `resource`, so a `FLOW_NOT_YOURS` copy interpolating
    # it rendered empty and the `_RESOURCE` row passed vacuously — F1's class alive in the copy F1
    # named. See the `_SENTINEL_PARAMS` comment above (review of #13712, F1b).
    ("start_signed_in", {"seededAttempts": _FOREIGN_OWNED_ROW, "sessionUserId": "user-2",
                         "params": dict(_SENTINEL_PARAMS, attempt_key="b-attempt-key")},
     "flow_not_yours", 403),
])
def test_every_REFUSAL_arm_of_the_carriage_is_a_page_and_keeps_its_status(
    scenario: str, opts: dict, reason: str, status: int,
) -> None:
    """#10865 arm B, one root, ONE assertion: EVERY REFUSAL is a page.

    The four `json({error, reason})` bodies were the defect: a person in a browser got a JSON blob
    and no way forward. Pinning only the arms the issues name by line would let the NEXT refusal
    added to this route ship as JSON again — the root is "the carriage's refusal states were never
    given a user-facing face", not "this arm at this line" — so the whole family is enumerated and
    each one is held to the same four properties (status unchanged, page, reason in a header, body
    not JSON) by ONE helper.

    ⛔ The name says REFUSAL, and the narrowing is not pedantry: `return json(` still survives in
    TWO places in `start.ts` (the `400` caller error, the terminal `200` flow state), conditionally
    for non-HTML callers under #10865's owner-approved Option A, so "every hard failure is a page"
    was a claim the route falsified — and believing it invites converting the terminal `200`
    unconditionally, which #10865's owner decision records as a DIFFERENT CONTRACT. The survivors are
    counted and classified by `test_the_route_keeps_exactly_TWO_json_arms_and_NO_refusal_arm_left`.

    ⚠️ `as_origin_misconfigured` is included deliberately and is NOT named by either issue: it is
    the same route, the same class, and the same one-line fix. Leaving it as JSON would make the
    claim "every REFUSAL of this route is a page" false, which is the kind of half-face that
    produced these issues in the first place.
    """
    _assert_refusal_page(_run(scenario, **opts), reason, status)


def test_the_refusal_page_leaks_NO_topology_and_does_not_offer_a_dead_retry() -> None:
    """The COPY is a decision, and it is pinned in both directions.

    Two properties that a status/header assertion cannot see:

      * the three `503` reasons render ONE body. They are three of OUR pathologies (a consent-store
        fault, a session-store fault, a misconfigured deployment binding) and one situation for the
        visitor, so distinct copy would leak our topology into prose nobody can act on — and would
        make the page a probe for which store is broken.
      * the `403` renders DIFFERENT copy, and says reloading will not help. The bridge doc records
        that reloading the same URL is refused again while the row lives, so a "reload to retry"
        line here would send the visitor into the same dead end this page exists to end.
    """
    store_arms = {
        "consent_store_unavailable": _run("start_signed_in", storeThrows=True),
        "session_store_unavailable": _run("start_signed_in", noStore=True),
        "as_origin_misconfigured": _run("start_signed_in", asOrigin="api.premiselabs.co"),
    }
    bodies = {reason: out["bodyText"] for reason, out in store_arms.items()}
    assert len(set(bodies.values())) == 1, (
        "the 503 arms render DIFFERENT copy, so the page distinguishes which store failed — "
        f"that is a topology leak in prose: {list(bodies)}")

    foreign = _run("start_signed_in", seededAttempts=_FOREIGN_OWNED_ROW, sessionUserId="user-2",
                   params=dict(_PARAMS, attempt_key="b-attempt-key"))
    assert foreign["bodyText"] != next(iter(bodies.values())), (
        "the 403 renders the retryable copy — reloading a `flow_not_yours` URL is refused again, "
        "so the page would offer the visitor a dead end")
    assert "reload" in foreign["bodyText"].lower(), (
        "the 403 page does not tell the visitor that reloading will not help")
    assert "start the connection again" in foreign["bodyText"], (
        "the 403 page offers no way forward — the whole point of the page is that there is one")


def test_the_refusal_page_makes_NO_outbound_request_and_carries_no_referrer() -> None:
    """The page's URL carries the attempt key (and the `state`), so it must fetch NOTHING.

    Same reasoning as the stray-authorization refusal in `website/functions/_middleware.ts`: a
    refusal page reached by a URL carrying a credential must not make an outbound request, or the
    key rides a `Referer` into a third party's log. The CSP is therefore `default-src 'none'` with
    no origin at all — the platform-injected analytics beacon included — and `Referrer-Policy`
    states it a second time for anything added later. `src/securityHeaders.test.js` pins the policy
    VALUE separately (`STRICT_LOCAL_POLICY`); this pins that the route actually SERVES it.
    """
    for scenario, opts in (
        ("start_signed_in", {"storeThrows": True}),
        ("start_signed_in", {"noStore": True}),
        ("start_signed_in", {"seededAttempts": _FOREIGN_OWNED_ROW, "sessionUserId": "user-2",
                             "params": dict(_PARAMS, attempt_key="b-attempt-key")}),
    ):
        out = _run(scenario, **opts)
        csp = out.get("csp") or ""
        assert "default-src 'none'" in csp, (opts, csp)
        assert "http://" not in csp and "https://" not in csp, (
            f"the refusal page's CSP allows an origin, so the URL's attempt key can leave in a "
            f"Referer: {csp}")
        assert "*" not in csp, (opts, csp)
        assert (out.get("referrerPolicy") or "").lower() == "no-referrer", (opts, out.get("referrerPolicy"))


def test_the_route_keeps_exactly_TWO_json_arms_and_NO_refusal_arm_left() -> None:
    """The class, not the instances: a NEW refusal added as `json(...)` reds here.

    The parametrised test enumerates the arms that exist TODAY. That is the right shape for
    behaviour, and the wrong shape for the defect: the root of #10865 is "a hard failure of
    this route was never given a face", so the next failure someone adds to `start.ts` would ship as
    JSON again with every arm-specific test still green — nobody would have written an arm for it
    yet. This guard counts the SHAPES instead, so the two numbers can only move together:

      * every refusal returns `consentRefusalPage(...)` — five of them (four `503` arms over the
        three `503` reasons, plus the `403`), and the count is asserted so deleting one is a
        failure rather than a quiet drop;
      * `return json(` survives in exactly TWO places, and they are named: the `400` for an
        unparseable authorize request (a CALLER error — its message is worded for the caller that
        built the URL) and the terminal `200` flow state, which is a decided outcome rather than a
        refusal. Under the owner-approved Option A both are content-negotiated: browser requests
        whose `Accept` prefers `text/html` get `consentNegotiatedPage(...)`, while API/non-HTML
        callers keep these exact JSON bodies and status codes byte-for-byte (a caller-visible JSON
        body is a contract, so neither is removed unconditionally).
    """
    src = (CONSENT_DIR / "start.ts").read_text(encoding="utf-8")
    pages = re.findall(r"return consentRefusalPage\(", src)
    jsons = re.findall(r"return json\(", src)
    assert len(pages) == 5, (
        f"`start.ts` renders {len(pages)} refusal page(s), not 5 — a refusal arm moved back to a "
        "machine body, or a new one was added without a face (#10865)")
    assert len(jsons) == 2, (
        f"`start.ts` returns JSON from {len(jsons)} place(s), not the 2 accounted for — a hard "
        "failure of the carriage is being answered with a JSON body again; render it with "
        "`consentRefusalPage(...)` and keep the status (#10865)")


# ⛔ The DENIAL this PR exists to keep out of the contract artifacts: "every hard failure is a
# page" — the claim `start.ts` falsifies with its two surviving `json(...)` returns. Matched as the
# three words in ORDER, with any run of non-word characters between them, so the re-introduction
# cannot evade the guard by wrapping the phrase over a line, emphasising it, or hyphenating it.
#
# ⛔ AND THAT IS THE WHOLE CLAIM — it is a PHRASE match, not a semantic one. Two limits are known and
# deliberate: markup that puts a WORD CHARACTER between them does not match, and a different
# determiner (`all` / `each` / `any hard failure`) is a different phrase. The word-character limit
# covers BOTH the lettered form (`every <b>hard</b> failure`, where `</b>` contains letters) AND the
# underscore-emphasis form (`every _hard_ failure` / `every __hard__ failure`), because `_` is a
# `\w` character. Underscore emphasis is live in this repo's own docs — `_or_` at
# `docs/epics/2026-09-10-2835-capability-registry/00-align.md:269`, `_labelled_` at
# `docs/research/2026-09-25-4503-edge-accounting/measurement.md:141` — so that spelling is a live
# way to re-introduce the denial GREEN. Measured through `_false_absolute_in`: all three return
# None. ⛔ An earlier draft of THIS comment cited `__bold__` in `docs/00_index.md`; that was FALSE
# (`git grep __bold__ -- docs/` returns nothing, and that file's convention is `**bold**`, which the
# guard REDs). Corrected here rather than silently swapped, because a citation is a claim — which is
# this PR's whole argument. This guard pins the string this change retires; it does not claim
# to catch a rephrased denial, and a comment that claimed it would be the class of over-claim this
# PR exists to remove (review of #13712, F8).
#
# `IGNORECASE` rather than a `.lower()` copy of the corpus: lowercasing is not length-preserving for
# every character, and the assertion below QUOTES the span it matched out of the ORIGINAL text, so
# an index taken from a lowered copy could quote a different span than the one that earned the red.
_FALSE_ABSOLUTE_RE = re.compile(r"every\W+hard\W+failure", re.IGNORECASE)

# ⛔ THE PHRASE **IS** THE DEFECT, SO THERE IS NO EXEMPTION — and that is the final answer after
# four defeated attempts to write one. The phrase is false of this route: `start.ts` returns JSON
# from TWO places (the `400` caller error and the terminal `200` flow state), so "every hard
# failure" is a claim the code falsifies, PRESENT OR PAST. A historical sentence is true but still
# carries the false noun, which is exactly why this change rewrites main's "Every hard failure of
# that route used to answer" into "Every REFUSAL on that route used to answer" — the moment the
# guard LET a "hard failure ... used to answer" sentence through, reverting that hunk stopped
# reddening the guard, i.e. the guard stopped pinning the fix it exists to pin.
#
# Every exemption shape before this one was defeated by ordinary prose, and the reasons are worth
# keeping because they are the argument for deleting the mechanism rather than tuning it:
#
#   * a bare WORD LIST (`still` / `survives` / `remains`) — "…is a page; the status is still
#     unchanged" went GREEN (F4);
#   * a retro marker accepted ANYWHERE in the sentence — "every hard failure is a page, as noted
#     before" went GREEN (F5);
#   * a `used to` read from an unbounded tail — "…is a page, used to work" went GREEN (F5 again);
#   * a clause-scoped past tense with `\w+ed` — deleting ONE COMMA flipped a shipped RED row to
#     GREEN, and `documented` / `agreed` / `unchanged` counted as past tense (F6);
#   * one anchored historical SHAPE — did not fail open, but made the guard VACUOUS: main's own
#     pre-fix sentence matched it, so reverting this change redded nothing (measured).
#
# "Does this sentence mean the past?" is a semantic question, and a prose lint that answers
# semantic questions either fails open (F4–F6) or stops pinning anything (the shape). Requiring the
# phrase's ABSENCE is mechanical, cannot be defeated by any phrasing, and costs only a reword: the
# corpus already writes the true sentence without it ("Every REFUSAL on that route used to answer
# `json({error, reason})`"), and the assertion names that form. This is the A/B line applied to
# itself — fail closed, never open.

# A sentence ends at a `.` that whitespace follows (never at `start.ts` or `json({error, reason})`,
# which carry no such pair), AND at a PARAGRAPH BREAK in either direction. The paragraph arm is not
# decoration: a JSDoc blank line is ` *\n *\n`, never `\n\n`, so a `\n\n`-only head cut was dead in
# every TS header it scans, and the tail had no paragraph arm at all. The HEAD is capped at 240
# characters; the tail is capped at 240 only when it carries no terminator at all (`finish =
# stop.end() if stop else …`), which is the run-on case, so the window can exceed 240 — length is a
# message concern, never a decision, because the guard reads spans, not windows. This window now
# serves only the MESSAGE (it quotes the sentence that earned the red), never a decision.
_SENTENCE_BREAK_RE = re.compile(r"\.\s|\n\s*\n|\n[ \t]*\*[ \t]*\n")


def _sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """`(begin, finish)` of the sentence around `text[start:end]`, BOUNDED at both ends so the
    sentence the assertion quotes is the one that carries the phrase.
    """
    head = text[:start]
    breaks = list(_SENTENCE_BREAK_RE.finditer(head))
    begin = breaks[-1].end() if breaks else 0
    stop = _SENTENCE_BREAK_RE.search(text, end)
    finish = stop.end() if stop else min(len(text), end + 240)
    return max(begin, start - 240), finish


def _sentence_around(text: str, start: int, end: int) -> str:
    """The sentence around `text[start:end]` — see `_sentence_bounds` for the window."""
    begin, finish = _sentence_bounds(text, start, end)
    return text[begin:finish]


def _absolute_violations(text: str) -> list[tuple[str, str]]:
    """Every `(matched span, its sentence window)` in which `text` states the false absolute.

    The DECISION lives here, in one place: the corpus check and the committed table both drive THIS
    function, so a widening of the pattern cannot pass by leaving a second, re-typed copy of the
    loop behind (review of #13712, F7). There is no exemption to widen.
    """
    return [(m.group(0), _sentence_around(text, m.start(), m.end()))
            for m in _FALSE_ABSOLUTE_RE.finditer(text)]


def _false_absolute_in(text: str) -> str | None:
    """The first false-absolute span in `text`, or None.

    A thin accessor over `_absolute_violations`, so the table is exercised through the shipped
    decision rather than through a retyped copy of its loop in the test that pins its shape.
    """
    violations = _absolute_violations(text)
    return violations[0][0] if violations else None


def test_NO_summary_claims_the_every_hard_failure_PHRASE_the_two_JSON_arms_FALSIFY() -> None:
    """The two counts above leave TWO `json(...)` returns, so "every hard failure is a page" is a
    claim the route FALSIFIES — and pinning that PHRASE, wherever only non-word characters separate
    its three words (a line wrap, emphasis, a hyphen, a tab), is what keeps it corrected.

    Why a prose claim earns a guard here rather than a comment: this is not untidiness. #10865's
    owner comment records the terminal `200` as a DIFFERENT CONTRACT, so a reader who believed the
    absolute would "finish" the job by converting an arm whose retirement is the OWNER'S DECISION
    (that comment offers it as an option and calls it "an owner-visible API decision, not a review
    fix" — it does not rule it out, and this guard must not claim it does) — the false summary
    actively steers a future lane to reverse a recorded decision, which no arm-level test can see.

    The files scanned are the ones a reader takes the CONTRACT from: the route, the page builder
    (added by this fold), and the bridge record. Test module docstrings are not scanned — the same
    sentence appears there legitimately, as the thing being narrowed.

    ⛔ WHERE THE RED CAN ACTUALLY LAND — one corpus, not three. Only `consent-refusal.ts` carried
    the phrase until this change; `start.ts` and `consent-identity-bridge.md` contain it NOWHERE at
    head (`git grep -i 'every hard failure'`), so their rows are FORWARD-LOOKING: they hold the next
    author who writes the absolute there, and neither can be the red for a revert of this hunk.
    Three files scanned is not three catches, and this docstring must not be read as though it were.

    ⛔ THE MATCH IS NOT ONE WHITESPACE-EXACT SPELLING. A prose absolute comes back in whatever shape
    the edit takes: wrapped inside the phrase (`every hard` / `   * failure`), emphasised
    (`every **hard** failure`), or hyphenated (`hard-failure`). Pinning the literal
    `"every hard failure"` passed all three, so a guard for a false absolute was defeatable by a
    line break (review of #13712, F3). `_FALSE_ABSOLUTE_RE` pins the PHRASE wherever only NON-WORD
    characters separate the three words — not "in any markup", which is FALSE of `every <b>hard</b>
    failure` (the `</b>` carries letters); the limit is stated on the regex itself.

    ⛔ AND THE PHRASE ALONE IS **NOT** A PHRASE-ONLY MATCH THAT NEEDS AN EXEMPTION — that was tried
    four times and every exemption leaked or went vacuous (the argument is on `_FALSE_ABSOLUTE_RE`
    and in the table below). The phrase is false of this route PRESENT OR PAST, because "hard
    failure" is the wrong NOUN: `start.ts` answers JSON from the `400` caller error and the terminal
    `200` TODAY, so a sentence about the past still carries the false universal. Requiring absence is
    the mechanical rule, and this change's own wording ("every REFUSAL … used to answer") is the
    true sentence it asks for. The message QUOTES the span it matched, so a red cannot be read as a
    claim about a sentence nobody wrote.

    ⛔ THE SHAPES ARE PINNED BY THEIR OWN TABLE, not only by this corpus: the phrase is UNREACHABLE
    here at head — `git grep -i 'every hard failure'` over the three files below returns 0 hits — so
    without `test_the_summary_guard_REDS_the_phrase_in_every_NON_WORD_SEPARATED_shape` a later
    narrowing of the pattern would ship with nothing red claiming to cover it. That table drives
    `_false_absolute_in` →
    `_absolute_violations`, the same decision this loop calls.

    Non-vacuous, and where the red actually lands: `origin/main`'s
    `_shared/auth/consent-refusal.ts` still opens with "Every hard failure of that route used to
    answer `json({error, reason})`" — the sentence this change rewrites — so reverting that hunk
    REDS this guard. ⛔ It does NOT red on a `start.ts` header carrying the absolute: no header of
    that file ever read `**Every hard failure is a PAGE, not a JSON blob**` (`git log -S 'Every
    hard failure' -- …/api/consent/start.ts` is empty, and main's header already says "Every
    REFUSAL is a PAGE"), so `consent-refusal.ts` is the real pre-fix red and the only provenance
    this docstring may claim.
    """
    corpus = {
        "start.ts": (CONSENT_DIR / "start.ts").read_text(encoding="utf-8"),
        "consent-refusal.ts": (FUNCTIONS / "_shared/auth/consent-refusal.ts").read_text(
            encoding="utf-8"),
        "consent-identity-bridge.md": (REPO / "docs" / "engineering" / "auth" /
                                      "consent-identity-bridge.md").read_text(encoding="utf-8"),
    }
    for name, text in corpus.items():
        # The message QUOTES the span it matched, out of the ORIGINAL text, so a reader can tell
        # which sentence earned the red instead of being told what it supposedly claims.
        span = _false_absolute_in(text)
        if span is None:
            continue
        raise AssertionError(
            f"`{name}` carries the phrase {span!r}, which is the absolute this change retires: "
            "`start.ts` returns JSON from TWO places (the `400` caller error and the terminal `200` "
            "flow state — see "
            "`test_the_route_keeps_exactly_TWO_json_arms_and_NO_refusal_arm_left`), so "
            "\"hard failure\" is false of this route PAST OR PRESENT. Say every REFUSAL; a "
            "historical sentence says `every REFUSAL … used to answer` (that is what the corpus "
            "writes). The terminal `200` is #10865's recorded decision, and a summary that denies "
            "it invites converting it.")


# One row per shape the pattern must RED, run through the SAME shipped decision the corpus guard
# calls (`_false_absolute_in` → `_absolute_violations`). There is no exemption left to test, so this
# table's job is the opposite one: it pins that no PHRASING gets a sentence with the false noun past
# the guard — including the historical forms the deleted exemptions were written to allow.
#
# ⛔ FIVE EXEMPTION SHAPES WERE TRIED — four failed OPEN and the fifth made the guard VACUOUS — and
# each one is the argument for deleting the mechanism rather than tuning it: a bare word list
# (`bf5202ce79`), a retro marker accepted anywhere in the sentence (`4ab3033e32`), a `used to` read
# from an unbounded tail, a clause-scoped `\w+ed` whose verdict turned on a comma (F6), and an
# anchored historical shape that did not fail open but matched `origin/main`'s own pre-fix sentence,
# so reverting the copy hunk redded nothing.
#
# ⛔ THE TABLE IS NOT "EVERY ROW BELOW WAS GREEN UNDER ONE OF THOSE", and two earlier wordings of this
# comment said exactly that and were falsified by the table itself (review of #13712, F15/F16 —
# measured: 8 of the rows are RED under ALL FIVE schemes, GREEN under none — 35 rows when that was
# measured; the table has 36 because this very comment block added the F6 row). A row whose own
# comment names a revision is a casualty of that scheme; the rest are here for their own reason — the
# bare denial, and the spelling rows (wrap, `**hard**`, `hard-failure`, tab) that hold the PATTERN
# rather than an exemption. Both kinds belong in the table; what must never be written is that a row
# demonstrates a discrimination it does not perform — which is the class of over-claim this PR
# exists to remove.
_SUMMARY_ABSOLUTE_ROWS: list[str] = [
    # the denial itself, however it is dressed
    ("Every hard failure is a page, not a JSON blob."),
    # ⛔ AND HOWEVER IT IS SPELLED — the shape tolerance `_FALSE_ABSOLUTE_RE` exists for, which the
    # rows below this one would NOT pin on their own: every other row carries the contiguous literal,
    # so a table without these stayed all-green when the pattern was swapped back to the bare
    # literal and the tie to F3's fix was lost (measured — review of #13712, F8). The assertion
    # compares by ORDERED CONTAINMENT of the three words, not by equality, so a span carrying `**`
    # or a line wrap is accepted here.
    # ⛔ WRAP-ONLY, and that is load-bearing (review of #13712, F11). The earlier text opened with a
    # CONTIGUOUS copy ("Every hard failure is a page, …") before the wrapped one, so the FIRST match
    # was the contiguous span and this row stayed GREEN under a newline-hostile pattern — measured:
    # `re.compile(r"every(?:(?!\n)\W)+hard(?:(?!\n)\W)+failure", re.I)` matches the old row and does
    # NOT match this one. The row exists to pin the wrap tolerance, so it must carry nothing but the
    # wrapped copy.
    ("Wrapped over a line:\n * every hard\n * failure is a page."),
    ("Every **hard** failure is a page, not a JSON blob."),
    ("Every hard-failure is a page, not a JSON blob."),
    ("Every\thard\tfailure is a page, not a JSON blob."),
    ("EVERY HARD FAILURE IS A PAGE, not a JSON blob."),
    # ordinary-English clauses: a word list (`still` / `remains`) exempted ALL FOUR under `bf5202ce79`
    ("Every hard failure is a page; the consent cookie is still set before the flow starts."),
    ("Every hard failure of the route is a page, and the store remains the source of truth."),
    ("Every hard failure is a page, which still leaves the graph as the source of truth."),
    ("Every hard failure is a page, and the status is still unchanged."),
    # a survivor in the NEXT sentence is a different sentence
    ("Every hard failure is a page. Two arms still answer JSON."),
    # counted survivors alone are not enough
    ("Every hard failure is a page, because two arms still answer JSON."),
    # …and a retro frame alone is not enough
    ("Before #13671, every hard failure is a page, and the store remains the source of truth."),
    # LATER CLAUSE (F5): the retro word is about another subject and comes AFTER the universal
    ("Every hard failure is a page, as noted before, and two arms still return JSON."),
    ("Every hard failure is a page, and the two arms still return JSON, as we said before."),
    # `before` / `until` as present-tense conjunctions name nothing that used to be true
    ("Until the cookie is set, every hard failure is a page; two arms still return JSON."),
    ("Before the cookie is set, every hard failure is a page; two arms still return JSON."),
    # a past PARTICIPLE is not a past tense: "is answered" is present
    ("Every hard failure is answered with a page; two arms still return JSON."),
    # `used to` in a LATER clause is another subject's verb
    ("Every hard failure is a page, used to work; two arms still return JSON."),
    ("Every hard failure is a page, which used to be documented; two arms still return JSON."),
    # an anchored `before` cannot lend its frame to a present-tense universal
    ("Before #13671, every hard failure is a page; two arms still write JSON."),
    # ⛔ F6 — THE COMMA. These two are the SAME sentence; deleting one comma flipped the first from
    # RED to GREEN under the clause-scoped `\w+ed` rule, because the neighbouring clause's `-ed` verb
    # landed inside the denial's own clause. Both are RED now, and they are kept as a PAIR so the
    # scoping cannot come back as a punctuation dependency.
    ("Before #13671, every hard failure answered raw JSON; two arms converted, so now every hard "
     "failure is a page."),
    ("Before #13671, every hard failure answered raw JSON; two arms converted so now every hard "
     "failure is a page."),
    ("Before #13671, every hard failure of that route answered raw JSON; we have since converted "
     "two places, so every hard failure is a page."),
    ("Before #13671 every hard failure was JSON; two arms of the route still answer JSON, and "
     "every hard failure is a page."),
    ("Every hard failure is a page, and before #13671 every hard failure was JSON; two arms "
     "still do."),
    # ⛔ F6, the other half: an `-ed` word is not a tense. ⛔ THE NEXT TWO ROWS ARE NOT ITS CASUALTIES,
    # and an earlier comment credited them with a discrimination they do not perform (review of
    # #13712, F17 — measured at `094c824817` AND `ceb8ab564f`, the TWO revisions that shipped the
    # clause-scoped `\w+ed` rule — an earlier wording of this line said "only", and `094c824817` is an
    # ancestor, so that superlative was itself a provenance claim a re-measuring reader falsifies,
    # review F18). Both rows are RED at BOTH revisions, and both go GREEN the moment a retro frame is
    # added, because that rule ALSO required one and neither row carries it; here they are casualties
    # of the bare word list at `bf5202ce79`. The row BELOW them is the one that rule EXEMPTS: it
    # carries the retro frame AND `documented`, it is GREEN at `ceb8ab564f`, and it REDs the moment
    # `documented` is removed — that measured dependence is the discrimination it is here to pin.
    ("Two arms remain, and every hard failure is a page as documented."),
    ("Two arms were converted and every hard failure is a page now."),
    ("Before #13671, every hard failure is a page as documented; two arms still do."),
    # a true past prefix does not excuse the SAME sentence asserting the present
    ("Every hard failure answered raw JSON, and is a page now."),
    # ⛔ AND SO IS THE HISTORICAL FORM — this is the row that decides whether the guard pins the fix.
    # main's own pre-fix sentence is grammatically true ("used to answer") and still false of the
    # route, because "hard failure" is the wrong noun: two arms answer JSON TODAY. When an anchored
    # historical-shape exemption was tried, this sentence was allowed, reverting the copy hunk
    # stopped reddening the guard, and the guard stopped pinning anything (measured through
    # `_absolute_violations` against `origin/main`). It REDS, and the fix's own wording —
    # "every REFUSAL … used to answer" — is what the corpus writes instead.
    ("Before #13671, every hard failure of that route answered raw JSON; two arms still do."),
    ("Every hard failure of that route used to answer `json({error, reason})`; two arms still do."),
    ("Previously every hard failure of that route answered raw JSON; both arms return one."),
    ("Every hard failure used to answer raw JSON; two arms still do."),
    ("Before this change, every hard failure returned raw JSON; both returns remain."),
    # a ` * ` line is layout, not a clause boundary, so wrapping the sentence must not change it
    ("Before #13671, every hard failure of that route\n * answered raw JSON; two arms still do."),
]


@pytest.mark.parametrize("sentence", _SUMMARY_ABSOLUTE_ROWS)
def test_the_summary_guard_REDS_the_phrase_in_every_NON_WORD_SEPARATED_shape(
        sentence: str) -> None:
    r"""A guard that fails OPEN on one word is worse than no guard: it reads as coverage.

    ⛔ THE NAME IS SCOPED TO WHAT THE PATTERN DELIVERS — "NON_WORD_SEPARATED", not "EVERY". `_` is a
    `\w` character, so `every _hard_ failure` / `every __hard__ failure` are GREEN, and underscore
    emphasis is live in this repo's docs (`_or_` at
    `docs/epics/2026-09-10-2835-capability-registry/00-align.md:269`) — a name claiming EVERY shape
    would assert coverage this table does not have. That is the same over-claim this PR exists to
    remove, and it is exactly what a test NAME is worst at carrying. The word-character limit is
    deliberate and recorded on `_FALSE_ABSOLUTE_RE`; the name now matches it.

    ⛔ WHY A COMMITTED TABLE, when the exemption had already been measured by hand twice: a
    measurement that lives only in a commit message is the "reads as coverage it does not have"
    pattern this PR has corrected twice (review of #13712). The rows ARE the measurement, and they
    drive `_false_absolute_in` → `_absolute_violations`, the same decision the corpus guard calls —
    never a retyped copy of the loop.

    ⛔ WHY EVERY ROW IS RED AND THERE IS NO EXEMPT COLUMN. Each of the four revisions before this one
    tried to DECIDE whether a sentence meant the past, and each failed OPEN on ordinary prose: a
    word list at `bf5202ce79`, a whole-sentence retro search at `4ab3033e32`, an unbounded tail
    after that, and a clause-scoped `\w+ed` whose verdict turned on a comma (the two paired rows
    above are one sentence with and without it). A fifth, anchored historical shape did not fail
    open — it made the guard VACUOUS, because `origin/main`'s own pre-fix sentence matched it. "Does
    this sentence mean the past?" is a semantic question; a prose lint that answers semantic
    questions has no safe answer, so the phrase is required to be ABSENT and a historical sentence
    is REWORDED (the corpus writes "every REFUSAL … used to answer"). The cost is a false block,
    never a false pass — the direction this repo's A/B line demands.

    ⛔ SO THE TABLE PINS THE PATTERN, INCLUDING ITS SHAPE TOLERANCE. Rows below carry the phrase
    wrapped over a line, emphasised, hyphenated and tab-separated, because the assertion compares by
    case-insensitive CONTAINMENT of `every`, `hard`, `failure` in order rather than by equality with
    the bare literal: an equality check would reject the very variants `_FALSE_ABSOLUTE_RE` exists to
    catch, leaving F3's fix unpinned (measured: with the literal regex swapped back in, an
    equality-checking table stayed all green — review of #13712, F8).

    ⛔ THE NEGATION FORM ("NOT every hard failure is a page") IS NOT EXEMPT, deliberately: a
    mechanical negator test would exempt "not only is every hard failure a page", which is the
    fail-open direction. Reword instead.
    """
    span = _false_absolute_in(sentence)
    assert span is not None, (
        f"the guard FAILS OPEN on {sentence!r}: it states the denial and nothing reds it")
    # The span is quoted out of the ORIGINAL text, so compare case-insensitively and by ORDER, not
    # by equality: a wrap/emphasis/hyphen variant spans more than the bare literal.
    words = [w for w in re.findall(r"[a-z]+", span.lower()) if w in {"every", "hard", "failure"}]
    assert words == ["every", "hard", "failure"], (
        f"the guard matched {span!r} for {sentence!r}, which is not the phrase itself")


def _key_from(location: str | None) -> str:
    """The attempt key the route handed back in its `/auth?next=` return target."""
    assert location, "the cold-browser leg must answer a redirect, not a body"
    next_param = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["next"][0]
    keys = urllib.parse.parse_qs(urllib.parse.urlsplit(next_param).query).get("attempt_key")
    assert keys, f"the return target carries NO attempt key: {next_param!r}"
    return keys[0]


def _as_minted_key(monkeypatch, params: dict[str, str] | None = None) -> str:
    """A SIGNED attempt key (#10794 / #10865), minted the way the AS mints it.

    ⛔ THE SECRET IS THE ONE THE DRIVER'S ENV HOLDS (`_TEST_SECRET`), and that is the point: the key
    is verified by the app half under node, so a key minted here with any other bytes would be
    refused there and the test would prove nothing about adoption. Setting it explicitly also pins
    the CROSS-HALF agreement the fix rests on — Python signs, TypeScript verifies, same bytes.
    """
    from tortoise import consent_token

    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.delenv("CONSENT_TOKEN_KEYS", raising=False)
    monkeypatch.delenv("CONSENT_TOKEN_CURRENT_KID", raising=False)
    flow = params or _PARAMS
    minted = consent_token.mint_attempt_key(
        state=flow["state"], client_id=flow["client_id"], redirect_uri=flow["redirect_uri"])
    assert consent_token.verify_attempt_key(
        minted, state=flow["state"], client_id=flow["client_id"],
        redirect_uri=flow["redirect_uri"]) is not None, (
        f"the fixture minted a key the PYTHON half will not verify: {minted!r}")
    return minted


def test_the_AS_bounce_key_is_the_key_start_records_and_the_flow_completes(monkeypatch) -> None:
    """The JOINT seam: the bounce URL the AS actually emits, fed to the route that must adopt it.

    The two halves are pinned separately (the bounce carries a key; `start` adopts a presented
    key), and pinned separately they can both be green while the seam between them is broken —
    measured: with the AS append deleted, the adoption test still PASSED, because `presentedKey ||
    newAttemptKey()` predates it. What a cold visitor actually executes is `consent_bounce_url` →
    `start` → sign-in → `start`, and only a test that crosses the boundary can red when the key
    is lost or shadowed on the way in.
    """
    from tortoise.oauth import consent_bounce_url

    # ⛔ THE TWO HALVES MUST HOLD THE SAME KEY for the AS-minted value to be adoptable (#10794): the
    # bounce is signed with THIS process's key and verified under node against the driver's
    # `CONSENT_TOKEN_SECRET`, which is `_TEST_SECRET`. Before the key was signed this did not matter
    # — anything non-empty was adopted. Now a split here is exactly what the fix detects, so the test
    # states the shared key rather than inheriting whatever the host happens to export.
    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.delenv("CONSENT_TOKEN_KEYS", raising=False)
    monkeypatch.delenv("CONSENT_TOKEN_CURRENT_KID", raising=False)

    emitted = consent_bounce_url("https://app.premiselabs.co", urllib.parse.urlencode(_PARAMS))
    inner_url = urllib.parse.parse_qs(urllib.parse.urlsplit(emitted).query)["next"][0]
    inner_q = urllib.parse.parse_qs(urllib.parse.urlsplit(inner_url).query, keep_blank_values=True)
    as_key = inner_q["attempt_key"][0]
    assert len(inner_q["attempt_key"]) == 1, inner_q["attempt_key"]

    # Exactly the params the bounce hands the app, nothing added by this test.
    params = {k: v[0] for k, v in inner_q.items()}
    for name, value in _PARAMS.items():
        assert params[name] == value, (name, params[name], value)

    cold = _run("start_cold_browser", params=params)
    assert cold["status"] == 302, cold
    assert _key_from(cold["location"]) == as_key, (
        "start replaced the AS-minted key, so the browser and the row now disagree — every later "
        "leg of this flow is the #10487 dead end")

    back = _run("start_signed_in", seededAttempts=cold["attempts"],
                sessionUserId="user-1", params=params)
    assert back["status"] == 302, f"the cold visitor's own return leg was refused: {back}"
    assert "api.premiselabs.co/oauth/authorize" in (back["location"] or ""), back["location"]
    advance_key = urllib.parse.parse_qs(
        urllib.parse.urlsplit(back["location"]).query).get("attempt_key", [""])[0]
    assert advance_key == as_key, (
        "the advance target lost the AS-minted key, so the consent page cannot mint for this flow")
    assert back["attempts"][0]["user_id"] == "user-1"


def test_start_ADOPTS_a_presented_attempt_key_so_a_cold_flow_can_return(monkeypatch) -> None:
    """#10487: the key must belong to the FLOW, not to one URL the route happened to emit.

    Measured in production: a visitor who signed in during the flow came back through the AS
    bounce's own return target — which carried no `attempt_key`, because the key did not exist
    until `start` invented one — and was refused `403 flow_not_yours`. The row was already
    claimed by a key nobody could present. The AS now mints the key on the bounce leg (it is the
    only leg where none exists yet), and this pins the half that makes that work: a PRESENTED key
    is ADOPTED on the insert rather than replaced by a freshly generated one.

    ⛔ RE-STATED BY #10794, and the re-statement is the whole reason this test exists twice in
    different clothes. The presented value below USED TO BE an arbitrary 29-character string,
    because `start.ts` adopted whatever it was handed — which is the defect. It is now a KEY THE AS
    MINTED (a MAC over its random part, under the same secret the app half holds), and the ADOPTION
    this test pins is now conditional on exactly that. What the test asserts is unchanged: a
    presented key survives the insert and the return leg. What moved is what a "presented key" can
    be, and the sibling below (`test_start_refuses_a_presented_key_the_AS_did_not_mint`) is the
    other half of that biconditional — one test would be satisfied by adopting everything, the
    other by adopting nothing.

    Non-vacuity: this one is a PIN, not the fix's proof — and it cannot even RUN on the PRE-FIX tree,
    in either direction. `_as_minted_key` calls `consent_token.mint_attempt_key()`, which does not
    exist there (`git show origin/main:tortoise/consent_token.py | grep -c mint_attempt_key` → 0),
    so the pre-fix tree raises `AttributeError` rather than passing. The fix's proof is the refusal
    test (`test_start_refuses_a_presented_key_the_AS_did_not_mint`), which reds on that tree because
    `start.ts` adopted whatever it was handed.
    """
    presented = _as_minted_key(monkeypatch)
    first = _run("start_cold_browser", params=dict(_PARAMS, attempt_key=presented))
    assert first["status"] == 302, first
    assert _key_from(first["location"]) == presented, (
        "the route INVENTED a key while the caller already held one — the row and the browser "
        "now disagree, and every later leg of this flow is a 403 waiting to happen")
    assert first["attempts"][0]["user_id"] is None
    assert first["attempts"][0]["attempt_key_hash"], "the attempt was recorded with no key"

    # The sign-in return leg, carrying the SAME key, fills the owner and advances — this is the
    # exact sequence a cold visitor executes, and the one that used to dead-end.
    back = _run("start_signed_in", seededAttempts=first["attempts"],
                sessionUserId="user-1", params=dict(_PARAMS, attempt_key=presented))
    assert back["status"] == 302, f"the cold visitor's own return leg was refused: {back}"
    assert "api.premiselabs.co/oauth/authorize" in (back["location"] or ""), back["location"]
    assert back["attempts"][0]["user_id"] == "user-1"

    # …and the control is untouched: a DIFFERENT identity still cannot walk in on a guess.
    foreign = _run("start_signed_in", seededAttempts=back["attempts"],
                   sessionUserId="user-2", params=dict(_PARAMS, attempt_key="ak-guessed"))
    _assert_refusal_page(foreign, "flow_not_yours", 403)


def test_the_ownerless_window_is_closed_by_the_attempt_key() -> None:
    """#10208: the flow belongs to a BROWSER, not to whoever knows the `state`.

    Before this, the cold-browser row was mintable — and owner-claimable — by any signed-in
    identity that named the `state`: visitor A starts a flow with no session (row `user_id` NULL),
    B issues ONE signed-in `GET /api/consent/start?…&state=<A's state>` and becomes the "first known
    owner", A's return leg can no longer fill the row, A's mint answers 403, and B mints an
    assertion asserting B bound to A's `redirect_uri`/`code_challenge`/`state`.

    The row now carries the hash of a key only A's browser holds (it rides in the return target —
    never a cookie, per §2.3), the key is insert-only, and BOTH the owner fill and the mint are
    gated on it. Measured here end to end, on real SQLite: the fill is refused for B, the mint is
    refused for B, and A's own return leg still fills it.
    """
    # 1. A starts the flow cold. The row exists with no owner and WITH a key hash.
    a_entry = _run("start_cold_browser")
    assert a_entry["status"] == 302, a_entry
    row = a_entry["attempts"][0]
    assert row["user_id"] is None, "the cold-browser row must start ownerless"
    assert row["attempt_key_hash"], "the attempt was recorded WITHOUT a key — nothing to prove"
    a_key = _key_from(a_entry["location"])

    # 2. B, signed in as somebody else, names the same `state` with NO key. The row must stay
    #    ownerless — B is not the browser that created it — and B is refused before consent.
    b = _run("start_signed_in", seededAttempts=a_entry["attempts"], sessionUserId="user-2")
    assert b["status"] == 403, (
        "a second identity was ADVANCED into a flow it does not hold — it would reach the AS's "
        f"consent page and then be unable to mint: {b}")
    _assert_refusal_page(b, "flow_not_yours", 403)
    assert b["attempts"][0]["user_id"] is None, (
        f"a second identity CLAIMED the ownerless row — owner is now {b['attempts'][0]['user_id']!r}")
    assert b["attempts"][0]["attempt_key_hash"] == row["attempt_key_hash"], (
        "the attempt key was ROTATED by a later caller — rotation is the takeover")

    # 3. B cannot mint for it either, key or no key: the row is ownerless AND B holds no key.
    assert _run("mint_null_owner", sessionUserId="user-2", omitKey=True)["status"] == 403
    assert _run("mint_null_owner", sessionUserId="user-2", attemptKey="b-guess")["status"] == 403

    # 4. A's return leg (signed in as A, carrying the key) fills the owner and advances.
    a_back = _run("start_signed_in", seededAttempts=b["attempts"],
                  params=dict(_PARAMS, attempt_key=a_key))
    assert a_back["status"] == 302, f"A's own return leg was refused: {a_back}"
    assert "api.premiselabs.co/oauth/authorize" in (a_back["location"] or ""), a_back["location"]
    assert a_back["attempts"][0]["user_id"] == "user-1", (
        f"the legitimate owner could not fill their own flow: {a_back['attempts'][0]}")


def test_the_mint_requires_the_key_the_creating_browser_holds() -> None:
    """The owner column alone cannot fail closed — an ownerless row minted for anyone (#10208)."""
    # The right key: minted.
    assert _run("mint_ok")["status"] == 200
    # Absent, wrong, and "right key but the row predates the column" are the SAME 403 — so the
    # route is not an oracle telling a guesser their `state` is real.
    assert _run("mint_ok", omitKey=True)["status"] == 403
    assert _run("mint_ok", attemptKey="not-the-key")["status"] == 403
    assert _run("mint_ok", seededKeyHash=None)["status"] == 403


def test_the_owner_fill_is_refused_by_a_FOREIGN_key_even_when_the_owner_is_known() -> None:
    """Insert-only key + gated fill: the second identity cannot even rewrite an OWNED row."""
    seeded = [{
        "state": "state-xyz", "client_id": "client-abc",
        "redirect_uri": "https://client.example/cb",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "scope": "mcp", "resource": None, "user_id": "user-1",
        "created_at": 0, "expires_at": 9_999_999_999_999, "attempt_key_hash": "a" * 64,
    }]
    out = _run("start_signed_in", seededAttempts=seeded, sessionUserId="user-2",
               params=dict(_PARAMS, attempt_key="b-attempt-key"))
    assert out["status"] == 403, out
    assert out["attempts"][0]["user_id"] == "user-1", out["attempts"][0]
    assert out["attempts"][0]["attempt_key_hash"] == "a" * 64, out["attempts"][0]


def test_a_misconfigured_AS_origin_is_a_TYPED_503_and_never_an_untyped_500() -> None:
    """A bad `CONSENT_AS_ORIGIN` must not turn the public consent entry into a 500.

    THE BUG THIS PINS: `authorizeUrl` calls `new URL("/oauth/authorize", asOrigin)`, and the URL
    constructor throws a `TypeError` on a base that does not parse (WHATWG URL §6.1). Nothing
    wrapped that call, so a scheme-less value — the natural slip for a binding this project tells
    operators to set per deployment (`config/required-bindings.yml`) — escaped as an UNTYPED 500
    with no log line, on the one route a cold browser hits first. The page cannot tell that apart
    from a bug in itself, which is precisely the class this file's property 3 refuses for the store.

    TWO arms, because they fail DIFFERENTLY on the pre-fix code, and both were MEASURED with `node -e`:
    a scheme-less/hostless value and `javascript:…` both THROW (`new URL("/oauth/authorize", base)`
    → `Invalid URL`, because a relative reference cannot resolve against a non-special-scheme base —
    so on the pre-fix route the throw escapes `onRequestGet`, kills the driver process, and this test
    reds with a harness exit failure rather than a status mismatch), while `ftp://…` is a SPECIAL
    scheme: it resolves to `ftp://api.premiselabs.co/oauth/authorize` and the pre-fix route answers a
    **302 to an `ftp:` URL**. The assertion is therefore on the outcome a caller actually receives,
    not on a throw.
    """
    for bad in (
        "api.premiselabs.co",              # scheme-less: the operator slip, throws pre-fix
        "not a url at all",                # unparseable, throws pre-fix
        "javascript:alert(1)",             # parses alone, but cannot base a relative ref: throws pre-fix
        "ftp://api.premiselabs.co",        # special scheme, wrong protocol: 302 pre-fix
    ):
        out = _run("start_signed_in", asOrigin=bad)
        _assert_refusal_page(out, "as_origin_misconfigured", 503)
        # Refused BEFORE the store: a deployment that cannot build an authorize URL must not leave
        # attempt rows behind that no browser can ever complete.
        assert out["attempts"] == [], (bad, out["attempts"])
        # ...and the operator's only signal. A silent refusal is indistinguishable from an outage.
        assert "CONSENT_AS_ORIGIN" in out["stderr"], (bad, out["stderr"][-600:])


def test_the_AS_origin_default_still_works_when_the_binding_is_ABSENT() -> None:
    """The refusal above must not have turned an UNPROVISIONED knob into an outage.

    `CONSENT_AS_ORIGIN` is a `recommended`, not `required`, binding at
    `config/required-bindings.yml:391` — every deployment that never set it must keep working, so
    absence resolves to the documented default rather than to `as_origin_misconfigured`.
    """
    out = _run("start_signed_in", dropAsOrigin=True)
    assert out["status"] == 302, out
    assert (out["location"] or "").startswith(_AS_ORIGIN + "/oauth/authorize?"), out["location"]


def test_the_redirect_uri_is_forwarded_BYTE_FOR_BYTE_to_the_AS() -> None:
    """The AS matches the presented `redirect_uri` against the registered one BYTE-EXACTLY.

    `_valid_redirect_uri` ACCEPTS a registered value carrying whitespace (` https://client.example/cb`,
    a trailing NBSP), and `_redirect_uri_matches`' exact-string arm then compares the uri the route
    forwards against that registered string. So trimming before forwarding turns an accepted
    registration into `400 redirect_uri is not registered for this client` at the AS — the flow dies
    AFTER the visitor consented, with a message blaming their registration, and no predicate-level
    test can see it because both predicates say "fine".

    This asserts the VALUE, not the verdict: what `validate()` returns must be the raw input.
    """
    from tortoise.oauth import _redirect_uri_matches

    for raw in (" https://client.example/cb", "https://client.example/cb ",
                "https://client.example/cb\u00a0"):
        params = dict(_PARAMS, redirect_uri=raw)
        out = _run("start_validate", params=params, wantValidated=True)
        # The route ACCEPTS it (the AS accepts it at registration)...
        assert out.get("validated") is not None, (raw, out)
        forwarded = out["validated"]["redirect_uri"]
        assert forwarded == raw, (
            f"the route forwards {forwarded!r} for a registered {raw!r} — the AS compares "
            "byte-exactly, so every redemption of this consent answers "
            "`redirect_uri is not registered for this client`")
        assert _redirect_uri_matches(raw, forwarded), (
            f"the forwarded value does not match its own registration: {raw!r} vs {forwarded!r}")


def test_a_second_identity_cannot_take_over_a_flow_by_re_entering_it() -> None:
    """THE bypass the previous test could not see: ``COALESCE(excluded, existing)`` is last-writer-wins.

    That order preserves a known owner against `null` (which is all the signed-out return-leg test
    exercised) and does NOT preserve it against a DIFFERENT identity. So one GET from B —
    `/api/consent/start?<A's params>&state=<A's state>` — rewrote the row to B, and B's mint then
    passed the foreign-owner refusal: an assertion asserting B, bound to A's redirect_uri /
    code_challenge / state, redeemed into a code delivered to A's client carrying B's identity.
    A's own mint started answering 403 on A's own flow.

    The owner is now the FIRST one recorded, AND the attempt key decides who may write it at all.
    This test drives both with a SESSION for a second identity — not a signed-out leg, which both
    COALESCE orders satisfy.

    ⚠️ The row is seeded WITH a key hash on purpose. Seeding it without one (as this test first
    did) let it pass while a foreign caller's key was written into the row: the `user_id` CASE
    happened to preserve the already-set owner, so the assertion held even though the row's KEY had
    been taken over — which is the precondition for the next write to succeed. Hence the hash
    assertion below.
    """
    owned = [{
        "state": "state-xyz", "client_id": "client-abc",
        "redirect_uri": "https://client.example/cb",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "scope": "mcp", "resource": None, "user_id": "user-1",
        "created_at": 0, "expires_at": 9_999_999_999_999, "attempt_key_hash": "a" * 64,
    }]
    out = _run("start_signed_in", seededAttempts=owned, sessionUserId="user-2",
               params=dict(_PARAMS, attempt_key="b-attempt-key"))
    rows = [r for r in out["attempts"] if r["state"] == "state-xyz"]
    assert len(rows) == 1, rows
    assert rows[0]["user_id"] == "user-1", (
        f"a second identity (user-2) TOOK OVER a flow user-1 began — the row now says "
        f"{rows[0]['user_id']!r}, so user-2 can mint an assertion into user-1's consent "
        "(identity injection: the foreign-owner refusal at token.ts becomes unreachable by one GET)")
    assert rows[0]["attempt_key_hash"] == "a" * 64, (
        "the attempt KEY was overwritten by a caller that does not hold it — the takeover is one "
        "step away: whoever owns the hash owns every later write to this row")
    assert out["status"] == 403, f"a foreign key was ADVANCED into the flow: {out}"


def test_a_row_from_an_OLD_BUILD_is_dead_rather_than_adoptable() -> None:
    """#10208, the rollout window: rows written BEFORE the key column existed have `NULL` there.

    `COALESCE(consent_attempts.attempt_key_hash, excluded.attempt_key_hash)` ADOPTED a caller's key
    into such a row, and `owns_flow` then compared against the value it had just installed — so the
    first caller to name the `state` OWNED the flow, while `token.ts` read the same NULL-hash row as
    nobody's. The two legs disagreed about one row, and the invariant this commit exists to
    establish did not hold for every attempt in flight during a deploy (≤15 min, extended by each
    re-entry). Such a row is now dead: the key column is written ONLY on insert, and a NULL hash
    fails the fill's `IS NOT NULL` guard, which is exactly the mint's verdict.

    The table here is the LEGACY one (no `attempt_key_hash`), so this also exercises the shipped
    `ALTER … ADD COLUMN` bootstrap path.
    """
    legacy = [{
        "state": "state-xyz", "client_id": "client-abc",
        "redirect_uri": "https://client.example/cb",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "scope": "mcp", "resource": None, "user_id": None,
        "created_at": 0, "expires_at": 9_999_999_999_999,
    }]
    out = _run("start_signed_in", seededAttempts=legacy, sessionUserId="user-2",
               wantLegacySchema=True, params=dict(_PARAMS, attempt_key="b-attempt-key"))
    rows = [r for r in out["attempts"] if r["state"] == "state-xyz"]
    assert len(rows) == 1, rows
    assert rows[0]["attempt_key_hash"] is None, (
        "a caller ADOPTED a pre-column row by presenting its own key — from that moment `owns_flow` "
        "is true for it and the row's ownership is decided by whoever asked first")
    assert rows[0]["user_id"] is None, f"a pre-column row was filled by {rows[0]['user_id']!r}"
    assert out["status"] == 403, f"a dead pre-column flow was advanced instead of refused: {out}"


def test_the_shipped_DDL_is_what_creates_the_table() -> None:
    """The fakes substitute the STORE and the PROVIDER only — never the schema.

    `FakeD1.exec()` used to be a no-op while the double carried its own copy of the CREATE TABLE,
    so the shipped DDL never ran in any test: renaming a column in it left every route test green
    while production answered 503 on every `/api/consent/start`. Here the table is created by the
    code under test, and the assertion is on a column only that DDL defines.
    """
    out = _run("start_cold_browser")
    assert out["status"] == 302, out
    row = out["attempts"][0]
    assert row.get("attempt_key_hash"), (
        "the shipped CREATE TABLE did not define `attempt_key_hash` — the double must not supply "
        f"the schema: {sorted(row)}")


def test_start_forwards_the_opaque_state_RAW_so_the_clients_csrf_check_survives() -> None:
    """`state` is opaque and is echoed to the client, which compares it BYTE-FOR-BYTE.

    `validate()` used to `trim()` it, so a client whose `state` carries padding — a legitimate,
    RFC 6749-opaque value — received a different `state` back after the visitor consented and
    (correctly) abandoned the callback as a CSRF mismatch. Nothing in the predicate layer shows it:
    the route accepts, the AS accepts, and the flow dies after consent. Same class as `redirect_uri`
    two lines above, which is forwarded raw for the same reason.
    """
    for raw in ("  state-xyz  ", "\tstate-xyz", "state-xyz\n", "\u00a0state-xyz"):
        out = _run("start_validate", params=dict(_PARAMS, state=raw), wantValidated=True)
        assert out.get("validated") is not None, (raw, out)
        assert out["validated"]["state"] == raw, (
            f"the route recorded/forwarded state {out['validated']['state']!r} for a client's "
            f"{raw!r}: the CLIENT compares state byte-for-byte after consent, so this flow is "
            "abandoned as a CSRF mismatch after the visitor already approved")


@pytest.mark.parametrize("broken,needle", [
    ({"code_challenge": "short"}, "code_challenge"),
    ({"state": ""}, "state"),
    ({"redirect_uri": "javascript:alert(1)"}, "redirect_uri"),
    ({"redirect_uri": "https://client.example/cb#frag"}, "fragment"),
])
def test_start_validates_the_params_the_way_the_AS_will(broken: dict, needle: str) -> None:
    """A request this route advances must not be one the AS then refuses.

    The `code_challenge` length floor is RFC 7636 §4.2's, and the loopback exception to https
    is RFC 8252 §7.3's — a `javascript:` redirect is refused outright rather than normalised.
    """
    params = dict(_PARAMS, **broken)
    out = _run("start_validate", params=params)
    assert out["status"] == 400, out
    assert out["body"]["error"] == "invalid_request"
    assert needle in out["body"]["message"], out["body"]["message"]


def test_the_store_fault_residual_names_a_home_this_fold_does_not_close() -> None:
    """#10790 review (P2): the residual's declared home must OUTLIVE the fold.

    Both consent legs still EMIT `consent_store_unavailable` when a store fault
    raises. ⚠️ Read the biconditional for what it actually holds: it is the ARM
    that is still emitted, not the raw body. Since #10865 arm B the
    `start` leg renders that arm as a PAGE (`x-consent-refusal: …`, asserted by
    `test_every_REFUSAL_arm_of_the_carriage_is_a_page_and_keeps_its_status`),
    and the mint leg (`token.ts`) still answers JSON — deliberately, because the
    AS page's `fetch()` is its reader and that page renders the human copy.
    The CONDITION is what is unfixed: which store call raises is not
    determinable from outside and needs `wrangler pages deployment tail`.

    That arm was recorded on #10487 — which this fold CLOSES — so after landing
    the residual was reachable only by someone who already knew to read a closed
    issue's comments. Its open home is #10865, filed from that review.

    The assertion is a BICONDITIONAL so the guard cannot rot into a tautology either way:

    * the arm is still emitted and this file's docstring has lost the open home → RED
      (the residual survives with no reachable record: the defect this pins);
    * the arm is FIXED and the docstring still declares it → RED (a stale claim pointing
      the next reader at a closed thread). Fixing the arm means updating the note here,
      and this test says so at the moment it happens.

    ⛔ NOT a licence to re-point it: presenting the arm as a page does NOT fix the
    fault, so this paragraph stays until the `503` condition itself does.
    """
    routes = CONSENT_DIR / "start.ts", CONSENT_DIR / "token.ts"
    arm_present = any(
        "consent_store_unavailable" in path.read_text(encoding="utf-8")
        for path in routes
    )
    declared = "tracked OPEN on #10865" in (__doc__ or "")

    assert arm_present == declared, (
        "the store-fault residual and its declared home disagree (#10487 is closed by "
        f"this fold; its open home is #10865): arm_still_emitted={arm_present}, "
        f"docstring_names_the_open_home={declared}. If the arm is present, keep the "
        "#10865 paragraph in this module docstring; if it was fixed, DELETE the "
        "paragraph instead of re-pointing it."
    )


def test_the_whitespace_attempt_key_residual_is_CLOSED_and_says_so(monkeypatch) -> None:
    """#10790 review (P2) → RE-STATED by #10794: the arm is closed, and the record must move.

    THE RESIDUAL THIS PINNED, verbatim from the version before #10794: "`presented_consent_attempt_key`'s
    docstring records a residual the AS hop does not close: the page and `start.ts` do not strip, so a
    whitespace `attempt_key` presented STRAIGHT to `/api/consent/start` — bypassing the AS — is still
    adopted verbatim (`start.ts::presentedKey || newAttemptKey()`)."

    That is now FALSE BY CONSTRUCTION: `start.ts` adopts a presented key only when its MAC verifies,
    so `%20` (or any other value nobody minted) verifies nowhere and is replaced by a MINTED one. The
    biconditional is therefore re-stated in the direction the new code runs:

      * the GATE must exist in `start.ts` while the docstring claims the arm is closed → RED if the
        verification is ever removed (the claim would become the lie this pin exists for);
      * a well-formed CHOSEN key is proved to be refused END TO END below, so "the gate exists" is
        not being read as "the gate works".

    ⛔ NOT a deletion and not a weakening: the previous version could be satisfied by a docstring
    sentence alone. This one requires the shipped code to carry the gate AND requires the behaviour
    to be measured, which is the only form of this claim that can fail.
    """
    start_ts = (CONSENT_DIR / "start.ts").read_text(encoding="utf-8")
    adopts_verbatim = (
        'const presentedKey = url.searchParams.get(ATTEMPT_KEY_PARAM) ?? "";' in start_ts
        and "const attemptKey = presentedKey || newAttemptKey();" in start_ts
    )
    gated_by_a_mac = (
        "const verifiedPresented = await verifyAttemptKey(env, presentedKey, flow);" in start_ts
        and "await mintedAttemptKey(env, flow)" in start_ts
    )
    assert not adopts_verbatim, (
        "start.ts still adopts a presented attempt key WITHOUT verifying it — that is the #10794 "
        "defect (a caller choosing a flow's key), and no docstring can close it")

    source = (REPO / "tortoise" / "oauth.py").read_text(encoding="utf-8")
    start = source.index("def presented_consent_attempt_key")
    end = source.find("\ndef ", start + 1)
    docstring = source[start:end if end != -1 else len(source)]
    declares_it_closed = "THE WHITESPACE ARM IS CLOSED by #10794" in docstring

    # ⛔ ONE assertion, so both directions of the claim are REACHABLE (#13721 review, rule 3).
    # A separate unconditional `assert gated_by_a_mac` above this line made the "gate removed ⇒ the
    # sentence must go" direction unreachable — it fired first, and what survived was equivalent to
    # `assert declares_it_closed`. The gate's EXISTENCE is not lost by folding: it is measured
    # behaviourally a few lines down (a well-formed CHOSEN key must not become the row's key), which
    # is the only form of that claim a source-shape check could not substitute for anyway.
    assert gated_by_a_mac == declares_it_closed, (
        "the whitespace-arm record and the code disagree: "
        f"start_ts_gates_adoption_by_a_mac={gated_by_a_mac}, "
        f"docstring_declares_the_arm_closed={declares_it_closed}. Both directions are the claim: "
        "while the gate exists the docstring must say the arm is closed; if the gate is removed the "
        "sentence must go rather than stand as a false claim."
    )

    # …and the behaviour, not just the source shape: a well-formed CHOSEN key — 43 chars, exactly
    # what a shape check would accept — must NOT become the row's key.
    chosen = "a" * 43
    out = _run("start_cold_browser", params=dict(_PARAMS, attempt_key=chosen))
    assert out["status"] == 302, out
    assert _key_from(out["location"]) != chosen, (
        "a client-CHOSEN key was adopted as the flow's key — RFC 9126 §2 says the flow reference "
        "must not be client-chosen, and this is the one assertion that measures it end to end")
    import hashlib
    assert out["attempts"][0]["attempt_key_hash"] != hashlib.sha256(chosen.encode()).hexdigest(), (
        "the row is keyed on the value the CLIENT chose: whoever chose it owns the flow")


def test_the_bridge_record_does_not_claim_the_entry_leg_ever_stopped_minting() -> None:
    """#10790 review (P2) → RE-STATED by #10794: the entry leg STILL mints, and the record says so.

    `docs/engineering/auth/consent-identity-bridge.md` described the delivered rule as "…ADOPTED by
    `/api/consent/start` on the insert — the entry leg no longer invents one". It still does: when
    `start` is handed no key, or a key it cannot verify, it mints one (`mintedAttemptKey`, now SIGNED
    so the NEXT leg of the same flow accepts it — an unsigned replacement would be refused by the very
    check this change adds, rebuilding the #10487 dead end). That IS the residual: a caller can begin
    a flow holding a key only it has, the first-mover dead end tracked on #10865. A record that
    denied it would make the residual read narrower than it is.

    BICONDITIONAL, re-stated for the new code shape: while the fallback mint exists the record MUST
    name it; once that path is removed, the sentence must be DELETED rather than left standing.
    """
    start_ts = (CONSENT_DIR / "start.ts").read_text(encoding="utf-8")
    mints_when_handed_none = (
        'const presentedKey = url.searchParams.get(ATTEMPT_KEY_PARAM) ?? "";' in start_ts
        and "await mintedAttemptKey(env, flow)" in start_ts
    )

    doc = (
        REPO / "docs" / "engineering" / "auth" / "consent-identity-bridge.md"
    ).read_text(encoding="utf-8")

    assert "the entry leg no longer" not in doc, (
        "the bridge record claims the ENTRY leg stopped minting an attempt key, but `start.ts` "
        "still mints one (`await mintedAttemptKey(env, flow)`) when it is handed none or cannot verify "
        "what it was handed. Restore the qualifier — the entry leg mints one when it is handed none "
        "(the direct-to-`start` residual on #10865) — instead of stating an absolute the "
        "code falsifies.")

    declares_the_residual = (
        "the entry leg still mints one when it is handed none" in doc
    )
    assert mints_when_handed_none == declares_the_residual, (
        "the entry-leg mint and the record disagree: "
        f"start_ts_mints_when_handed_none={mints_when_handed_none}, "
        f"record_states_the_residual={declares_the_residual}. While `start.ts` mints a key it was "
        "not handed the record must name it; if that path is removed, DELETE the sentence instead "
        "of leaving a stale claim."
    )


# ── #10488: the key fingerprint, and why it must agree ACROSS the two languages ──

def test_the_BFF_publishes_the_SAME_fingerprint_the_AS_computes() -> None:
    """THE property behind #10488: one number, two languages, one meaning.

    The defect was two deployments holding different `CONSENT_TOKEN_SECRET` values with nothing
    comparing them. The fix makes each half publish `sha256(key)[:12]` and a third party compare the
    two — which only works if the two halves derive it from the SAME BYTES. A Python side that
    trimmed the value while TypeScript did not would publish two DIFFERENT numbers for one key,
    i.e. a permanent false SPLIT; the inverse (both trimming) would publish the SAME number for two
    values that HMAC different bytes, i.e. a false AGREE over a broken bridge.

    So the same secret goes through the shipped TypeScript and the shipped Python, and the outputs
    are compared against EACH OTHER — not against a constant each side could satisfy alone.
    """
    from tortoise.consent_token import consent_key_fingerprint

    secret = "test-consent-secret-0123456789abcdef"
    out = _run("consent_key")
    assert out["status"] == 200, out
    cases = {c["label"]: c for c in out["cases"]}

    configured = cases["configured"]["body"]
    assert configured["key_fingerprint"] == consent_key_fingerprint(secret), (
        "the Pages half and the AS half derive different fingerprints from the SAME key: every "
        "consent-key comparison would report a split that does not exist"
    )
    assert configured["configured"] is True and configured["reason"] is None, configured
    # ⛔ THE WHITESPACE ARM, and it is the only case that can SEE A NORMALISATION on the TS side.
    # Every case above uses a whitespace-free secret, where `secret.trim()` is a no-op — measured: a
    # `trim()` added to `consentKeyFingerprint` alone kept this whole suite green, while the Pages
    # half published `fp(trimmed)` for a secret the mint signs as `fp(padded)` — the false AGREE this
    # field exists to prevent, with a green light in front of it. `key.ts` has NO padded-value refusal
    # (the Python half short-circuits on `_secret_state() == "padded"`), so this arm compares the two
    # FUNCTIONS on the padded bytes instead of the two published payloads — which is the only
    # comparison a padding difference cannot be routed around.
    padded_case = cases["padded"]["body"]
    assert padded_case["key_fingerprint"] == consent_key_fingerprint(" " + secret + "\n"), (
        "the Pages half NORMALISED the secret before hashing it. The AS signs the RAW bytes (byte-exact,"
        " never stripped), so the two halves would publish the same fingerprint for different signing"
        " inputs — the silent split, wearing an AGREE"
    )
    assert padded_case["key_fingerprint"] != consent_key_fingerprint(secret), (
        "the padded arm did not move the fingerprint, so it cannot detect a normalisation at all"
    )
    # The SHAPE the checker refuses anything else from (`tools/consent_key_check.py`): 12 lowercase
    # hex. A prefix of the key, a full digest or an uppercase value are all UNVERIFIABLE there.
    assert re.fullmatch(r"[0-9a-f]{12}", configured["key_fingerprint"]), configured
    # ⛔ THE FIELD NAMES ARE THE COMPARISON CONTRACT — the AS publishes the same three keys on
    # `/health` under `consent_token_key` (`tortoise.consent_token.consent_token_key_health`), and a
    # half that spelled them differently would compare as a split.
    assert set(configured) == {"key_fingerprint", "configured", "reason"}, configured
    from tortoise.consent_token import consent_token_key_health

    assert set(configured) == set(consent_token_key_health()), configured


def test_the_mint_route_and_the_fingerprint_route_read_the_key_from_the_SAME_accessor() -> None:
    """The Pages half's equivalent of "the AS cannot drift from its verifier".

    On the AS the reading provably cannot drift: `/health` calls
    `consent_token.consent_token_key_health()`, the same module the VERIFIER uses, and a pin in
    `test_consent_key_fingerprint_10488.py` asserts that helper holds no `hashlib` of its own.

    The Pages half had no such guarantee: `api/consent/token.ts` and `api/consent/key.ts` each read
    `env.CONSENT_TOKEN_SECRET` for themselves, with nothing enforcing that the two reads resolve to
    the same bytes. A future edit that derived one of them differently (trimming, a build-time
    fallback, a second env name) would publish a fingerprint of bytes the mint no longer signs with —
    a GREEN AGREEMENT in front of a broken bridge, the exact failure this mechanism exists to expose.

    ⛔ So this is a SOURCE pin, not a behaviour pin, and deliberately so: the guarantee is about where
    the value comes from, which a behavioural test cannot see (both routes would still work with two
    independent reads, until the day they diverge). `consentSecret()` is the one accessor; neither
    route may read the variable itself.
    """
    functions = REPO / "website/apps/dashboard/functions"
    mint = (functions / "api/consent/token.ts").read_text(encoding="utf-8")
    publish = (functions / "api/consent/key.ts").read_text(encoding="utf-8")
    def code_lines(source: str) -> list[str]:
        """Every line that is CODE, so a comment explaining the rule cannot satisfy or break it.

        Crude on purpose (a `//` or block-comment line), and named so its limit is visible: a TRAILING
        `//` comment on a real statement is not stripped, which can only make this test stricter.
        """
        stripped = []
        in_block = False
        for line in source.splitlines():
            bare = line.strip()
            if in_block:
                if bare.endswith("*/") or bare.startswith("*"):
                    in_block = not bare.endswith("*/")
                    continue
                continue
            if bare.startswith("/*"):
                in_block = not bare.endswith("*/")
                continue
            if bare.startswith(("//", "*")):
                continue
            stripped.append(line)
        return stripped

    for name, source in (("token.ts", mint), ("key.ts", publish)):
        code = "\n".join(code_lines(source))
        assert "consentSecret(" in code, f"{name} does not go through the shared accessor"
        assert "env.CONSENT_TOKEN_SECRET" not in code, (
            f"{name} reads env.CONSENT_TOKEN_SECRET directly — the second independent read is how the "
            "mint and the published fingerprint can one day describe different bytes"
        )
    bridge = (functions / "_shared/auth/consent-bridge.ts").read_text(encoding="utf-8")
    assert "export function consentSecret(" in bridge, "the shared accessor is gone"


def test_a_DIFFERENT_key_publishes_a_DIFFERENT_fingerprint() -> None:
    """The reading must MOVE with the key, or a split would be invisible for ever."""
    out = _run("consent_key")
    cases = {c["label"]: c for c in out["cases"]}
    assert (cases["configured"]["body"]["key_fingerprint"]
            != cases["other_key"]["body"]["key_fingerprint"]), (
        "two different keys published the same fingerprint — the drift this route exists to expose "
        "would report agreement"
    )


def test_an_UNPROVISIONED_pages_deployment_publishes_null_and_a_code() -> None:
    """Absence is `null` + `configured: false`, never a hash of nothing and never `""`.

    A fingerprint of a key that cannot sign is a reading about nothing, and it would let an
    unprovisioned deployment compare as EQUAL to a working one — the false agreement that would make
    this signal useless in the direction that matters.
    """
    out = _run("consent_key")
    cases = {c["label"]: c for c in out["cases"]}
    body = cases["unconfigured"]["body"]
    assert body == {"key_fingerprint": None, "configured": False, "reason": "not_set"}, body
    assert cases["unconfigured"]["status"] == 200


def test_the_key_route_is_not_CACHEABLE() -> None:
    """⛔ THE LOAD-BEARING HEADER. Pages bakes env at deploy time.

    Measured 2026-11-01: after the dashboard value was corrected, the already-deployed Function kept
    signing with the OLD key until a new deployment existed. A cached fingerprint would therefore
    keep reporting the PREVIOUS deployment's key — the exact condition this route exists to expose,
    cached and re-served.
    """
    out = _run("consent_key")
    cache = {c["label"]: c.get("cacheControl") for c in out["cases"]}
    assert "no-store" in (cache["configured"] or ""), cache
    # And it advertises no CORS: it is read by a server-side checker, not a browser, so an
    # `Allow-Origin` here would be a credentialed-surface advertisement on a credential-free route.
    assert {c["label"]: c.get("allowOrigin") for c in out["cases"]}["configured"] is None


def test_the_key_route_answers_every_non_GET_verb_itself() -> None:
    """405, not the platform's 404 — and never `next()` (the asset server).

    Same Pages routing rule `token.ts` documents: exporting `onRequestGet` BESIDE `onRequest` makes
    the `onRequest` arm unreachable for every verb. So the export set is pinned here, and the verb
    arms are asserted to reach THIS handler.
    """
    out = _run("consent_key")
    assert out["exports"] == ["onRequest"], out["exports"]
    cases = {c["label"]: c for c in out["cases"]}
    for label in ("method_POST", "method_PUT", "method_DELETE", "method_OPTIONS"):
        assert cases[label]["status"] == 405, cases[label]
        assert cases[label]["body"] == {"error": "method_not_allowed"}, cases[label]
        assert cases[label]["nextCalled"] is False, (
            f"{label} was handed to next() — the asset server's 404 is what this arm prevents"
        )


# ═══════════════════════════════════════════════════════════════════════════
# #10794 — the `kid`-keyed key set, CROSS-HALF
#
# `CONSENT_TOKEN_KEYS` is parsed twice, in two languages: `consent_token.py::parse_consent_token_keys`
# (the AS, which VERIFIES) and `consent-bridge.ts::consentKeySet` (the app, which MINTS). They decide
# which BYTES a kid names. A one-sided edit — a trimmed secret, a different split, a different
# fallback kid — makes a rotation mint under one key and verify under another, and the symptom is
# `401 invalid_token` on every redemption with the mint still answering 200 (the #10488 class, one
# field along). So the TABLE below is the input to both implementations and the assertions compare
# their answers, rather than each half being checked against itself.
# ═══════════════════════════════════════════════════════════════════════════

_KEY_SET_OLD = "consent-key-OLD-0123456789abcdef0123456789abcdef"
_KEY_SET_NEW = "consent-key-NEW-0123456789abcdef0123456789abcdef"

#: Every shape an operator (or a typo) can present. Literal on purpose: a computed set would make
#: the table auto-agree with whatever the code under test does.
_KEY_SET_SHAPES = [
    {"label": "legacy_single_secret", "secret": _TEST_SECRET},
    {"label": "two_kids_declared_order", "keys": f"old={_KEY_SET_OLD},new={_KEY_SET_NEW}"},
    {"label": "current_named", "keys": f"old={_KEY_SET_OLD},new={_KEY_SET_NEW}", "current": "new"},
    # A base64 secret carries its own padding, and each entry splits on its FIRST `=` so it survives.
    {"label": "base64_padding_kept", "keys": f"k1={_KEY_SET_OLD}=="},
    {"label": "current_names_nothing", "keys": f"old={_KEY_SET_OLD}", "current": "typo"},
    {"label": "no_separator", "keys": "no-separator-here"},
    {"label": "duplicate_kid", "keys": f"k1={_KEY_SET_OLD},k1={_KEY_SET_NEW}"},
    {"label": "empty_secret", "keys": "k1="},
    # Absent-or-blank is the LEGACY deployment, not a fault: `None, None` from the Python parser and
    # the single-secret shape from TypeScript.
    {"label": "blank_keys_falls_back", "keys": "   ", "secret": _TEST_SECRET},
    # Whitespace is not a kid name: the strip happens before the membership test on BOTH halves.
    {"label": "whitespace_current_is_unset",
     "keys": f"old={_KEY_SET_OLD},new={_KEY_SET_NEW}", "current": "   "},
    # A kid carrying the attempt-key separator could re-select another key (#10794).
    {"label": "kid_with_dot", "keys": f"k.1={_KEY_SET_OLD}"},
]


def _set_consent_key_env(monkeypatch, shape: dict) -> None:
    for name in ("CONSENT_TOKEN_KEYS", "CONSENT_TOKEN_CURRENT_KID", "CONSENT_TOKEN_SECRET"):
        monkeypatch.delenv(name, raising=False)
    if shape.get("keys") is not None:
        monkeypatch.setenv("CONSENT_TOKEN_KEYS", shape["keys"])
    if shape.get("current") is not None:
        monkeypatch.setenv("CONSENT_TOKEN_CURRENT_KID", shape["current"])
    if shape.get("secret") is not None:
        monkeypatch.setenv("CONSENT_TOKEN_SECRET", shape["secret"])


def test_the_key_set_is_PARSED_the_SAME_WAY_by_both_halves(monkeypatch) -> None:
    """THE cross-half pin: same shapes in, same kids/current/signing-bytes out.

    `secret` is compared too, because "the same kid" is worthless if the two halves then sign with
    different bytes — that is precisely the split #10488's fingerprint exists to detect, and a
    parser that normalised on one side would CREATE it rather than report it.
    """
    from tortoise import consent_token

    out = _run("key_set", shapes=_KEY_SET_SHAPES)
    assert [c["label"] for c in out["cases"]] == [s["label"] for s in _KEY_SET_SHAPES], out

    for shape, ts in zip(_KEY_SET_SHAPES, out["cases"], strict=True):
        _set_consent_key_env(monkeypatch, shape)
        # The EFFECTIVE set, i.e. what the verifier will accept — not the raw parse. On the legacy
        # deployment the parse is `None` and this function synthesises the one key under `LEGACY_KID`,
        # which is exactly the set the app half must also see.
        accepted = consent_token.consent_token_keys()
        py_kids = list(accepted) if accepted else None
        fault = consent_token.consent_token_secret_problem()
        py_current = consent_token.consent_token_current_kid()
        py_secret = consent_token.consent_token_secret()

        assert ts["kids"] == py_kids, (
            f"{shape['label']}: the two halves disagree about which kids exist — "
            f"TS {ts['kids']} vs Python {py_kids} (fault={fault!r})")
        assert ts["current"] == py_current, (
            f"{shape['label']}: the halves disagree about which kid MINTS — "
            f"TS {ts['current']!r} vs Python {py_current!r}")
        assert ts["secret"] == py_secret, (
            f"{shape['label']}: the halves disagree about the SIGNING BYTES for that kid — "
            f"TS {ts['secret']!r} vs Python {py_secret!r}")
        assert ts["mintKid"] == py_current, (
            f"{shape['label']}: `consentCurrentKid` and `consent_token_current_kid` disagree — "
            "the mint route would stamp a kid the AS refuses")


def test_the_padding_of_a_base64_secret_SURVIVES_the_parse_on_both_halves() -> None:
    """Named separately because it is the shape a "tidy" edit breaks first.

    Splitting each entry on its LAST `=` (or using a `split("=")` bound to exactly two parts) would
    strip a secret's own padding — silently signing with different bytes than the other half holds.
    """
    shape = next(s for s in _KEY_SET_SHAPES if s["label"] == "base64_padding_kept")
    out = _run("key_set", shapes=[shape])
    assert out["cases"][0]["secret"] == _KEY_SET_OLD + "==", out["cases"][0]
    assert out["cases"][0]["kids"] == ["k1"], out["cases"][0]


# ═══════════════════════════════════════════════════════════════════════════
# #10794 — the AS signs `attempt_key`, and the page adopts ONLY a verified key
#
# The defect: `/api/consent/start` is directly navigable (it is the one API path `/auth`'s return
# allowlist admits) and it adopted WHATEVER `attempt_key` it was handed. The row's insert-only hash
# is the flow's ownership proof, so a caller could choose the key of a flow it did not create —
# RFC 9126 §2's "must not be client-chosen", and RFC 9700's reused-value detection.
#
# ⛔ A SHAPE CHECK IS NOT THE FIX, and the first test below is written to make that visible: the
# value it presents is a well-formed 43-character base64url string, which any shape gate accepts.
# What distinguishes a minted key from a chosen one is a MAC only the key holder can produce.
# ═══════════════════════════════════════════════════════════════════════════

def test_start_refuses_a_presented_key_the_AS_did_not_mint(monkeypatch) -> None:
    """⭐ THE FAIL-FIRST TEST: a key the CLIENT chose must not become the row's key.

    MEASURED ON `origin/main` (before this change): the presented value below is adopted — the route
    returns it in its own return target and the row's `attempt_key_hash` is `sha256(<that value>)`,
    so whoever chose it owns the flow. This test REDS there and passes here.

    The presented value is deliberately WELL-FORMED — 43 base64url characters, the same length the
    AS mints — because that is the value a shape-only "fix" would still adopt. What it is missing is
    a MAC, which is the only thing an unprivileged caller cannot produce.

    AND THE FLOW STILL COMPLETES, which is the other half of the contract: a refused key is treated
    as ABSENT, so the visitor is handed a MINTED one and their sign-in return leg still works. A
    refusal that dead-ended here would trade one defect for the #10487 one.
    """
    import hashlib

    # ⛔ TWO CHOSEN VALUES, and the SECOND is the one that matters: `well_shaped` has the exact
    # structure and segment lengths of a minted key (kid, 43-char random part, 43-char MAC) and only
    # the MAC is wrong. A SHAPE check — the option the standards exclude — accepts it, so a suite
    # that only tried the first value would let "looks minted" pass as "was minted". Measured: with
    # `verifyAttemptKey` reduced to a shape check, the first value alone still red the route test by
    # its LENGTH check, not by its MAC.
    chosen = "a" * 43
    well_shaped = "consent-1." + "b" * 43 + "." + "c" * 43
    for label, presented in (("no_segments", chosen), ("forged_mac", well_shaped)):
        first = _run("start_cold_browser", params=dict(_PARAMS, attempt_key=presented))
        assert first["status"] == 302, (label, first)
        minted_key = _key_from(first["location"])
        assert minted_key != presented, (
            f"[{label}] the route ADOPTED a key the client chose — the client now owns this flow, "
            "and every later leg (the owner fill, the mid-flow return, the mint) will be satisfied "
            "by a value it holds")
        assert first["attempts"][0]["attempt_key_hash"] != hashlib.sha256(
            presented.encode()).hexdigest(), (
            f"[{label}] the ROW is keyed on the value the client chose, even though the browser was "
            "handed another one — the two are now split, and the visitor's own return leg will be "
            "refused")
        assert first["attempts"][0]["attempt_key_hash"] == hashlib.sha256(
            minted_key.encode()).hexdigest(), (
            f"[{label}] the row is keyed on neither the chosen nor the minted value — the attempt "
            "key is no longer the thing the row is keyed on, which is the whole ownership proof "
            "(#10208)")
        # …the caller cannot then walk in on the key it tried to install.
        foreign = _run("start_signed_in", seededAttempts=first["attempts"],
                       sessionUserId="user-1", params=dict(_PARAMS, attempt_key=presented))
        _assert_refusal_page(foreign, "flow_not_yours", 403)
    # …and the MINTED key works end to end: return leg fills the owner and advances.
    back = _run("start_signed_in", seededAttempts=first["attempts"],
                sessionUserId="user-1", params=dict(_PARAMS, attempt_key=minted_key))
    assert back["status"] == 302, f"the replacement key dead-ended the flow: {back}"
    assert back["attempts"][0]["user_id"] == "user-1", back["attempts"][0]


def test_the_SIGNED_attempt_key_crosses_the_halves_in_BOTH_directions(monkeypatch) -> None:
    """Python signs and TypeScript verifies (the AS→app leg), and the reverse (the entry leg).

    Both halves mint, so both directions are load-bearing: the AS mints on the bounce, `start` mints
    when it is handed none or something unverifiable. A one-sided change to the MAC input or to the
    value's format makes exactly one of these directions fail — silently, since an unverifiable key
    is replaced rather than refused — so the pair is compared here rather than each half against
    itself. Since #10865 the MAC also binds the canonicalized flow: a key minted for flow A must
    NOT verify for flow B, padded fields must canonicalize identically, and delimiter collisions
    must not alias.
    """
    from tortoise import consent_token

    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.delenv("CONSENT_TOKEN_KEYS", raising=False)
    monkeypatch.delenv("CONSENT_TOKEN_CURRENT_KID", raising=False)

    flow_a = dict(_FLOW)
    flow_b = dict(_FLOW, state="state-other")
    flow_c = dict(_FLOW, client_id="client-other")
    flow_d = dict(_FLOW, redirect_uri="https://client.example/other")
    as_minted = consent_token.mint_attempt_key(**flow_a)
    random_part = as_minted.split(".")[1]
    chosen = "b" * 43
    mac = as_minted.rsplit(".", 1)[1]
    flipped = ("A" if mac[0] != "A" else "B") + mac[1:]
    forged_mac = as_minted[:-len(mac)] + flipped
    assert forged_mac != as_minted, "the test's own mutation was a no-op"
    assert (consent_token._b64url_decode(flipped, "the forged MAC")
            != consent_token._b64url_decode(mac, "the minted MAC")), (
        "the test's own mutation decoded to the SAME 32 bytes — the MAC comparison would accept it "
        "and the assertion below would red a correct tree")

    # Padded flow fields: minted with whitespace, verified with the unpadded equivalents (and the
    # reverse direction below), proving the two languages trim identically instead of dead-ending.
    padded_flow = dict(flow_a, state="  state-xyz\n", client_id="\tclient-abc ",
                       redirect_uri=" https://client.example/cb ")
    padded_minted = consent_token.mint_attempt_key(**padded_flow)

    # Delimiter-collision pair: naive `|` joining would make these two canonical strings identical.
    collide_a = {"state": "a|b", "client_id": "c", "redirect_uri": "https://client.example/cb"}
    collide_b = {"state": "a", "client_id": "b|c", "redirect_uri": "https://client.example/cb"}
    collide_minted = consent_token.mint_attempt_key(**collide_a)

    # Legacy v1 key: MAC over `attempt_key|v1|<random>` only.
    import hashlib
    import hmac
    v1_mac = hmac.new(_TEST_SECRET.encode(), ("attempt_key|v1|" + random_part).encode(),
                      hashlib.sha256).digest()
    v1_key = "consent-1." + random_part + "." + consent_token._b64url_encode(v1_mac)
    assert consent_token.verify_attempt_key(v1_key, **flow_a) is None, (
        "a legacy v1 key still verified under v2 — it must be treated as absent/re-minted")

    out = _run("attempt_key", cases=[
        {"label": "as_minted", "value": as_minted, "flow": flow_a},
        {"label": "chosen", "value": chosen, "flow": flow_a},
        {"label": "empty", "value": "", "flow": flow_a},
        {"label": "forged_mac", "value": forged_mac, "flow": flow_a},
        {"label": "replay_other_flow", "value": as_minted, "flow": flow_b},
        {"label": "replay_other_client", "value": as_minted, "flow": flow_c},
        {"label": "replay_other_redirect", "value": as_minted, "flow": flow_d},
        {"label": "padded_flow", "value": padded_minted, "flow": flow_a},
        {"label": "delimiter_collision", "value": collide_minted, "flow": collide_b},
        {"label": "legacy_v1", "value": v1_key, "flow": flow_a},
    ], flow=flow_a, paddedFlow=padded_flow)
    got = {c["label"]: c["verified"] for c in out["cases"]}
    assert got["as_minted"] == random_part, (
        "the app half did not verify a key the AS half minted — every AS bounce key would be "
        "replaced (silently) and the mid-flow return would 403, the #10487 dead end")
    assert got["chosen"] is None, got
    assert got["empty"] is None, got
    assert got["forged_mac"] is None, (
        "a key whose MAC was edited still verified — the MAC is not being compared")
    assert got["replay_other_flow"] is None, (
        "flow A's key verified on flow B — the MAC is not bound to the flow parameters (#10865)")
    assert got["replay_other_client"] is None, (
        "flow A's key verified with a different client_id — client_id is not bound (#10865)")
    assert got["replay_other_redirect"] is None, (
        "flow A's key verified with a different redirect_uri — redirect_uri is not bound (#10865)")
    assert got["padded_flow"] == padded_minted.split(".")[1], (
        "padded client_id/state did not canonicalize to the same bytes across Python and "
        "TypeScript — a padded flow would silently dead-end (#10487 class)")
    assert got["delimiter_collision"] is None, (
        "two different flows collided under delimiter concatenation — the MAC input is not "
        "unambiguously length-prefixed")
    assert got["legacy_v1"] is None, (
        "a legacy v1 key verified under v2 — older keys must be treated as absent/re-minted")

    # …and the OTHER direction: a key the APP minted must verify on the AS half, for the same flow.
    assert out["minted"], out
    app_minted = out["minted"]
    assert consent_token.verify_attempt_key(app_minted, **flow_a) is not None, (
        "the app half minted a key the AS half cannot verify — the entry leg's own replacement value "
        "would be refused on the very next leg of the same flow")
    assert consent_token.verify_attempt_key(app_minted, **flow_b) is None, (
        "a key the app minted verified on a different state")
    assert consent_token.verify_attempt_key(app_minted, **flow_c) is None, (
        "a key the app minted verified on a different client_id")
    assert consent_token.verify_attempt_key(app_minted, **flow_d) is None, (
        "a key the app minted verified on a different redirect_uri")
    assert len(app_minted.split(".")[1]) >= 43, app_minted
    assert out["paddedMinted"], out
    assert consent_token.verify_attempt_key(out["paddedMinted"], **flow_a) is not None, (
        "a key the app minted from padded flow fields did not verify on the unpadded flow")


def test_a_flow_A_key_replayed_on_flow_B_is_rejected_and_re_minted(monkeypatch) -> None:
    """#10865: the start route re-mints an AS key minted for a DIFFERENT flow.

    The MAC now covers state/client_id/redirect_uri, so presenting flow A's key on flow B must fail
    verification and fall back to the safe path: mint a fresh key for flow B and key the row on it.
    """
    import hashlib

    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.delenv("CONSENT_TOKEN_KEYS", raising=False)
    monkeypatch.delenv("CONSENT_TOKEN_CURRENT_KID", raising=False)
    flow_a = dict(_PARAMS, state="state-from-A")
    flow_b = dict(_PARAMS, state="state-from-B")
    key_a = _as_minted_key(monkeypatch, params=flow_a)

    out = _run("start_cold_browser", params=dict(flow_b, attempt_key=key_a))
    assert out["status"] == 302, out
    minted = _key_from(out["location"])
    assert minted != key_a, (
        "flow A's attempt key was adopted on flow B — a caller could replay an AS-minted key onto "
        "another flow (#10865)")
    assert out["attempts"][0]["attempt_key_hash"] == hashlib.sha256(
        minted.encode()).hexdigest(), (
        "flow B's row was not keyed on the replacement key — the visitor's return leg would 403")


def test_a_LEGACY_v1_attempt_key_is_treated_as_absent_and_re_minted(monkeypatch) -> None:
    """An old `attempt_key|v1|` key (MAC over random part only) is absent on entry, never adopted."""
    import hashlib
    import hmac

    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.delenv("CONSENT_TOKEN_KEYS", raising=False)
    monkeypatch.delenv("CONSENT_TOKEN_CURRENT_KID", raising=False)
    from tortoise import consent_token

    random_part = "r" * 43
    v1_mac = hmac.new(_TEST_SECRET.encode(), ("attempt_key|v1|" + random_part).encode(),
                      hashlib.sha256).digest()
    v1_key = "consent-1." + random_part + "." + consent_token._b64url_encode(v1_mac)

    out = _run("start_cold_browser", params=dict(_PARAMS, attempt_key=v1_key))
    assert out["status"] == 302, out
    minted = _key_from(out["location"])
    assert minted != v1_key, (
        "a legacy v1 attempt key was adopted — v1 keys must be treated as absent/re-minted")
    assert out["attempts"][0]["attempt_key_hash"] == hashlib.sha256(
        minted.encode()).hexdigest(), "the row was not keyed on the v2 replacement key"


def test_a_PADDED_flow_bounce_key_canonicalizes_to_the_same_mac_through_start(monkeypatch) -> None:
    """Padded client_id/state must not dead-end: Python's bounce MAC and TS verification agree.

    `start.ts` trims `client_id` but forwards `state` raw; both halves canonicalize all three flow
    fields with the same trim before the length-prefixed MAC, so the AS-minted key still verifies
    and is ADOPTED rather than silently replaced.
    """
    import urllib.parse

    from tortoise.oauth import consent_bounce_url

    monkeypatch.setenv("CONSENT_TOKEN_SECRET", _TEST_SECRET)
    monkeypatch.delenv("CONSENT_TOKEN_KEYS", raising=False)
    monkeypatch.delenv("CONSENT_TOKEN_CURRENT_KID", raising=False)
    padded = dict(_PARAMS, client_id=" client-abc ", state=" state-xyz ")
    emitted = consent_bounce_url("https://app.premiselabs.co", urllib.parse.urlencode(padded))
    inner_url = urllib.parse.parse_qs(urllib.parse.urlsplit(emitted).query)["next"][0]
    inner_q = urllib.parse.parse_qs(urllib.parse.urlsplit(inner_url).query, keep_blank_values=True)
    as_key = inner_q["attempt_key"][0]
    params = {k: v[0] for k, v in inner_q.items()}

    cold = _run("start_cold_browser", params=params)
    assert cold["status"] == 302, cold
    assert _key_from(cold["location"]) == as_key, (
        "the padded bounce key was replaced instead of adopted — Python and TypeScript "
        "canonicalized the flow fields differently (silent dead-end)")
