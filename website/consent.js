/* Analytics permission is local to this origin. No optional scripts before
 * a grant. Advertising and session recording are outside this choice.
 */
(function () {
  "use strict";

  // PostHog Cloud project 548850 (US Cloud, owner decision 2026-08-08 —
  // the controller is US-based). Public client-side key — safe to embed.
  // The fail-safe guard below still applies: an empty/malformed key keeps
  // the banner and PostHog fully inert.
  var POSTHOG_KEY = "phc_zvBi25UoCxrq79qS7cudZhfAS3XQwEfrzEoZfR2EHkjS";

  var STORAGE_KEY = "tortoise_consent"; // "granted" | "denied" | absent = undecided
  var API_HOST = "https://us.i.posthog.com"; // US Cloud (default — region locked at project creation)

  var memoryChoice;
  function readConsent() {
    if (memoryChoice !== undefined) return memoryChoice;
    try {
      var value = localStorage.getItem(STORAGE_KEY);
      return value === "granted" || value === "denied" ? value : null;
    } catch (e) {
      return null;
    }
  }

  function remember(value) {
    try {
      localStorage.setItem(STORAGE_KEY, value);
      memoryChoice = undefined;
    } catch (e) {
      // A blocked store limits the choice to this page. Never leave an
      // earlier grant behind if the storage quota prevented withdrawal.
      memoryChoice = value;
      if (value === "denied") {
        try { localStorage.removeItem(STORAGE_KEY); } catch (ignored) {}
      }
    }
  }

  window.consentState = readConsent;

  // ── Fail-safe: no real key configured -> stay fully inert. ──────────────
  if (!POSTHOG_KEY || POSTHOG_KEY.indexOf("__") === 0) {
    return;
  }

  var choices;
  var applied;
  function hideBanner() {
    var banner = document.getElementById("consent-banner");
    if (banner) banner.remove();
    choices.hidden = false;
  }

  // Funnel pages need the decision after opt-in, including on a return visit.
  function announceConsent(state) {
    try {
      window.dispatchEvent(new CustomEvent("tortoise:consent", { detail: { state: state } }));
    } catch (e) {
      /* no CustomEvent (very old browser): the page simply gets no event */
    }
  }

  function onAccept() {
    if (applied === "granted") {
      hideBanner();
      choices.focus();
      return;
    }
    remember("granted");
    init();
    // Return focus only when the visitor opened the controls in the footer.
    if (reopened) choices.focus({ preventScroll: true });
  }

  function onDecline() {
    remember("denied");
    init();
    if (reopened) choices.focus({ preventScroll: true });
  }

  function stopAnalytics() {
    var client = window.posthog;
    if (!client) return;
    // Drop any queued opt-in and events if the SDK is still downloading.
    if (Array.isArray(client)) client.length = 0;
    try { client.opt_out_capturing(); } catch (e) { /* optional SDK */ }
  }

  function installControls() {
    choices = document.createElement("button");
    choices.id = "privacy-choices";
    choices.type = "button";
    choices.textContent = "Privacy choices";
    choices.addEventListener("click", function () {
      renderBanner(true);
      document.getElementById("consent-decline").focus();
    });
    // Some pages hide their footer until the visitor completes a form.
    var footer = document.querySelector(".footer-links, .footer-legal, footer");
    (footer && footer.getClientRects().length ? footer : document.body).appendChild(choices);
    var style = document.createElement("style");
    style.id = "consent-banner-style";
    style.textContent =
      "#privacy-choices{font:inherit;font-size:0.8rem;min-height:44px;background:none;border:0;color:inherit;" +
      "text-decoration:underline;cursor:pointer;padding:0.5rem}" +
      "#consent-banner{position:fixed;left:0;right:0;bottom:0;z-index:9999;" +
      "background:#0d1a2d;border-top:1px solid #1e293b;padding:0.9rem 1.25rem;" +
      "font-family:ui-monospace,SFMono-Regular,'SF Mono',Menlo,'Cascadia Code','Fira Code','JetBrains Mono',monospace;" +
      "font-size:0.8rem;color:#cbd5e1;box-shadow:0 -4px 24px rgba(0,0,0,0.45)}" +
      "#consent-inline #consent-banner{position:static;padding:0.75rem;box-shadow:none}" +
      "#consent-banner:focus{outline:none}" +
      "#consent-banner .consent-banner-inner{display:flex;flex-wrap:wrap;align-items:center;" +
      "justify-content:space-between;gap:0.75rem 1.25rem;width:100%;margin:0 auto;max-width:72rem}" +
      "#consent-banner .consent-banner-text{margin:0;color:#94a3b8;line-height:1.5;max-width:38rem;flex:1 1 22rem}" +
      "#consent-banner .consent-banner-text a{color:#06b6d4;text-decoration:none}" +
      "#consent-banner .consent-banner-text a:hover{text-decoration:underline}" +
      "#consent-banner .consent-banner-actions{display:flex;gap:0.6rem;flex-wrap:wrap;margin-left:auto}" +
      "#consent-banner button{font-family:inherit;font-size:0.78rem;min-height:44px;padding:0.45rem 1rem;" +
      "border-radius:6px;cursor:pointer;border:1px solid #1e293b;background:transparent;" +
      "color:#cbd5e1;transition:border-color .15s,color .15s,background .15s}" +
      "#consent-banner .consent-accept{background:#06b6d4;border-color:#06b6d4;" +
      "color:#060b14;font-weight:600}" +
      "#consent-banner .consent-accept:hover{background:#22d3ee;border-color:#22d3ee}" +
      "#consent-banner .consent-decline:hover{border-color:#94a3b8;color:#fff}";

    (document.head || document.documentElement).appendChild(style);
  }

  var reopened = false;
  function renderBanner(fromChoices) {
    if (document.getElementById("consent-banner")) return;
    reopened = !!fromChoices;
    choices.hidden = true;
    var banner = document.createElement("div");
    banner.id = "consent-banner";
    banner.setAttribute("role", "dialog");
    banner.setAttribute("aria-label", "Cookie and analytics consent");
    banner.innerHTML =
      '<div class="consent-banner-inner">' +
      '<p class="consent-banner-text">Allow optional analytics? PostHog can count page visits on this site ' +
      'to help us improve sign-up. You can change your mind anytime. See our <a href="https://premiselabs.co/privacy">Privacy Policy</a>.</p>' +
      '<div class="consent-banner-actions">' +
      '<button type="button" id="consent-decline" class="consent-decline">' +
      (applied === "granted" ? "Withdraw" : "Decline") + '</button>' +
      '<button type="button" id="consent-accept" class="consent-accept">Allow analytics</button>' +
      "</div>" +
      "</div>";

    (document.getElementById("consent-inline") || document.body).appendChild(banner);

    var accept = document.getElementById("consent-accept");
    var decline = document.getElementById("consent-decline");
    if (accept) {
      accept.addEventListener("click", onAccept);
    }
    if (decline) {
      decline.addEventListener("click", onDecline);
    }

    // ── Keyboard handling (#751/#17079): do NOT focus the banner on inject —
    //    it stole initial keyboard focus (and focus ring) from the auth form.
    //    Keep Escape-to-decline and the simple Tab trap once focus is inside.
    banner.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        e.preventDefault();
        if (applied === "granted") {
          hideBanner();
          choices.focus();
        } else {
          onDecline();
        }
        return;
      }
      if (e.key !== "Tab") return;
      var focusables = banner.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      );
      if (!focusables.length) return;
      var first = focusables[0];
      var last = focusables[focusables.length - 1];
      if (e.shiftKey && (document.activeElement === first || document.activeElement === banner)) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    });
  }

  // ── posthog-js loader (official snippet logic, US api_host) — the stub
  //    queues calls until array.js loads, so init + opt in/out may be issued
  //    immediately.
  function loadPostHog() {
    if (window.posthog && window.posthog.__SV) {
      return;
    }
    /* eslint-disable no-useless-concat, no-sequences, max-len */
    !function (t, e) {
      var o, n, p, r;
      e.__SV || (window.posthog = e, e._i = [], e.init = function (i, s, a) {
        function g(t, e) {
          var o = e.split(".");
          2 == o.length && (t = t[o[0]], e = o[1]),
          t[e] = function () {
            t.push([e].concat(Array.prototype.slice.call(arguments, 0)));
          };
        }
        (p = t.createElement("script")).type = "text/javascript",
        p.crossOrigin = "anonymous",
        p.async = !0,
        p.src = s.api_host.replace(".i.posthog.com", "-assets.i.posthog.com") + "/static/array.js",
        (r = t.getElementsByTagName("script")[0]).parentNode.insertBefore(p, r);
        var u = e;
        for (void 0 !== a ? u = e[a] = [] : a = "posthog", u.people = u.people || [],
          u.toString = function (t) { var e = "posthog"; return "posthog" !== a && (e += "." + a), t || (e + " (stub)"), e; },
          u.people.toString = function () { return u.toString(1) + ".people (stub)"; },
          o = ("init capture register register_once register_for_session unregister unregister_for_session " +
            "getFeatureFlag getFeatureFlagResult isFeatureEnabled reloadFeatureFlags " +
            "updateEarlyAccessFeatureEnrollment getEarlyAccessFeatures on onFeatureFlags onSessionId " +
            "getSurveys getActiveMatchingSurveys renderSurvey canRenderSurvey getNextSurveyStep identify " +
            "setPersonProperties group resetGroups setPersonPropertiesForFlags resetPersonPropertiesForFlags " +
            "setGroupPropertiesForFlags resetGroupPropertiesForFlags reset get_distinct_id getGroups " +
            "get_session_id get_session_replay_url alias set_config startSessionRecording stopSessionRecording " +
            "sessionRecordingStarted captureException loadToolbar get_property getSessionProperty " +
            "createPersonProfile opt_in_capturing opt_out_capturing has_opted_in_capturing " +
            "has_opted_out_capturing clear_opt_in_out_capturing debug").split(" "),
          n = 0; n < o.length; n++) g(u, o[n]);
        e._i.push([i, s, a]);
      }, e.__SV = 1);
    }(document, window.posthog || []);

    posthog.init(POSTHOG_KEY, {
      api_host: API_HOST,
      opt_out_capturing_by_default: true,
      cross_subdomain_cookie: false,
      persistence: "localStorage",
      disable_session_recording: true,
      before_send: function (event) {
        return readConsent() === "granted" ? event : null;
      },
      opt_out_capturing_persistence_type: "localStorage",
      autocapture: false, // no autocapture before consent; explicit captures only
    });
  }

  // The existing container includes advertising. Keep it dormant until
  // analytics-only operation is verified and publication separately approved.
  var GTM_ANALYTICS_VERIFIED = false;
  var GTM_CONTAINER_ID = "GTM-WQR34GSC";
  var META_PIXEL_ID = "__META_PIXEL_ID__"; // dormant stub (fail-safe)
  var gtmLoaded = false;
  var metaPixelLoaded = false;

  // Standard GTM loader (official snippet logic — dataLayer initialized
  // BEFORE the gtm.js request). Fail-safe: placeholder ID stays inert.
  function loadGTM() {
    if (!GTM_CONTAINER_ID || GTM_CONTAINER_ID.indexOf("__") === 0 || gtmLoaded) {
      return; // fail-safe: placeholder ID or already loaded — stay inert
    }
    gtmLoaded = true;
    window.dataLayer = window.dataLayer || [];
    window.dataLayer.push({
      "gtm.start": new Date().getTime(),
      event: "gtm.js",
    });
    var s = document.createElement("script");
    s.async = true;
    s.src = "https://www.googletagmanager.com/gtm.js?id=" + GTM_CONTAINER_ID;
    (document.head || document.documentElement).appendChild(s);
  }

  function loadMetaPixel() {
    if (!META_PIXEL_ID || META_PIXEL_ID.indexOf("__") === 0 || metaPixelLoaded) {
      return; // fail-safe: placeholder ID or already loaded — stay inert
    }
    metaPixelLoaded = true;
    // Meta Pixel base code (official snippet).
    !function (f, b, e, v, n, t, s) {
      if (f.fbq) { return; }
      n = f.fbq = function () {
        n.callMethod ? n.callMethod.apply(n, arguments) : n.queue.push(arguments);
      };
      if (!f._fbq) { f._fbq = n; }
      n.push = n;
      n.loaded = !0;
      n.version = "2.0";
      n.queue = [];
      t = b.createElement(e);
      t.async = !0;
      t.src = v;
      s = b.getElementsByTagName(e)[0];
      s.parentNode.insertBefore(t, s);
    }(window, document, "script", "https://connect.facebook.net/en_US/fbevents.js");
    fbq("init", META_PIXEL_ID);
    fbq("track", "PageView");
  }

  // Runs after a consent decision — reads the live state and loads the
  // consented tools only when it is exactly "granted".
  function loadConsentedAnalytics() {
    if (window.consentState() !== "granted") {
      return; // never load on Decline / undecided
    }
    if (GTM_ANALYTICS_VERIFIED) loadGTM();
  }

  function init() {
    var state = readConsent();
    if (!choices) {
      if (document.getElementById("consent-banner-style")) return;
      installControls();
      window.addEventListener("storage", function (event) {
        if (event.key !== STORAGE_KEY && event.key !== null) return;
        if (event.storageArea !== window.localStorage) return;
        memoryChoice = undefined;
        init();
      });
      window.addEventListener("pageshow", function (event) {
        if (event.persisted) init();
      });
    }
    if (applied === state) {
      if (state) hideBanner();
      return;
    }
    var previous = applied;
    applied = state;
    hideBanner();
    if (state === "granted") {
      loadPostHog();
      if (window.posthog && typeof window.posthog.opt_in_capturing === "function") {
        window.posthog.opt_in_capturing();
      }
      loadConsentedAnalytics();
      announceConsent("granted");
    } else {
      if (previous === "granted") stopAnalytics();
      if (state === "denied" || previous === "granted") announceConsent("denied");
      // Keep unattended tests unobstructed. Explicit choices remain accessible.
      if (!state && !navigator.webdriver) renderBanner();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
