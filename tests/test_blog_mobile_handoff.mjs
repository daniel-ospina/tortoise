// Behavioral tests for the blog mobile-to-desktop handoff CTA (#18057).
//
// Runs the REAL helpers in `website/functions/blog/_lib.ts`, drives the real
// article SSR route `website/functions/blog/[[path]].ts`, and executes the real
// `website/blog/blog.js` in a `node:vm` sandbox with minimal DOM/window stubs.
//
// Covers:
//   - zero outbound email (owner ruling #2409): client-side share/copy/mailto
//     only; the mailto URI has no fixed recipient and no server send path exists;
//   - allowlisted UTM carry-through + `ref=mobile_handoff`, dropping everything
//     else fail-closed (same allowlist/bound/vocabulary as the dashboard
//     acquisition UTM contract);
//   - mailto URI encoding (RFC 6068: `%0D%0A` line break, percent-encoded
//     subject/body) and the length budget for mobile mail clients;
//   - consent-gated `mobile_handoff_click` PostHog event with `method` +
//     `post_slug`;
//   - strict-CSP shape: no inline script / no inline event handler in the CTA;
//   - mobile-only CSS (`display:none` outside the `<= 720px` media block).
//
// Run (Node >= 22.6):
//   node --experimental-strip-types tests/test_blog_mobile_handoff.mjs

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import vm from "node:vm";

import {
  HANDOFF_DESTINATION,
  HANDOFF_MAILTO_MAX,
  HANDOFF_UTM_KEYS,
  handoffCtaHtml,
  handoffMailtoUrl,
  handoffUrl,
  htmlPage,
} from "../website/functions/blog/_lib.ts";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const BLOG_JS = readFileSync(resolve(ROOT, "website/blog/blog.js"), "utf8");
const HANDOFF_TEXT = "On your phone? Save the 2-min MCP setup for your laptop.";

let failures = 0;
const ok = (msg) => console.log(`  ✓ ${msg}`);
const fail = (msg) => { failures += 1; console.error(`  ✗ ${msg}`); };
const assert = (cond, msg) => { if (cond) ok(msg); else fail(msg); };
const assertEq = (actual, expected, msg) => {
  if (actual === expected) ok(msg);
  else fail(`${msg}\n      expected: ${JSON.stringify(expected)}\n      actual:   ${JSON.stringify(actual)}`);
};

const parseMailto = (href) => {
  assert(href.startsWith("mailto:?"), "mailto URI has no fixed recipient (self-send)");
  const q = href.slice("mailto:?".length);
  const params = new URLSearchParams(q);
  return { subject: params.get("subject"), body: params.get("body") };
};

// ── SSR helpers: UTM allowlist + destination + ref ─────────────────────────
console.log("handoff URL carries allowlisted UTMs + ref=mobile_handoff");
{
  const incoming =
    "?utm_source=x&utm_medium=social&utm_campaign=launch&utm_content=a1&utm_term=memory" +
    "&evil=1&email=someone@example.com&ref=other&utm_extra=drop";
  const url = new URL(handoffUrl(incoming));
  assertEq(url.origin + url.pathname, "https://premiselabs.co/tortoise/docs", "destination is the docs MCP guide");
  assertEq(url.hash, "#mcp", "anchor lands on the Connect your agent (MCP) section");
  for (const key of HANDOFF_UTM_KEYS) {
    assert(url.searchParams.has(key), `${key} is preserved`);
  }
  assertEq(url.searchParams.get("utm_campaign"), "launch", "UTM value travels intact");
  assertEq(url.searchParams.get("ref"), "mobile_handoff", "ref is forced to mobile_handoff");
  assertEq(url.searchParams.has("evil"), false, "unknown parameter is dropped");
  assertEq(url.searchParams.has("email"), false, "non-UTM parameter is dropped");
  assertEq(url.searchParams.has("utm_extra"), false, "unknown utm_* parameter is dropped");
  assertEq(url.toString().includes("other"), false, "an incoming ref cannot override the handoff ref");
  assertEq(HANDOFF_DESTINATION, "https://premiselabs.co/tortoise/docs#mcp", "destination constant is the docs MCP guide");

  const none = new URL(handoffUrl(""));
  assertEq([...none.searchParams.keys()].join(","), "ref", "with no UTMs only ref=mobile_handoff is sent");

  const long = new URL(handoffUrl("?utm_source=" + "a".repeat(300)));
  assertEq(long.searchParams.get("utm_source").length, 256, "a UTM value is bounded to 256 chars");
  assertEq(
    handoffUrl("?utm_source=" + encodeURIComponent("bad<script>")),
    "https://premiselabs.co/tortoise/docs?ref=mobile_handoff#mcp",
    "a value outside the vocabulary is dropped fail-closed",
  );
  assertEq(
    handoffUrl("?utm_source=" + encodeURIComponent("a&b=c\n")),
    "https://premiselabs.co/tortoise/docs?ref=mobile_handoff#mcp",
    "control characters and delimiters are dropped",
  );
}

// ── mailto URI: RFC 6068 encoding + client length budget ────────────────────
console.log("mailto URI is RFC 6068 encoded, self-addressed, and bounded");
{
  const href = handoffMailtoUrl("?utm_source=x&utm_medium=social&utm_campaign=launch&evil=1");
  const { subject, body } = parseMailto(href);
  assertEq(subject, "2-min Tortoise MCP setup for your laptop", "subject is the fixed handoff copy");
  assert(
    body.includes("Tortoise MCP setup (2 minutes):\r\nhttps://premiselabs.co/tortoise/docs?utm_source=x&utm_medium=social&utm_campaign=launch&ref=mobile_handoff#mcp"),
    "body uses CRLF line break and carries the sanitized handoff URL",
  );
  assert(href.includes("%0D%0A"), "CRLF line break is percent-encoded (%0D%0A, RFC 6068)");
  assert(!href.includes("evil=1"), "unknown params never reach the mailto URI");
  assert(href.length < 1800, "a normal handoff mailto fits well under the mobile client budget");

  const huge =
    "?utm_source=" + "=".repeat(256) +
    "&utm_medium=" + "=".repeat(256) +
    "&utm_campaign=" + "=".repeat(256) +
    "&utm_content=" + "=".repeat(256) +
    "&utm_term=" + "=".repeat(256);
  const bounded = handoffMailtoUrl(huge);
  assert(bounded.length <= HANDOFF_MAILTO_MAX, `a pathological mailto is truncated to <= ${HANDOFF_MAILTO_MAX} chars`);
  assert(bounded.startsWith("mailto:?subject="), "the truncated URI is still a valid mailto");
  const decodedBody = parseMailto(bounded).body;
  assert(decodedBody.includes("ref=mobile_handoff"), "the truncated URI still carries ref=mobile_handoff");
}

// ── CTA markup: copy rules, no inline handlers/scripts ─────────────────────
console.log("CTA markup is compact, copy-rule clean, and strict-CSP safe");
{
  const html = handoffCtaHtml("?utm_source=x&utm_medium=social&evil=<script>alert(1)</script>");
  assert(html.includes('data-handoff'), "CTA root is marked for blog.js");
  assert(html.includes(HANDOFF_TEXT), "heading copy matches the approved handoff line");
  assert(html.includes('data-handoff-action="native_share"'), "native share action is present");
  assert(html.includes('data-handoff-action="copy"'), "copy action is present");
  assert(html.includes('data-handoff-action="mailto"'), "mailto action is present");
  assert(/data-handoff-action="native_share"[^>]*\shidden[\s>]/.test(html), "native share starts hidden until support is detected");
  assert(!html.toLowerCase().includes("ai agents"), "CTA copy avoids 'AI agents'");
  assert(!html.includes("—"), "CTA copy avoids em dashes");
  assert(!html.includes("<script"), "CTA emits no script tag");
  assert(!/\son[a-z]+\s*=/i.test(html), "CTA emits no inline event handler");
  assert(!html.includes("evil="), "unknown query params are not echoed");
  assert(!html.includes("<script>alert"), "a hostile UTM cannot inject markup");
  assert(html.includes("href=\"mailto:?subject="), "mailto link is prefilled server-side (works before JS runs)");
}

// ── Page shell: CSS hides the CTA on desktop, shows it <= 720px ────────────
console.log("page CSS keeps the CTA mobile-only");
{
  const page = htmlPage({ head: "", body: handoffCtaHtml("") });
  assert(page.includes(".handoff{display:none}"), "base CSS hides the handoff CTA on desktop");
  assert(/@media\(max-width:720px\)\{[\s\S]*\.handoff\{display:block/.test(page), "<= 720px media block shows the handoff CTA");
}

// ── Article SSR route: handoff only on articles, UTMs from the request ───────
console.log("article route renders the handoff CTA with request UTMs");
{
  const { onRequestGet } = await import("../website/functions/blog/[[path]].ts");
  const realFetch = globalThis.fetch;
  const row = {
    id: "1",
    slug: "a-post",
    title: "A post",
    body: "## A section\n\nProse.",
    excerpt: "An excerpt",
    cover_image_url: null,
    tags: ["memory"],
    author: "Daniel Ospina",
    author_image_url: null,
    meta_title: null,
    meta_description: null,
    published_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-02T00:00:00Z",
  };
  globalThis.fetch = async () =>
    new Response(JSON.stringify([row]), { status: 200, headers: { "content-type": "application/json" } });
  let article = "";
  let index = "";
  try {
    const res = await onRequestGet({
      request: new Request(
        "https://premiselabs.co/blog/a-post?utm_source=x&utm_medium=social&utm_campaign=launch&evil=1",
      ),
      env: {
        SUPABASE_URL: "https://project.supabase.co",
        SUPABASE_ANON_KEY: "anon-key",
        ASSETS: { fetch: async () => new Response("", { status: 404 }) },
      },
      params: { path: ["a-post"] },
      waitUntil() {},
    });
    article = await res.text();
    const idx = await onRequestGet({
      request: new Request("https://premiselabs.co/blog"),
      env: {
        SUPABASE_URL: "https://project.supabase.co",
        SUPABASE_ANON_KEY: "anon-key",
        ASSETS: { fetch: async () => new Response("", { status: 404 }) },
      },
      params: { path: [] },
      waitUntil() {},
    });
    index = await idx.text();
  } finally {
    globalThis.fetch = realFetch;
  }
  assert(article.includes('class="handoff"'), "the article page renders the handoff CTA");
  assert(!index.includes('class="handoff"'), "the blog index does not render the article handoff CTA");
  const handoffBlock = article.slice(article.indexOf('class="handoff"'), article.indexOf("</aside>"));
  const hrefMatch = handoffBlock.match(/href="([^"]+)"/);
  const href = hrefMatch ? hrefMatch[1].replace(/&amp;/g, "&") : "";
  const decodedBody = parseMailto(href).body;
  assert(decodedBody.includes("utm_source=x"), "request UTM is carried into the SSR mailto body");
  assert(decodedBody.includes("utm_campaign=launch"), "request campaign UTM is carried into the SSR mailto body");
  assert(decodedBody.includes("ref=mobile_handoff"), "SSR mailto body carries ref=mobile_handoff");
  assert(!decodedBody.includes("evil"), "unknown request params are not carried");
  assert(!/<script/i.test(handoffBlock), "no inline script is emitted inside the handoff CTA");
  // The article's script allowlist (consent.js, utm-forward.js from #18056,
  // blog-config, blog.js, JSON-LD) — any extra script is an unexpected addition.
  const scriptTags = [...article.matchAll(/<script([^>]*)>/gi)].map((m) => m[1]);
  for (const attrs of scriptTags) {
    assert(
      attrs.includes('src="/consent.js"') ||
        attrs.includes('src="/assets/utm-forward.js"') ||
        attrs.includes('src="/blog/blog.js"') ||
        attrs.includes('id="blog-config"') ||
        attrs.includes('type="application/ld+json"'),
      `article script tag stays on the reviewed allowlist (${attrs.trim() || "inline"})`,
    );
  }
}

// ── Client blog.js in a vm sandbox ──────────────────────────────────────────
function makeEl(tag, attrs = {}) {
  return {
    tagName: tag.toUpperCase(),
    attrs: { ...attrs },
    listeners: {},
    hidden: Boolean(attrs.hidden),
    textContent: "",
    value: "",
    style: {},
    href: attrs.href,
    setAttribute(name, value) {
      this.attrs[name] = String(value);
      if (name === "href") this.href = String(value);
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
    },
    addEventListener(type, fn) {
      (this.listeners[type] || (this.listeners[type] = [])).push(fn);
    },
    select() {},
    appendChild() {},
    remove() {},
  };
}

function runBlogJs({ search = "", consent = "granted", share = true, shareRejects = false, clipboard = "ok" } = {}) {
  const events = [];
  const shared = [];
  const copied = [];
  const execCalls = [];
  const toasts = [];
  const actionEls = {
    native_share: makeEl("button", { "data-handoff-action": "native_share", hidden: true }),
    copy: makeEl("button", { "data-handoff-action": "copy" }),
    mailto: makeEl("a", { "data-handoff-action": "mailto", href: "mailto:?subject=placeholder" }),
  };
  const root = {
    querySelector(sel) {
      const m = sel.match(/data-handoff-action="([^"]+)"/);
      return m ? actionEls[m[1]] || null : null;
    },
  };
  const configEl = {
    textContent: JSON.stringify({
      slug: "a-post",
      url: "https://premiselabs.co/blog/a-post",
      title: "A post",
    }),
  };
  const doc = {
    readyState: "complete",
    // Tall article at scrollY 0 so wireReadSignal() does not emit article_read
    // in the background of the handoff assertions.
    documentElement: { scrollHeight: 4000 },
    getElementById(id) {
      return id === "blog-config" ? configEl : null;
    },
    querySelector(sel) {
      return sel === "[data-handoff]" ? root : null;
    },
    querySelectorAll() {
      return [];
    },
    createElement(tag) {
      const el = makeEl(tag);
      el._created = true;
      return el;
    },
    body: {
      appendChild(el) {
        if (el.tagName === "TEXTAREA" && el.value) copied.push(el.value);
        if (el._created && el.textContent) toasts.push(el.textContent);
      },
    },
    addEventListener() {},
    execCommand(cmd) {
      execCalls.push(cmd);
      return true;
    },
  };
  const win = {
    location: { search, href: "https://premiselabs.co/blog/a-post" + search },
    innerHeight: 800,
    scrollY: 0,
    addEventListener() {},
    removeEventListener() {},
    matchMedia() {
      return { matches: true };
    },
    consentState() {
      return consent;
    },
    posthog: {
      capture(event, props) {
        events.push({ event, props });
      },
    },
  };
  const nav = {};
  if (share) {
    nav.share = (data) => {
      shared.push(data);
      return shareRejects ? Promise.reject(new Error("cancelled")) : Promise.resolve();
    };
  }
  if (clipboard === "ok") {
    nav.clipboard = {
      writeText(text) {
        copied.push(text);
        return Promise.resolve();
      },
    };
  } else if (clipboard === "reject") {
    nav.clipboard = {
      writeText() {
        return Promise.reject(new Error("denied"));
      },
    };
  }
  const sandbox = {
    window: win,
    document: doc,
    navigator: nav,
    location: win.location,
    URL,
    URLSearchParams,
    JSON,
    Object,
    Array,
    Promise,
    Error,
    setTimeout(fn) { fn(); },
    console,
  };
  vm.runInNewContext(BLOG_JS, sandbox, { filename: "website/blog/blog.js" });
  const click = (action) => {
    const ev = { prevented: false, preventDefault() { this.prevented = true; } };
    for (const fn of actionEls[action].listeners.click || []) fn(ev);
    return ev;
  };
  return { actionEls, events, shared, copied, execCalls, toasts, click };
}

const flush = () => new Promise((r) => setTimeout(r, 0));
const INCOMING = "?utm_source=x&utm_medium=social&utm_campaign=launch&utm_content=a1&utm_term=memory&evil=1";
const EXPECTED_URL = handoffUrl(INCOMING);

console.log("blog.js native share uses the sanitized handoff URL and tracks when consented");
{
  const run = runBlogJs({ search: INCOMING, consent: "granted" });
  assertEq(run.actionEls.native_share.hidden, false, "native share button is revealed when navigator.share exists");
  const ev = run.click("native_share");
  assert(ev.prevented, "native share click is intercepted");
  assertEq(run.shared.length, 1, "navigator.share was called once");
  assertEq(run.shared[0].url, EXPECTED_URL, "shared URL carries allowlisted UTMs + ref=mobile_handoff");
  assert(!run.shared[0].url.includes("evil"), "unknown params are dropped from the shared URL");
  await flush();
  assertEq(run.events.length, 1, "one PostHog event is captured");
  assertEq(run.events[0].event, "mobile_handoff_click", "event name is mobile_handoff_click");
  assertEq(run.events[0].props.method, "native_share", "method is native_share");
  assertEq(run.events[0].props.post_slug, "a-post", "post_slug is attached");
}

console.log("blog.js hides native share when unsupported (in-app WebView fallback)");
{
  const run = runBlogJs({ search: INCOMING, share: false });
  assertEq(run.actionEls.native_share.hidden, true, "native share stays hidden without navigator.share");
  run.click("native_share");
  assertEq(run.shared.length, 0, "clicking the hidden button is a no-op");
  assertEq(run.events.length, 0, "no event fires for an unsupported action");
}

console.log("blog.js copy uses clipboard, then execCommand fallback, and tracks consent-gated");
{
  const run = runBlogJs({ search: INCOMING, consent: "granted" });
  const ev = run.click("copy");
  assert(ev.prevented, "copy click is intercepted");
  await flush();
  assertEq(run.copied[0], EXPECTED_URL, "clipboard receives the sanitized handoff URL");
  assertEq(run.toasts[0], "Link copied", "success toast is shown");
  assertEq(run.events[0]?.props.method, "copy", "copy click is tracked");

  const denied = runBlogJs({ search: INCOMING, consent: "denied" });
  denied.click("copy");
  await flush();
  assertEq(denied.copied[0], EXPECTED_URL, "copy still works without analytics consent");
  assertEq(denied.events.length, 0, "analytics event is NOT captured without consent");

  const fallback = runBlogJs({ search: INCOMING, consent: "granted", clipboard: "none" });
  fallback.click("copy");
  await flush();
  assertEq(fallback.execCalls[0], "copy", "non-secure context falls back to document.execCommand('copy')");
  assertEq(fallback.copied[0], EXPECTED_URL, "fallback copies the sanitized handoff URL");
  assertEq(fallback.events[0]?.props.method, "copy", "fallback copy is tracked");

  const failed = runBlogJs({ search: INCOMING, consent: "granted", clipboard: "reject" });
  failed.click("copy");
  await flush();
  assertEq(failed.events.length, 0, "a failed copy is not tracked as a handoff");
  assert(
    failed.toasts[0] && failed.toasts[0].includes("Copy failed"),
    "a failed copy surfaces a visible error toast",
  );
}

console.log("blog.js mailto is prefilled with UTMs, self-addressed, and tracked only when consented");
{
  const run = runBlogJs({ search: INCOMING, consent: "granted" });
  assertEq(run.actionEls.mailto.href, handoffMailtoUrl(INCOMING), "mailto href is rebuilt with the sanitized UTMs");
  const decoded = parseMailto(run.actionEls.mailto.href);
  assert(decoded.body.includes("utm_source=x"), "mailto body carries the UTM");
  assert(decoded.body.includes("ref=mobile_handoff"), "mailto body carries ref=mobile_handoff");
  const ev = run.click("mailto");
  assertEq(ev.prevented, false, "mailto click is NOT intercepted (the reader's mail client opens)");
  assertEq(run.events[0]?.props.method, "mailto", "mailto click is tracked");

  const denied = runBlogJs({ search: INCOMING, consent: "denied" });
  denied.click("mailto");
  assertEq(denied.events.length, 0, "mailto is not tracked without consent");
}

console.log("blog.js handles a cancelled native share without tracking");
{
  const run = runBlogJs({ search: INCOMING, consent: "granted", shareRejects: true });
  run.click("native_share");
  await flush();
  assertEq(run.events.length, 0, "cancelled share does not emit mobile_handoff_click");
}

console.log("no server-side outbound email path exists (owner ruling #2409)");
{
  assert(!/\bfetch\s*\(/.test(BLOG_JS), "blog.js makes no network request");
  assert(!/XMLHttpRequest|sendBeacon/.test(BLOG_JS), "blog.js has no other network transport");
  const articleRoute = readFileSync(resolve(ROOT, "website/functions/blog/[[path]].ts"), "utf8");
  assert(!articleRoute.includes("contact/submit"), "the blog route never imports the contact email intake");
  const mailto = handoffMailtoUrl(INCOMING);
  assert(mailto.startsWith("mailto:?"), "the mailto has no fixed recipient; the reader sends from their own client");
}

console.log("");
if (failures > 0) {
  console.error(`${failures} blog mobile handoff assertion(s) failed`);
  process.exitCode = 1;
} else {
  console.log("all blog mobile handoff assertions passed");
}
