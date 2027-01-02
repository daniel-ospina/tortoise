/**
 * GET /welcome — the post-auth landing, decided entirely on the server.
 *
 * WHY THE SERVER DECIDES
 * ----------------------
 * `welcome.html` used to decide this in the browser, via a hard gate that called
 * `readValidSession()`. That resolves the legacy parent-domain
 * `sb-tortoise-auth-token` cookie — after first copying a valid legacy localStorage
 * session into it — while a BFF login writes only the HttpOnly `__Host-session`. So
 * the gate's answer came from the legacy credential rather than from the session
 * sign-in had just established, and wherever that legacy read resolved nothing the
 * visitor was sent to /auth: the #3485 loop, reproduced by construction. Removing the
 * bridge and the gate together is what fixed it.
 *
 * The BFF session cookie is HttpOnly. The server is the only thing that can
 * legitimately answer "is this visitor signed in?" — so the answer is a status
 * code here, and the page no longer participates in the decision at all.
 *
 * This endpoint therefore NO LONGER serves the page to an anonymous visitor.
 * It redirects. See the note on `redirect_uri` below for why that is safe.
 *
 * DECISIONS
 *   signed in                   -> 302 APP_ORIGIN[/?claim=1]   (straight to the app)
 *   no cookie / dead session    -> 302 /auth?next=…&stale=1    (genuinely signed out)
 *   ?reset=1 + signed in        -> serve the reset panel asset (the ONE rendered case)
 *   store unreachable           -> 503, terminal, NEVER a redirect
 *
 * The 503 case matters most: redirecting to /auth because the database blipped is
 * exactly how a transient fault becomes a login loop.
 */
import {
  type Env,
  SESSION_COOKIE,
  clearCookie,
  getSession,
  json,
  readCookie,
  redirect,
  safeNext,
} from "./_shared/auth/session";
import { appOrigin } from "./_shared/auth/csrf";
import { RELAXED_CSP } from "./_shared/security-headers";

/** One CSP stamp for every response this Function renders or serves. */
function welcomeHeaders(initial?: HeadersInit): Headers {
  const headers = new Headers(initial);
  headers.set("Content-Security-Policy", RELAXED_CSP);
  headers.set("Cache-Control", "no-store");
  return headers;
}

/** Serve welcome.html (the #3501 reset panel). */
async function serveWelcomePage(env: Env, url: URL): Promise<Response> {
  if (!env.ASSETS) return json({ error: "assets unavailable" }, { status: 503 });
  const page = await env.ASSETS.fetch(new URL("/welcome.html", url.origin).toString());
  return new Response(page.body, {
    status: page.status,
    headers: welcomeHeaders(page.headers),
  });
}

/** Escape a server-validated same-origin path for an inline JS string literal. */
function jsString(value: string): string {
  return JSON.stringify(value)
    .replace(/</g, "\\u003c")
    .replace(/\u2028/g, "\\u2028")
    .replace(/\u2029/g, "\\u2029");
}

/**
 * #17903 post-OAuth landing. Rendered only for a signed-in visitor whose
 * OAuth flow asked for the conversion hop (welcome.html must not navigate —
 * pinned by test_signup_form_safety). Consumes the one-time server marker,
 * queues the consent-gated X signup conversion (GTM loads only on consent,
 * #736), then forwards to the server-validated target.
 */
function oauthConversionPage(target: string): string {
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Signing you in — Tortoise</title>
<meta name="robots" content="noindex,nofollow">
<link rel="icon" href="/favicon.ico?v=62885cadb6d1" sizes="32x32 48x48">
<link rel="icon" type="image/png" href="/favicon.png?v=49f77b817262" sizes="256x256">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=d528e4e4021a">
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#060b14; color:#cbd5e1; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
  .card { text-align:center; padding:2rem; }
  .brand { font-family:Georgia,serif; font-size:1.3rem; margin-bottom:1rem; }
  .brand span { color:#06b6d4; }
</style>
</head>
<body>
<main class="card">
  <div class="brand">tortoise<span>·</span></div>
  <p>Finishing sign-in…</p>
</main>
<script src="/consent.js" defer></script>
<script>
(function () {
  var target = ${jsString(target)};
  var redirected = false;
  var conversionPushed = false;
  function finish() {
    if (redirected) return;
    redirected = true;
    window.location.replace(target);
  }
  function pixelReady() {
    // The consent-gated GTM container (consent.js) loads gtm.js async, which
    // loads the X pixel (uwt.js); uwt.js installs twq.exe. Navigating before
    // that aborts the pending beacon, so wait for it — bounded, so a blocked
    // or absent tag can never strand the sign-in.
    try {
      return !!(window.twq && typeof window.twq.exe === "function");
    } catch (e) { return false; }
  }
  function navigateAfterBeacon() {
    var deadline = Date.now() + 2500;
    function poll() {
      if (pixelReady() || Date.now() >= deadline) { finish(); return; }
      setTimeout(poll, 100);
    }
    poll();
  }
  function boot() {
    // Never strand the sign-in on a stalled telemetry request. This guard is
    // cleared once both telemetry fetches settle so the consented beacon wait
    // below gets its own bounded window instead of being capped here.
    var fetchGuard = setTimeout(finish, 2000);
    var conversionDone = fetch("/api/v1/onboarding/x-conversion", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: "{}",
    })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          return { ok: res.ok, data: data };
        });
      })
      .then(function (r) {
        if (r.ok && r.data && r.data.fired && r.data.conversion_id) {
          try {
            window.dataLayer = window.dataLayer || [];
            window.dataLayer.push({
              event: "x_signup",
              email: r.data.email || "",
              conversion_id: r.data.conversion_id,
            });
            conversionPushed = true;
          } catch (e) { /* dataLayer push is best-effort */ }
        }
      })
      .catch(function () { /* never strand the sign-in on telemetry */ });
    // #18055: backstop the OAuth callback's best-effort receipt claim in case
    // its Cloudflare waitUntil request was dropped or refused. The claim is
    // idempotent (single-use DELETE; a second call emits no event).
    var claimDone = fetch("/api/v1/onboarding/oauth-signup", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: "{}",
    })
      .then(function (res) {
        if (res && typeof res.ok === "boolean" && !res.ok) {
          try {
            console.warn(JSON.stringify({
              event: "oauth_signup_telemetry",
              outcome: "landing_claim_failed",
              reason: "http_status",
              status: res.status,
            }));
          } catch (warnErr) { /* logging is best-effort */ }
        }
      })
      .catch(function (e) {
        try {
          console.warn(JSON.stringify({
            event: "oauth_signup_telemetry",
            outcome: "landing_claim_failed",
            reason: (e && e.name) ? String(e.name) : "network_error",
          }));
        } catch (warnErr) { /* logging is best-effort */ }
      });
    Promise.all([conversionDone, claimDone]).then(function () {
      clearTimeout(fetchGuard);
      var granted = false;
      try {
        granted = (typeof window.consentState === "function") &&
          window.consentState() === "granted";
      } catch (e) { granted = false; }
      if (granted && conversionPushed) navigateAfterBeacon();
      else finish();
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
</script>
</body>
</html>`;
}

function oauthConversionResponse(target: string): Response {
  return new Response(oauthConversionPage(target), {
    status: 200,
    headers: welcomeHeaders({ "Content-Type": "text/html; charset=utf-8" }),
  });
}

export const onRequestGet: PagesFunction<Env> = async ({ request, env }) => {
  const url = new URL(request.url);
  const handle = readCookie(request, SESSION_COOKIE);

  // ── Genuinely signed out ────────────────────────────────────────────────
  if (!handle) {
    // 302, not a rendered page: /welcome is a post-AUTH landing, so an
    // anonymous visitor belongs at the sign-in screen. This is deterministic
    // server-side routing, so it cannot loop the way the client gate did — the
    // client gate bounced a browser that held no legacy session, because it could
    // not see the BFF session.
    return redirect(
      `/auth?next=${encodeURIComponent(url.pathname + url.search)}&stale=1`,
    );
  }

  if (!env.SESSIONS) return json({ error: "session_store_unavailable" }, { status: 503 });

  let row;
  try {
    row = await getSession(env.SESSIONS, handle);
  } catch {
    // Terminal 503. The browser must NOT be told it is signed out.
    return json({ error: "session_store_unavailable" }, { status: 503 });
  }

  if (!row || row.expires_at <= Date.now()) {
    return redirect(
      `/auth?next=${encodeURIComponent(url.pathname + url.search)}&stale=1`,
      [clearCookie(SESSION_COOKIE)],
    );
  }

  // ── Signed in ───────────────────────────────────────────────────────────

  // Recovery landing: the reset panel is the only case that renders. It is a
  // form; it posts to /auth/update-password, which is where the write happens.
  if (url.searchParams.get("reset") !== null) {
    // Fetch the ASSET BY NAME, never by re-requesting this URL.
    //
    // `ASSETS.fetch` runs the static-asset router, and that layer DOES apply
    // `_redirects` (unlike inbound routing, where a matching Function wins).
    // The app project USED to carry `/welcome / 200` — a rewrite for the
    // in-app first-run wizard (#1287, #1566) — and re-requesting
    // `/welcome?reset=1` then answered with the SPA document, so the recovery
    // landing rendered the dashboard shell with no panel in it.
    //
    // The protection is that the rule is GONE and this Function owns
    // `/welcome` — NOT that the file is named here. Measured: with the rewrite
    // present, `ASSETS.fetch("/welcome.html")` still resolved to the rewrite
    // target, because Pages 308-normalizes a `.html` URL back to `/welcome`
    // and the rewrite then applies. Naming the file is defence in depth (it
    // states the intent, "serve welcome.html", instead of depending on the
    // router resolving the path) and it cannot be relied on alone.
    // The panel is `welcome.html` — a pre-#3501 page (inline scripts + the
    // consent loader), so it takes the relaxed policy. Stamped explicitly:
    // the ASSETS response is returned through THIS Function, and `_headers`
    // does not apply to Function responses (#3525).
    return serveWelcomePage(env, url);
  }

  // #17903: OAuth sign-ins land here first so the one-time X signup
  // conversion can fire on a page that loads the consent-gated GTM container
  // (the signed-in SPA never loads consent.js, #7633). The page consumes the
  // server-side marker once and forwards to the validated `next` target.
  if (url.searchParams.get("oauth") === "1") {
    const rawNext = url.searchParams.get("next");
    const safe = rawNext ? safeNext(rawNext, url.origin) : null;
    if (rawNext && safe === null) {
      return redirect(appOrigin(env));
    }
    const target = safe ? `${appOrigin(env)}${safe}` : appOrigin(env);
    return oauthConversionResponse(target);
  }

  // Otherwise: straight to the app. A claim in flight (the `tt_claim_pending`
  // marker cookie the dashboard's claim card sets) routes to the claim card.
  // This used to be client-side; the server can read the same cookie, so the
  // routing no longer depends on JavaScript running before the redirect.
  const claimInFlight = /(?:^|;\s*)tt_claim_pending=/.test(request.headers.get("Cookie") ?? "");
  return redirect(claimInFlight ? `${appOrigin(env)}/?claim=1` : appOrigin(env));
};
