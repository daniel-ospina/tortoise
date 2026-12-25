/**
 * GET /api/consent/start — the consent bridge's entry and sign-in bounce (#3524 §9 step 3).
 *
 * WHY A ROUTE ON THE SESSION ORIGIN AT ALL
 * ---------------------------------------
 * The consent page lives on `api.*` and holds no credential (§1). The visitor may also not be
 * signed in at all — a COLD browser is the case the whole issue was reopened for. This route
 * is what turns "the connector sent a browser here" into either an identity assertion (a token
 * minted by `/api/consent/token`) or a sign-in hop that RETURNS to this same flow.
 *
 * WHAT IT GUARANTEES (spec §4)
 * ----------------------------
 *  - **The PKCE state is never lost.** Every parameter is carried through the sign-in hop in
 *    the return target, and the attempt is recorded server-side, so a return leg can rebuild
 *    the authorize URL exactly — including from a browser that came back with nothing but the
 *    URL it was sent to.
 *  - **The return target is a SAME-ORIGIN PATH** (`safeNext` resolves and compares origins),
 *    never a raw cross-origin `next=`. A raw one is an open redirect with a live session on
 *    the other end of it.
 *  - **The advance target is the AS's authorize URL, rebuilt from the VALIDATED params** —
 *    never this route. Advancing to the calling route re-enters it and 302s forever, which is
 *    `ERR_TOO_MANY_REDIRECTS`, and the loop guard cannot stop it because a usable session is
 *    checked before `attempted`. (That is not hypothetical: it is the third P1 that shipped
 *    from PR #8438 — #3524's closing comment records it.)
 *  - **One hop, then terminal.** If the sign-in leg already ran and still produced no session,
 *    a second hop can only bounce, so this answers a terminal 200 the page can act on
 *    (#3485/#3503) instead of looping. The carrier is `consent_retry=1` on the return target
 *    (`CONSENT_RETRY_PARAM`), deliberately NOT `stale=1`.
 *  - **A store fault is a 503, never a redirect** (property 3).
 *  - **Every REFUSAL is a PAGE, not a JSON blob** (#10865, #10865 arm B). All five refusal arms
 *    below answer `consentRefusalPage(...)`: the status is unchanged (`403` stays `403`, `503`
 *    stays `503`, which is what the deliberate 403 exemption is carried by), the machine reason
 *    moves to the `x-consent-refusal` header, and the body is prose a visitor can act on. The
 *    reader of this file should NOT "restore" the `json(...)` bodies — they are the defect those
 *    issues were filed for.
 *    The `400 invalid_request` at the top and the terminal `200` flow state are NOT refusals, and
 *    under #10865's owner decision (Option A) they are CONTENT-NEGOTIATED: when the request's
 *    `Accept` prefers `text/html`, they answer `consentNegotiatedPage(...)` with the same status,
 *    the machine reason in `x-consent-refusal`, no echoed request bytes, and the no-outbound CSP;
 *    otherwise (an API caller sending `Accept: application/json`, no `Accept`, or any non-HTML
 *    preference) they preserve the exact JSON body and status byte-for-byte. A browser can reach
 *    either arm — this route is NAVIGATION-only (`src/authBounce.js` admits it to
 *    `APP_RETURN_ROUTES`, and nothing fetches it), and `state` over the 512-char bound below is
 *    refused with the `400` because the AS does not bound `state` at all (`tortoise/oauth.py`
 *    validates its presence, never its length). The JSON bodies stay for API callers and must not
 *    be removed unconditionally.
 *
 * RE-VALIDATION IS NOT SKIPPED ON THE RETURN LEG, even though the params arrive from our own
 * redirect: they arrive from a BROWSER, so they are untrusted input every time. `validate()`
 * is the same function on both legs.
 */
import {
  type Env,
  SESSION_COOKIE,
  json,
  readCookie,
  redirect,
  safeNext,
} from "../../_shared/auth/session";
import { appOrigin } from "../../_shared/auth/csrf";
import { getAccessTokenForSession } from "../../_shared/auth/token";
import {
  CONSENT_RETRY_PARAM,
  type SessionOutcome,
  decideConsentAdvance,
} from "../../_shared/auth/consent-flow";
import {
  ATTEMPT_KEY_PARAM,
  mintedAttemptKey,
  recordConsentAttempt,
  redirectUriProblem,
  verifyAttemptKey,
} from "../../_shared/auth/consent-bridge";
import {
  acceptPrefersPage,
  consentNegotiatedPage,
  consentRefusalPage,
} from "../../_shared/auth/consent-refusal";

/** The authorize params this route accepts. `response_type` is implied (`code`). */
export interface ValidatedParams {
  client_id: string;
  redirect_uri: string;
  code_challenge: string;
  state: string;
  scope: string | null;
  resource: string | null;
}

const BASE64URL = /^[A-Za-z0-9_-]+$/;

/**
 * Validate the authorize params the way the AS will, so a request this route advances is not
 * one the AS then refuses. It is deliberately STRICTER than RFC-shaped acceptance in one
 * place: PKCE is REQUIRED (`code_challenge` with `code_challenge_method=S256`), because a
 * public client without PKCE is an authorization-code interception waiting to happen and this
 * bridge exists to hand an identity assertion to exactly that flow.
 *
 * Returns the params or a human-readable reason — never a partially-validated object.
 */
export function validate(params: URLSearchParams): ValidatedParams | string {
  const client_id = (params.get("client_id") ?? "").trim();
  if (!client_id) return "client_id is required";

  // ⛔ VALIDATE A TRIMMED COPY, FORWARD THE RAW VALUE. The AS matches the presented
  // `redirect_uri` against the registered one BYTE-EXACTLY for every non-loopback redirect
  // (`oauth.py::_redirect_uri_matches`, exact-string arm), and `_valid_redirect_uri` accepts a
  // registered value that carries whitespace. So forwarding a trimmed value turns an ACCEPTED
  // registration into `400 redirect_uri is not registered for this client` at the AS — the same
  // "registered-and-navigable redirect dies" class, moved one hop later and out of reach of the
  // predicate comparison. The raw value is what is recorded, bound into the token and sent on.
  const rawRedirectUri = params.get("redirect_uri") ?? "";
  if (!rawRedirectUri.trim()) return "redirect_uri is required";
  // Delegated to the MIRROR of the AS's own predicate (consent-bridge.ts::redirectUriProblem).
  // A local approximation of it refused `cursor://` (the beta's only native-scheme harness) and
  // every IPv6 loopback (WHATWG keeps the brackets, so `=== "::1"` was dead code), which killed a
  // flow AFTER the visitor had consented — the same silent failure as the reverse direction, and
  // the cross-half table test pins the two apart from drifting again. It trims ASCII spaces
  // itself, exactly as `urlsplit` does.
  const redirectProblem = redirectUriProblem(rawRedirectUri);
  if (redirectProblem) return redirectProblem;
  const redirect_uri = rawRedirectUri;

  const code_challenge = (params.get("code_challenge") ?? "").trim();
  // RFC 7636 §4.2: base64url of a 32-byte SHA-256 digest = 43 chars; the spec allows 43..128.
  if (!BASE64URL.test(code_challenge) || code_challenge.length < 43 || code_challenge.length > 128) {
    return "code_challenge must be a base64url S256 challenge (43-128 chars)";
  }
  const method = (params.get("code_challenge_method") ?? "S256").trim().toUpperCase();
  if (method !== "S256") return "code_challenge_method must be S256";

  // `state` is OPAQUE and is echoed back to the client, which compares it byte-for-byte; a
  // validator that only needed a non-empty check must not normalise it. Trimming it here made a
  // client whose `state` carries padding abandon the callback as a CSRF mismatch AFTER the visitor
  // consented — the same class `redirect_uri` above is forwarded raw for.
  const state = params.get("state") ?? "";
  if (!state.trim()) return "state is required";
  if (state.length > 512) return "state is too long";

  const scope = (params.get("scope") ?? "").trim() || null;
  const resource = (params.get("resource") ?? "").trim() || null;
  return { client_id, redirect_uri, code_challenge, state, scope, resource };
}

/** The AS origin's default. Mirrors `token.ts::consentAsOrigin`, one knob, one fallback. */
const DEFAULT_AS_ORIGIN = "https://api.premiselabs.co";

/**
 * The AS origin, PARSED and validated — or `null` when the binding is unusable.
 *
 * ⛔ This is not defensive padding, it is the difference between a typed refusal and an untyped 500.
 * `authorizeUrl` below calls `new URL("/oauth/authorize", asOrigin)`, and the URL constructor THROWS
 * a `TypeError` when the base does not parse (WHATWG URL §6.1, "If parsedURL is failure, then throw
 * a TypeError"; measured: `new URL("/oauth/authorize", "api.premiselabs.co")` → `TypeError: Invalid
 * URL`). A scheme-less value is the natural operator slip for a binding this project tells operators
 * to set PER DEPLOYMENT (`config/required-bindings.yml`), and unwrapped it escapes `onRequestGet` as
 * an untyped 500 on every request to the public consent entry, with nothing in the response — or in
 * the logs — naming the cause. That is the same class this file's contract already refuses for the
 * store (property 3: a store fault is a typed 503, never a redirect), and the sibling mint route
 * survives the same bad value already — `token.ts::originVerdict` parses it inside a try/catch
 * and, since #10283's review, answers the SAME typed `503 as_origin_misconfigured` with the same
 * log line, so one binding has one treatment across the two routes.
 *
 * A non-http(s) scheme is refused for the same reason one step along: `new URL("/x", "javascript:…")`
 * does NOT throw — it resolves a URL of an opaque scheme, which this route would then happily send a
 * browser to. Only an absolute `http:`/`https:` origin is an AS.
 */
export function parseAsOrigin(raw: string | undefined): string | null {
  try {
    const url = new URL(raw ?? DEFAULT_AS_ORIGIN);
    if (url.protocol !== "https:" && url.protocol !== "http:") return null;
    return url.origin;
  } catch {
    return null;
  }
}

/** The AS authorize URL, rebuilt from the VALIDATED params (never the raw request string). */
export function authorizeUrl(
  asOrigin: string,
  v: ValidatedParams,
  attemptKey: string | null = null,
): string {
  const url = new URL("/oauth/authorize", asOrigin);
  url.searchParams.set("response_type", "code");
  url.searchParams.set("client_id", v.client_id);
  url.searchParams.set("redirect_uri", v.redirect_uri);
  url.searchParams.set("code_challenge", v.code_challenge);
  url.searchParams.set("code_challenge_method", "S256");
  url.searchParams.set("state", v.state);
  if (v.scope) url.searchParams.set("scope", v.scope);
  if (v.resource) url.searchParams.set("resource", v.resource);
  // ⛔ THE KEY MUST REACH THE PAGE THAT CALLS THE MINT, or the whole hop is dead on arrival: the
  // consent page is on the AS origin and it is §2.3's only documented mint caller, so a key that
  // travelled only in the app-origin return target would make EVERY mint answer
  // `403 no_authorize_attempt` — the visitor approves and the flow dies after consent, the exact
  // class this key exists to remove. Carriage here is a recorded DECISION, not an oversight: §2.3
  // forbids a second COOKIE (identity must reconcile by the token), and a URL parameter is not a
  // cookie. The cost is stated in §4: the key transits the AS page URL (and therefore its logs and
  // the browser's history) for the ≤15-minute attempt window, which is why it is per-attempt,
  // single-row, and useless without the row.
  if (attemptKey !== null) url.searchParams.set(ATTEMPT_KEY_PARAM, attemptKey);
  return url.toString();
}

export const onRequestGet: PagesFunction<Env> = async ({ request, env }) => {
  const url = new URL(request.url);
  const params = new URLSearchParams(url.search);
  const validated = validate(params);
  if (typeof validated === "string") {
    // Caller error, not a refusal — content-negotiated per #10865 Option A: browser page when
    // `Accept` prefers text/html, exact JSON body for API/non-HTML callers.
    if (acceptPrefersPage(request)) {
      return consentNegotiatedPage("invalid_request", 400);
    }
    return json({ error: "invalid_request", message: validated }, { status: 400 });
  }

  // Resolved ONCE, and refused BEFORE any store access: a misconfigured origin is deployment-wide,
  // so there is nothing a per-request attempt row could add — and writing one from a deployment
  // that cannot hand out an authorize URL is a row nobody can ever use.
  const asOrigin = parseAsOrigin(env.CONSENT_AS_ORIGIN);
  if (asOrigin === null) {
    // Fail closed, typed, and NAMED. The caller is a browser that can only render a refusal, so the
    // log line is the one place the operator can learn WHICH binding is wrong — the same reasoning
    // as the store-fault log below, and the reason this must not be a bare 500.
    console.error("CONSENT_AS_ORIGIN is not an absolute http(s) origin", env.CONSENT_AS_ORIGIN);
    // A console.error line names the binding; the VISITOR gets a page (#10865). Before this, the
    // public consent entry answered a browser with `{"error":"unavailable",…}` on a blank page.
    return consentRefusalPage("as_origin_misconfigured", 503);
  }
  const attempted = params.get(CONSENT_RETRY_PARAM) === "1";

  // ── the session: `__Host-session`, and the SAME 401/503 split as everywhere else ────
  let outcome: SessionOutcome = "none";
  let userId: string | null = null;
  const handle = readCookie(request, SESSION_COOKIE);
  if (handle) {
    if (!env.SESSIONS) {
      outcome = "unavailable";
    } else {
      const token = await getAccessTokenForSession(env, handle);
      if (token.ok) {
        // The OWNER is recorded from the session row, never from the request (see the mint
        // route: it is what lets a mint refuse a flow another identity began).
        //
        // Wrapped, because this file's contract is that a STORE fault is a 503 and never a
        // redirect (property 3): an unwrapped D1 throw here escapes `onRequestGet` as an
        // untyped 500, which the page cannot tell apart from a bug in itself. `unavailable`
        // is also the right outcome rather than `none` — an unreadable store says nothing
        // about whether the visitor is signed in, and calling that "no session" would bounce
        // a signed-in user to a sign-in page over an infrastructure blip.
        try {
          const row = await env.SESSIONS.prepare(
            "SELECT user_id,expires_at FROM sessions WHERE handle = ?1 AND revoked = 0",
          )
            .bind(handle)
            .first<{ user_id: string; expires_at: number }>();
          if (row && row.expires_at > Date.now()) {
            outcome = "usable";
            userId = row.user_id;
          } else {
            outcome = "none";
          }
        } catch {
          outcome = "unavailable";
        }
      } else {
        outcome = token.reason === "no_session" ? "none" : "unavailable";
      }
    }
  }

  // ── the attempt: recorded on BOTH legs, and BOUND TO THIS BROWSER (#10208) ──────────
  // On the way in it is an attempt with no owner yet (the visitor may sign in next). On the
  // way back it re-records the SAME row (`state` is the key) with the resolved owner. Doing it
  // on the return leg is what makes "the request is gone" recoverable rather than fatal: the
  // URL the browser came back with IS enough to re-establish the flow, PKCE challenge included.
  //
  // ⛔ The owner is only filled by the browser holding this attempt's key, and the key travels in
  // the RETURN TARGET — not a cookie: §2.3 reconciles the two origins by the token, never by a
  // second cookie. Without it, an ownerless cold-browser row was claimable by any signed-in
  // identity that named the `state`: it became the "first known owner", the legitimate visitor's
  // return leg could no longer fill the row, and the intruder could mint for it.
  //
  // ⛔ AND THE KEY IS ADOPTED ONLY IF THE AS MINTED IT (#10794). This route is NAVIGABLE — it is the
  // one API path `/auth`'s return allowlist admits — so before this it adopted whatever it was
  // handed, and a caller could choose the key of a flow it did not create, which is exactly the
  // value the row's insert-only hash exists to protect. RFC 9126 §2 makes the flow reference the
  // SERVER's to choose ("must not be client-chosen") and RFC 9700 asks for detection of REUSED
  // values rather than well-formed ones, so the gate is a MAC and not a shape check: a perfectly
  // well-formed 43-character CHOSEN key verifies nowhere.
  //
  // An unverifiable key is ABSENT, never fatal — the entry leg must still work for a caller that
  // holds nothing, for a value minted by a sibling deployment whose key set this one lacks, and for
  // a legacy `v1` key (whose MAC covered only the random part, #10865). The replacement is SIGNED
  // (`mintedAttemptKey`), because an unsigned one would be refused by this very check on the next
  // leg of the same flow — the #10487 dead end, rebuilt.
  const flow = {
    state: validated.state,
    client_id: validated.client_id,
    redirect_uri: validated.redirect_uri,
  };
  const presentedKey = url.searchParams.get(ATTEMPT_KEY_PARAM) ?? "";
  const verifiedPresented = await verifyAttemptKey(env, presentedKey, flow);
  const attemptKey = verifiedPresented === null
    ? await mintedAttemptKey(env, flow)
    : presentedKey;
  let ownsFlow = false;
  if (env.SESSIONS) {
    try {
      const recorded = await recordConsentAttempt(
        env.SESSIONS,
        {
          state: validated.state,
          client_id: validated.client_id,
          redirect_uri: validated.redirect_uri,
          code_challenge: validated.code_challenge,
          scope: validated.scope,
          resource: validated.resource,
          user_id: userId,
        },
        attemptKey,
      );
      ownsFlow = recorded.owns_flow;
    } catch (e) {
      // A store fault must not become a sign-out, and must not silently drop the flow. It must also
      // not be SILENT: `ensureColumn` deliberately propagates a genuine DDL failure (only
      // duplicate-column is swallowed), and a failed `ALTER TABLE` is not a transient blip — no
      // retry or restart fixes it — so without this log line a half-evolved schema leaves the
      // consent arm dark with every route answering the same 503 and nothing anywhere to act on.
      console.error("consent attempt write failed", e);
      // ⛔ A store fault is still a TYPED 503 and still never a redirect (property 3) — only its
      // BODY changed, from JSON to the page a person can act on (#10865). The machine reason is not
      // lost: it is the `x-consent-refusal` response header.
      return consentRefusalPage("consent_store_unavailable", 503);
    }
  } else {
    return consentRefusalPage("session_store_unavailable", 503);
  }

  // ⛔ This route DOES tell a caller whether a `state` exists: a signed-in visitor who does not hold
  // the attempt's key is refused here, before consent, rather than advanced into a flow it cannot
  // mint for (which would die AFTER the visitor approved). That is a deliberate, recorded EXEMPTION
  // from §2.3's no-oracle rule, which is scoped to the MINT: refusing before consent is the right
  // behaviour, and `state` is client-chosen and already in the visitor's own URL.
  if (!ownsFlow && userId !== null) {
    // ⛔ STILL 403, still before consent, still a refusal — the exemption from §2.3's no-oracle rule
    // is carried by this status, and a page that answered 200 would retire it. Only the BODY is a
    // page now instead of `{"error":"no_authorize_attempt",…}` (#10865 arm B).
    return consentRefusalPage("flow_not_yours", 403);
  }

  // ── the decision (property 4) ───────────────────────────────────────────────────────
  // The authorize URL carries the attempt key (see `authorizeUrl`): the AS page is the mint's only
  // caller, so without it the page could never present one. `auth_url` returns to THIS route,
  // carrying `consent_retry=1` as the loop guard's carrier. `safeNext` is what keeps it a
  // same-origin path rather than an open redirect.
  const authorizeUrlBuilt = authorizeUrl(asOrigin, validated, ownsFlow ? attemptKey : null);
  const selfParams = new URLSearchParams(url.search);
  selfParams.set(CONSENT_RETRY_PARAM, "1");
  // The key MUST ride back: it is the only proof that the browser returning from sign-in is the
  // one that started the flow. Set only when it IS this attempt's key — a key the request merely
  // guessed must never be propagated into a URL this route hands out.
  if (ownsFlow) selfParams.set(ATTEMPT_KEY_PARAM, attemptKey);
  else selfParams.delete(ATTEMPT_KEY_PARAM);
  const selfPath = `${url.pathname}?${selfParams.toString()}`;
  const returnPath = safeNext(selfPath, appOrigin(env)) ?? "/welcome";
  const authUrl = new URL("/auth", appOrigin(env));
  authUrl.searchParams.set("next", returnPath);

  const decision = decideConsentAdvance({
    session: outcome,
    authorize_url: authorizeUrlBuilt,
    auth_url: authUrl.toString(),
    attempted,
  });

  if (decision.action === "unavailable") {
    // NEVER a redirect: answering one on a store blip is what made an infrastructure fault
    // look like a sign-out (#3485).
    return consentRefusalPage("session_store_unavailable", 503);
  }
  if (decision.action === "terminal") {
    // The `200 terminal` is a DECIDED flow state, not a refusal. Under #10865's owner decision
    // (Option A) it is CONTENT-NEGOTIATED: a browser that prefers text/html gets the shared safe
    // retry page with the status preserved at 200 and the machine reason in `x-consent-refusal`;
    // every other caller (Accept: application/json, no Accept, non-HTML) keeps the exact
    // `{action, reason}` JSON contract unchanged.
    if (acceptPrefersPage(request)) {
      return consentNegotiatedPage("terminal", 200);
    }
    return json({ action: "terminal", reason: decision.reason }, { status: 200 });
  }
  // `advance` and `sign_in` are both navigations, and both are 302s to a rebuilt target.
  return redirect(decision.to);
};
