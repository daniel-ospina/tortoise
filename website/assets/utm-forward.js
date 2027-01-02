// Cookie-less UTM forwarding from premiselabs.co onto outbound auth links (#18056).
//
// `premiselabs.co` -> `app.premiselabs.co/auth` is a cross-subdomain navigation
// under `Referrer-Policy: no-referrer` (#736 / #17704), so the landing URL's
// acquisition parameters are the ONLY thing that can carry first-touch
// attribution into signup (#17903 captures them server-side once the visitor
// reaches /auth). This script copies the five allowlisted UTM keys from the
// current page URL onto outbound links to the auth surface.
//
// Cookie-less, storage-less, network-free by design: #528 / #736 / #17704
// forbid cookies and browser storage before consent, so the parameters ride
// the URL only and this file never touches document.cookie, localStorage or
// sessionStorage.
//
// The allowlist, the 256-char bound and the value vocabulary are the
// client-side twin of `website/apps/dashboard/functions/_shared/auth/utm.ts`,
// `website/apps/dashboard/public/signup.html` and `tortoise/acquisition.py`
// (#17903) — keep all four in lockstep; an unknown key or a value outside that
// vocabulary is dropped (fail-closed).
//
// Precedence: an incoming acquisition UTM wins over any `utm_*` an outbound
// link already carries (a hardcoded CTA default). Non-UTM parameters — e.g.
// the CTA placement marker `ref=ptr_blog_cta_top` — pass through untouched,
// and a page with no incoming allowlisted UTM leaves every link alone.
(function () {
  "use strict";

  var UTM_KEYS = [
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
  ];
  var UTM_VALUE_MAX = 256;
  // Same vocabulary as the `/^[A-Za-z0-9._~+\-:=% ]+$/` twins in utm.ts and
  // signup.html, spelled as a reject-set so this file carries no `$` (the
  // product pages' price-fragment gate reads every same-origin script and
  // would read a `$` anchor as an assembled price).
  var UTM_VALUE_BAD_RE = /[^A-Za-z0-9._~+\-:=% ]/;
  var APP_HOST = "app.premiselabs.co";
  // Compare the full HTTPS origin, not the hostname: `http://app...` and a
  // non-default port are different origins and must not receive attribution.
  var APP_ORIGIN = "https://" + APP_HOST;

  /** `{utm_source: "x", ...}` for the allowlisted keys on `search`. */
  function sanitizeUtm(search) {
    var out = {};
    var params;
    try {
      params = new URLSearchParams(search || "");
    } catch (e) {
      return out;
    }
    for (var i = 0; i < UTM_KEYS.length; i++) {
      var key = UTM_KEYS[i];
      var raw = params.get(key);
      if (typeof raw !== "string") continue;
      var value = raw.trim();
      if (!value) continue;
      if (value.length > UTM_VALUE_MAX) value = value.slice(0, UTM_VALUE_MAX);
      if (UTM_VALUE_BAD_RE.test(value)) continue;
      out[key] = value;
    }
    return out;
  }

  function hasAny(utm) {
    for (var i = 0; i < UTM_KEYS.length; i++) {
      if (typeof utm[UTM_KEYS[i]] === "string") return true;
    }
    return false;
  }

  function isAuthPath(pathname) {
    return pathname === "/auth" || pathname.indexOf("/auth/") === 0;
  }

  /** Same-origin `/auth` (middleware 301s it to the app host, query intact)
   *  or the app origin's `/auth` subtree. Everything else is left alone. */
  function isAuthUrl(url, pageOrigin) {
    if (isAuthPath(url.pathname) === false) return false;
    if (url.origin === APP_ORIGIN) return true;
    return url.origin === pageOrigin;
  }

  /**
   * The decorated href for `href`, or `null` when nothing changes.
   * `baseHref` is the page URL; `utm` is the sanitized incoming set.
   */
  function decorateUrl(href, baseHref, utm, pageOrigin) {
    if (!hasAny(utm)) return null;
    var url;
    try {
      url = new URL(href, baseHref);
    } catch (e) {
      return null;
    }
    var origin = pageOrigin || new URL(baseHref).origin;
    if (!isAuthUrl(url, origin)) return null;
    var changed = false;
    for (var i = 0; i < UTM_KEYS.length; i++) {
      var key = UTM_KEYS[i];
      var value = utm[key];
      if (typeof value !== "string") continue;
      if (url.searchParams.get(key) === value) continue;
      url.searchParams.set(key, value);
      changed = true;
    }
    if (!changed) return null;
    // Root-relative links stay root-relative so the markup reads the same.
    if (origin && url.origin === origin && href.charAt(0) === "/") {
      return url.pathname + url.search + url.hash;
    }
    return url.toString();
  }

  var pageLocation = window.location;
  var incoming = sanitizeUtm(pageLocation.search);
  var active = hasAny(incoming);

  function decorateAnchor(anchor) {
    if (!active || !anchor || typeof anchor.getAttribute !== "function") return;
    var href = anchor.getAttribute("href");
    if (!href) return;
    var next = decorateUrl(href, pageLocation.href, incoming, pageLocation.origin);
    if (next && next !== href) anchor.setAttribute("href", next);
  }

  function anchorFromEvent(ev) {
    var node = ev && ev.target;
    while (node && node.nodeType !== 1) node = node.parentNode;
    while (node) {
      if (node.tagName && node.tagName.toUpperCase() === "A") return node;
      node = node.parentNode;
    }
    return null;
  }

  function decorateAll() {
    if (!active || typeof document.querySelectorAll !== "function") return;
    var anchors = document.querySelectorAll("a[href]");
    for (var i = 0; i < anchors.length; i++) decorateAnchor(anchors[i]);
  }

  function onInteract(ev) {
    decorateAnchor(anchorFromEvent(ev));
  }

  // Exposed for the unit tests and for page scripts that want the same rule.
  window.TortoiseUtmForward = {
    UTM_KEYS: UTM_KEYS,
    UTM_VALUE_MAX: UTM_VALUE_MAX,
    APP_HOST: APP_HOST,
    sanitizeUtm: sanitizeUtm,
    decorateUrl: decorateUrl,
    isAuthUrl: isAuthUrl,
    decorateAnchor: decorateAnchor,
  };

  if (!active) return;

  if (typeof document.addEventListener === "function") {
    // Capture phase: the link is decorated before any page handler can read or
    // navigate it, and links rendered AFTER load (pricing cards) are covered.
    document.addEventListener("click", onInteract, true);
    document.addEventListener("mousedown", onInteract, true);
    document.addEventListener("contextmenu", onInteract, true);
  }

  if (document.readyState === "loading" && typeof document.addEventListener === "function") {
    document.addEventListener("DOMContentLoaded", decorateAll);
  } else {
    decorateAll();
  }
})();
