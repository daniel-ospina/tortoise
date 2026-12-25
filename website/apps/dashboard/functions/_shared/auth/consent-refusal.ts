/**
 * The consent bridge's FAILURE FACE — a page, not a JSON blob (#10865, #10865).
 *
 * WHY THIS FILE EXISTS
 * --------------------
 * `/api/consent/start` is a route a PERSON navigates to, not an endpoint a program calls: the
 * connector sends a browser here and the browser renders whatever comes back. Every REFUSAL on that
 * route used to answer `json({error, reason})`, so a visitor whose consent attempt could not be
 * carried saw `{"error":"unavailable","reason":"consent_store_unavailable"}` on a blank page — with
 * no sentence telling them what happened and no way forward. #10487's own title names the class
 * (*"both as raw JSON"*); #10865 covers the `503` store arms and #10865 arm B the `403` refusal, and
 * they are ONE root: **the refusal states of the carriage were never given a user-facing face.**
 *
 * ⛔ "REFUSAL", not "hard failure": the five refusal arms in `start.ts` render this page. The `400
 * invalid_request` caller error and the terminal `200` flow state are a DIFFERENT CONTRACT (a
 * caller error and a decided outcome, not refusals), and under #10865's owner decision (Option A)
 * they are CONTENT-NEGOTIATED: when the request's `Accept` prefers `text/html`, `start.ts` answers
 * with `consentNegotiatedPage(...)` from this module (the same safe page shell, status preserved,
 * reason in `x-consent-refusal`); otherwise it preserves the exact JSON body and status for API
 * callers byte-for-byte. Those two `json(...)` returns therefore still exist, conditionally, and
 * must not be removed unconditionally. They are counted and classified in
 * `tests/test_oauth_consent_bff_routes.py`.
 *
 * WHAT THIS PAGE DELIBERATELY DOES
 * --------------------------------
 *  - **It changes no status code.** `403` stays `403` and `503` stays `503`. The oracle semantics of
 *    the `403` refusal (a deliberate, recorded EXEMPTION from §2.3's no-oracle rule, scoped to the
 *    mint) are carried by the STATUS and by the header below — a page that answered `200` here would
 *    silently retire that refusal, and a caller that watched the code would see nothing to refuse.
 *  - **It keeps the machine-readable reason**, in `x-consent-refusal`, so anything that watches the
 *    flow keeps a stable signal while the human gets prose. The reason never reaches the copy: a
 *    visitor cannot act on `consent_store_unavailable` and naming it is an invitation to guess.
 *  - **It decides NOTHING.** No JavaScript, no form, no link, no external asset, and NOT ONE BYTE of
 *    the request is echoed (not the query string, not a `state`, not a client id). The only way to
 *    keep "this page decides nothing" true under adversarial input is to have no decision to make:
 *    every value in the document is a compile-time constant, so there is no interpolation an
 *    attacker could reach and no destination this page could be talked into sending a browser to.
 *    The retry affordance is therefore prose ("reload this page" / "start again from your client")
 *    rather than an `href`, because any `href` would have to echo the query or choose a target.
 *  - **It makes NO outbound request at all** (`default-src 'none'`, the same credential-refusal
 *    policy shape `website/functions/_middleware.ts` uses for its stray-authorization response).
 *    ⛔ This page's URL carries the attempt key and the `state` on the legs that reach it, so a
 *    subresource request — the platform-injected analytics beacon included — would carry them in a
 *    `Referer` into some third party's log. `Referrer-Policy: no-referrer` is stamped as well, and
 *    the two are belt-and-braces on purpose: the CSP stops the request being made, the header stops
 *    the URL being attached if anything is ever added.
 *
 * WHAT IT DOES NOT DO
 * -------------------
 * It does not diagnose the fault. WHICH store call failed, and why, is not determinable from here
 * (#10865's own body records that it needs `wrangler pages deployment tail`), so this page says
 * "temporarily unavailable" and stops. It also does not soften the refusal: it renders the outcome
 * of a refusal that has ALREADY happened, one line above in `start.ts`.
 */

/**
 * The credential-refusal policy: no outbound allowance of ANY kind.
 *
 * Declared here rather than in `_shared/security-headers.ts` because it is deliberately NOT one of
 * the audited dashboard policies — putting a beacon-less policy into that set invites the "unify
 * them" edit that would relax the loaded surface. `src/securityHeaders.test.js` pins this file's
 * right to stamp it (`STRICT_LOCAL_POLICY`) AND pins the value itself, so a future edit cannot keep
 * the name and swap in a relaxed policy with every other assertion green.
 */
const CONSENT_REFUSAL_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; " +
  "frame-ancestors 'none'";

/** HSTS (#1003 §1): `_headers` does not reach Functions output, so it is stamped here. */
const HSTS = "max-age=31536000; includeSubDomains";

/**
 * The reasons this page can render. Each is the `reason` the route already published, so the header
 * keeps the exact token an existing watcher reads.
 */
export type ConsentRefusalReason =
  | "consent_store_unavailable"
  | "session_store_unavailable"
  | "as_origin_misconfigured"
  | "flow_not_yours";

interface Copy {
  title: string;
  heading: string;
  what: string;
  next: string;
}

/**
 * Two states, not four — because the VISITOR has two situations, and the reason codes are ours.
 *
 *  - the three `503` reasons (`consent_store_unavailable`, `session_store_unavailable`,
 *    `as_origin_misconfigured`) are the same thing to a person: an infrastructure or deployment
 *    fault on our side, not their doing. Rendering them distinctly would leak our topology into
 *    copy that cannot help anyone act differently.
 *    ⛔ "retryable" was the word here and NO arm earns it unconditionally: each of the three can
 *    be permanent in a state a visitor actually reaches. A genuine DDL failure in the
 *    `consent_store_unavailable` arm (`start.ts` records that no retry or restart fixes a failed
 *    `ALTER TABLE`), an ABSENT `SESSIONS` binding for `session_store_unavailable`, and the
 *    `CONSENT_AS_ORIGIN` binding itself not parsing for `as_origin_misconfigured`
 *    (`start.ts::parseAsOrigin` returns null only for a SET-but-unusable value — the default is
 *    valid) are all states a reload cannot change. The copy below therefore never PROMISES that a
 *    reload fixes it: the reload is offered as a try, and a fresh attempt from the client as the
 *    next step. That is the same care the `403` gets for the same reason — copy must not sell a
 *    retry that cannot work.
 *  - `403 flow_not_yours` is NOT retryable by reload: the row belongs to another attempt, so
 *    reloading the same URL is refused again (the bridge doc §"a DEAD row" states it). The only way
 *    forward is a new authorize request from the client, and saying "reload to retry" here would be
 *    a lie that costs the visitor another dead end.
 */
const STORE_FAULT: Copy = {
  title: "Connection not completed — try again",
  heading: "We couldn't finish setting up your connection",
  what:
    "Something on our side was temporarily unavailable, so your AI client's connection wasn't " +
    "set up. Nothing was approved, and no access was granted.",
  next:
    "Reload this page to try again. If it keeps happening, start the connection again from your " +
    "MCP client — that opens a fresh attempt rather than repeating this one.",
};

const FLOW_NOT_YOURS: Copy = {
  title: "Connection not completed — start again",
  // ⛔ Not "this attempt isn't yours": the commonest real cause is the visitor's OWN earlier
  // browser or a restarted client, and accusing them of something is both wrong and unhelpful.
  heading: "We couldn't continue this connection attempt",
  what:
    "This approval link belongs to a different browser, or a newer attempt has replaced it. " +
    "Nothing was approved, and no access was granted.",
  next:
    "Go back to your MCP client and start the connection again. Reloading this page will not help — " +
    "it leads back to the same place.",
};

const INVALID_REQUEST: Copy = {
  title: "Connection not completed — start again",
  heading: "This approval link is incomplete",
  what:
    "The link that opened this page is missing something the connection needs, so nothing was " +
    "approved, and no access was granted.",
  next:
    "Go back to your MCP client and start the connection again — that opens a fresh attempt with " +
    "a complete link.",
};

const TERMINAL: Copy = {
  title: "Sign-in not completed — start again",
  heading: "We couldn't confirm your sign-in",
  what:
    "The sign-in step did not finish with a signed-in session, so nothing was approved, and no " +
    "access was granted.",
  next:
    "Go back to your MCP client and start the connection again. Reloading this page will not help — " +
    "it stops in the same place.",
};

/** The machine reason this page can render. Every value is a compile-time constant. */
export type ConsentPageReason = ConsentRefusalReason | "invalid_request" | "terminal";

function pageCopy(reason: ConsentPageReason): Copy {
  if (reason === "flow_not_yours") return FLOW_NOT_YOURS;
  if (reason === "invalid_request") return INVALID_REQUEST;
  if (reason === "terminal") return TERMINAL;
  return STORE_FAULT;
}

/**
 * RFC 9110 §12.5.1 content negotiation, one question: does this request PREFER a browser page
 * (`text/html`) over the JSON representation (`application/json`)? The most specific matching media
 * range supplies each type's quality value (exact > type partial > full wildcard, media
 * parameters break ties), and only a STRICTLY higher positive quality for `text/html` selects the
 * page. Missing `Accept`, a full wildcard, a tie, and `application/json` all keep the existing JSON
 * response for API callers.
 */
interface MediaRange {
  type: string;
  subtype: string;
  q: number;
  params: number;
}

function splitHeader(value: string, delimiter: string): string[] {
  const parts: string[] = [];
  let current = "";
  let quoted = false;
  for (let i = 0; i < value.length; i++) {
    const ch = value[i];
    if (quoted) {
      current += ch;
      if (ch === "\\" && i + 1 < value.length) {
        current += value[++i];
      } else if (ch === '"') {
        quoted = false;
      }
      continue;
    }
    if (ch === '"') {
      quoted = true;
      current += ch;
    } else if (ch === delimiter) {
      parts.push(current);
      current = "";
    } else {
      current += ch;
    }
  }
  parts.push(current);
  return parts;
}

const TOKEN = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/;
const QVALUE = /^(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$/;

function parseMediaRange(raw: string): MediaRange | null {
  const parts = splitHeader(raw, ";");
  const media = (parts.shift() ?? "").trim();
  const slash = media.indexOf("/");
  if (slash <= 0 || slash !== media.lastIndexOf("/")) return null;
  const type = media.slice(0, slash).trim().toLowerCase();
  const subtype = media.slice(slash + 1).trim().toLowerCase();
  if (!TOKEN.test(type) || !TOKEN.test(subtype)) return null;
  if (type === "*" && subtype !== "*") return null;
  let q = 1;
  let params = 0;
  for (const part of parts) {
    const eq = part.indexOf("=");
    if (eq <= 0) continue;
    const name = part.slice(0, eq).trim().toLowerCase();
    const value = part.slice(eq + 1).trim();
    if (name === "q") {
      if (!QVALUE.test(value)) return null;
      q = Number(value);
    } else {
      params++;
    }
  }
  return { type, subtype, q, params };
}

function qualityFor(ranges: MediaRange[], type: string, subtype: string): number {
  let best: MediaRange | null = null;
  let bestTypeExact = -1;
  let bestSubtypeExact = -1;
  let bestParams = -1;
  for (const range of ranges) {
    if (range.type !== "*" && range.type !== type) continue;
    if (range.subtype !== "*" && range.subtype !== subtype) continue;
    const typeExact = range.type === "*" ? 0 : 1;
    const subtypeExact = range.subtype === "*" ? 0 : 1;
    const better =
      best === null ||
      typeExact > bestTypeExact ||
      (typeExact === bestTypeExact && subtypeExact > bestSubtypeExact) ||
      (typeExact === bestTypeExact && subtypeExact === bestSubtypeExact &&
        range.params > bestParams) ||
      (typeExact === bestTypeExact && subtypeExact === bestSubtypeExact &&
        range.params === bestParams && range.q > best.q);
    if (better) {
      best = range;
      bestTypeExact = typeExact;
      bestSubtypeExact = subtypeExact;
      bestParams = range.params;
    }
  }
  return best ? best.q : 0;
}

/** True only when the request's `Accept` strictly prefers `text/html` over `application/json`. */
export function acceptPrefersPage(request: Request): boolean {
  const accept = request.headers.get("Accept");
  if (accept === null) return false;
  const ranges = splitHeader(accept, ",")
    .map(parseMediaRange)
    .filter((range): range is MediaRange => range !== null);
  const pageQ = qualityFor(ranges, "text", "html");
  const dataQ = qualityFor(ranges, "application", "json");
  return pageQ > dataQ && pageQ > 0;
}

/**
 * One page builder for both refusal and negotiated faces. Status is the CALLER's (never this
 * module's): the route decides what it answers, this renders it, and a page builder that chose its
 * own status could disagree with the outcome it is describing.
 */
function consentPage(reason: ConsentPageReason, status: number): Response {
  const copy = pageCopy(reason);
  // No template interpolation anywhere: every value is a constant from the table above.
  const html =
    "<!DOCTYPE html>\n" +
    '<html lang="en">\n<head>\n<meta charset="utf-8">\n' +
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n' +
    '<meta name="robots" content="noindex">\n' +
    `<title>${copy.title}</title>\n` +
    "<style>\n" +
    ":root{color-scheme:light dark}" +
    "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;" +
    "font:16px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;" +
    "background:#fbfaf8;color:#1c1917;padding:2rem}" +
    "@media(prefers-color-scheme:dark){body{background:#111110;color:#f5f4f2}}" +
    "main{max-width:34rem}" +
    ".brand{font-weight:600;letter-spacing:.02em;opacity:.75;margin-bottom:1.5rem}" +
    "h1{font-size:1.4rem;line-height:1.3;margin:0 0 1rem}" +
    "p{margin:0 0 1rem}" +
    ".next{font-weight:500}" +
    "</style>\n</head>\n<body>\n<main>\n" +
    '<div class="brand">tortoise</div>\n' +
    `<h1>${copy.heading}</h1>\n` +
    `<p>${copy.what}</p>\n` +
    `<p class="next">${copy.next}</p>\n` +
    "</main>\n</body>\n</html>\n";
  const headers = new Headers({
    "Content-Type": "text/html; charset=utf-8",
    // The route's own no-store discipline: this page is never cacheable, and it describes a
    // request whose URL carried a per-attempt key.
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    // The machine-readable half. The token is the SAME reason the JSON body used to carry, so a
    // watcher that keyed on it keeps working; it is a header rather than a body because the body is
    // now prose for a person.
    "x-consent-refusal": reason,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": HSTS,
    "Content-Security-Policy": CONSENT_REFUSAL_CSP,
  });
  return new Response(html, { status, headers });
}

/** A refusal page: status preserved, machine reason in `x-consent-refusal`. */
export function consentRefusalPage(reason: ConsentRefusalReason, status: number): Response {
  return consentPage(reason, status);
}

/** The negotiated page for the two non-refusal arms (`400 invalid_request`, terminal `200`). */
export function consentNegotiatedPage(
  reason: "invalid_request" | "terminal",
  status: number,
): Response {
  return consentPage(reason, status);
}
