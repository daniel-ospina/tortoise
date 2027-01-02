// Blog client JS — issue #1799.
// Wires share-bar events (copy-link, native share on mobile) + consent-gated
// PostHog events (share_click, article_read). The consent.js + PostHog
// snippet are statically included in the SSR head (#1794) — consent.js owns
// PostHog init (opted-out by default; opt-in on granted). This file does NOT
// add a second snippet; it only fires events when window.posthog exists
// (it always does; SDK-level gating decides whether events flow).
//
// Included on article pages via <script src="/blog/blog.js" defer>.

(function () {
  "use strict";
  var post = null;
  try {
    post = JSON.parse(document.getElementById("blog-config").textContent);
  } catch (e) {
    post = { slug: "", url: location.href, title: document.title };
  }

  function track(event, props) {
    if (typeof window.posthog !== "undefined" && window.posthog.capture) {
      try {
        window.posthog.capture(event, Object.assign({ post_slug: post.slug }, props));
      } catch (e) {
        /* analytics never breaks the page */
      }
    }
  }

  function toast(msg) {
    var el = document.createElement("div");
    el.textContent = msg;
    el.style.cssText =
      "position:fixed;bottom:76px;left:50%;transform:translateX(-50%);background:#0b1220;" +
      "color:#cbd5e1;border:1px solid #1e293b;padding:8px 16px;border-radius:8px;font-size:12px;z-index:60";
    document.body.appendChild(el);
    setTimeout(function () { el.remove(); }, 1600);
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text);
    }
    // Fallback: hidden textarea + execCommand (non-secure contexts, older Safari)
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (e) {
      ok = false;
    }
    ta.remove();
    return ok ? Promise.resolve() : Promise.reject(new Error("copy failed"));
  }

  function isMobile() {
    return typeof window.matchMedia === "function" && window.matchMedia("(max-width: 720px)").matches;
  }

  // ── Mobile-to-desktop handoff (#18057) ──────────────────────────────────
  // Zero-outbound-email transfer of the MCP setup link (owner ruling #2409:
  // receiving is the mechanism and sending is the exception). Mirrors the
  // SSR helpers in `website/functions/blog/_lib.ts` — same allowlist, bound
  // and regex as the dashboard acquisition UTM contract — so the copy/share
  // URL and the SSR mailto href always carry the same sanitized parameters.
  var HANDOFF_DESTINATION = "https://premiselabs.co/tortoise/docs#mcp";
  var HANDOFF_UTM_KEYS = ["utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"];
  var HANDOFF_UTM_MAX = 256;
  var HANDOFF_UTM_RE = /^[A-Za-z0-9._~+\-:=% ]+$/;
  var HANDOFF_MAILTO_MAX = 1800;

  function sanitizeHandoffUtm(params) {
    var out = {};
    for (var i = 0; i < HANDOFF_UTM_KEYS.length; i++) {
      var key = HANDOFF_UTM_KEYS[i];
      var raw = params.get(key);
      if (typeof raw !== "string") continue;
      var value = raw.trim();
      if (!value) continue;
      if (value.length > HANDOFF_UTM_MAX) value = value.slice(0, HANDOFF_UTM_MAX);
      if (!HANDOFF_UTM_RE.test(value)) continue;
      out[key] = value;
    }
    return out;
  }

  function handoffBuildUrl(utms, keys) {
    var dest = new URL(HANDOFF_DESTINATION);
    for (var i = 0; i < keys.length; i++) {
      if (utms[keys[i]] !== undefined) dest.searchParams.set(keys[i], utms[keys[i]]);
    }
    dest.searchParams.set("ref", "mobile_handoff");
    return dest.toString();
  }

  function handoffUrl(search) {
    var utms = sanitizeHandoffUtm(new URLSearchParams(search || ""));
    var keys = HANDOFF_UTM_KEYS.filter(function (key) { return utms[key] !== undefined; });
    return handoffBuildUrl(utms, keys);
  }

  function handoffMailtoUrl(search) {
    var utms = sanitizeHandoffUtm(new URLSearchParams(search || ""));
    var keys = HANDOFF_UTM_KEYS.filter(function (key) { return utms[key] !== undefined; });
    var subject = "2-min Tortoise MCP setup for your laptop";
    function build(selected) {
      var body = "Tortoise MCP setup (2 minutes):\r\n" + handoffBuildUrl(utms, selected);
      return "mailto:?subject=" + encodeURIComponent(subject) + "&body=" + encodeURIComponent(body);
    }
    var url = build(keys);
    while (url.length > HANDOFF_MAILTO_MAX && keys.length > 0) {
      keys = keys.slice(0, -1);
      url = build(keys);
    }
    return url;
  }

  // Consent-gated on purpose (consent.js exposes `window.consentState`): the
  // PostHog SDK is opted out by default, and this explicit check keeps the
  // handoff event from firing before the visitor has accepted analytics.
  function handoffConsented() {
    return typeof window.consentState === "function" && window.consentState() === "granted";
  }

  function trackHandoff(method) {
    if (!handoffConsented()) return;
    if (typeof window.posthog === "undefined" || !window.posthog.capture) return;
    try {
      window.posthog.capture("mobile_handoff_click", { post_slug: post.slug, method: method });
    } catch (e) {
      /* analytics never breaks the page */
    }
  }

  function wireHandoff() {
    var root = document.querySelector("[data-handoff]");
    if (!root) return;
    var search = window.location ? window.location.search : "";
    var shareUrl = handoffUrl(search);
    var shareBtn = root.querySelector('[data-handoff-action="native_share"]');
    var copyBtn = root.querySelector('[data-handoff-action="copy"]');
    var mailBtn = root.querySelector('[data-handoff-action="mailto"]');

    if (mailBtn) {
      mailBtn.setAttribute("href", handoffMailtoUrl(search));
      mailBtn.addEventListener("click", function () {
        trackHandoff("mailto");
      });
    }

    if (shareBtn) {
      var canShare = typeof navigator !== "undefined" && typeof navigator.share === "function";
      if (canShare) shareBtn.hidden = false;
      shareBtn.addEventListener("click", function (ev) {
        ev.preventDefault();
        if (!canShare) return;
        navigator
          .share({ title: "2-min Tortoise MCP setup for your laptop", url: shareUrl })
          .then(function () { trackHandoff("native_share"); })
          .catch(function () { /* user cancelled or unavailable */ });
      });
    }

    if (copyBtn) {
      copyBtn.addEventListener("click", function (ev) {
        ev.preventDefault();
        copyText(shareUrl)
          .then(function () {
            toast("Link copied");
            trackHandoff("copy");
          })
          .catch(function () {
            toast("Copy failed, select the URL manually");
          });
      });
    }
  }

  function wireShareBar() {
    var buttons = document.querySelectorAll("[data-share]");
    Array.prototype.forEach.call(buttons, function (el) {
      el.addEventListener("click", function (ev) {
        var network = el.getAttribute("data-share");

        if (network === "copy") {
          ev.preventDefault();
          copyText(post.url)
            .then(function () {
              toast("Link copied");
              track("share_click", { network: "copy" });
            })
            .catch(function () {
              toast("Copy failed — select the URL manually");
            });
          return;
        }

        // Mobile native share replaces the primary (X) share button — ONE
        // share_click per physical click, correctly attributed.
        var useNative =
          network === "twitter" &&
          typeof navigator !== "undefined" &&
          typeof navigator.share === "function" &&
          isMobile();
        if (useNative) {
          ev.preventDefault();
          navigator
            .share({ title: post.title, url: post.url })
            .then(function () { track("share_click", { network: "native" }); })
            .catch(function () { /* user cancelled — no-op */ });
          return;
        }

        // Non-copy share buttons: track the click (the anchor navigates).
        track("share_click", { network: network || "unknown" });
      });
    });
  }

  var readFired = false;
  function measureThreshold() {
    // Recompute on load/resize — images have no reserved height, so
    // scrollHeight grows when they load late (stale-threshold fix).
    return Math.max(document.documentElement.scrollHeight - window.innerHeight - 200, 0);
  }

  function fireReadIfComplete() {
    if (readFired) return;
    var threshold = measureThreshold();
    var scrolled = window.scrollY;
    if (scrolled >= threshold * 0.8 || threshold <= 0) {
      // ≥80% scroll depth OR article shorter than ~viewport → read signal.
      // Fires once; deep-link/restored-scroll sessions also emit (initial check).
      readFired = true;
      var depth = threshold > 0 ? Math.round((scrolled / threshold) * 100) : 100;
      track("article_read", { depth_pct: depth });
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("load", fireReadIfComplete);
    }
  }

  function onScroll() {
    fireReadIfComplete();
  }

  function wireReadSignal() {
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("load", fireReadIfComplete);
    window.addEventListener("resize", fireReadIfComplete);
    fireReadIfComplete(); // initial position (deep-link / restored scroll)
  }

  function init() {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
      return;
    }
    wireShareBar();
    wireHandoff();
    wireReadSignal();
  }
  init();
})();
