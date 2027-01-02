// Unit tests for website/assets/utm-forward.js (#18056).
//
// The decorator is a classic browser script (no module exports), so it is
// evaluated in a `node:vm` context with the smallest DOM it touches. The
// browser e2e half lives in tests/test_18056_utm_forward.py.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPT = path.resolve(HERE, "../../website/assets/utm-forward.js");
const SOURCE = fs.readFileSync(SCRIPT, "utf8");

const PAID_PAGE =
  "https://premiselabs.co/blog/shared-memory-claude-code-codex-antigravity" +
  "?utm_source=x&utm_medium=cpc&utm_campaign=paid_harness_exp1" +
  "&utm_content=ptr_x_paid_1b_copy&utm_term=memory";

function makeAnchor(href) {
  return {
    nodeType: 1,
    tagName: "A",
    parentNode: null,
    attrs: { href },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attrs, name)
        ? this.attrs[name]
        : null;
    },
    setAttribute(name, value) {
      this.attrs[name] = String(value);
    },
  };
}

function load(pageUrl, anchors = []) {
  const location = new URL(pageUrl);
  const listeners = Object.create(null);
  const document = {
    readyState: "complete",
    addEventListener(type, fn) {
      (listeners[type] ||= []).push(fn);
    },
    querySelectorAll(selector) {
      return selector === "a[href]" ? anchors : [];
    },
  };
  const window = {
    location: {
      href: location.href,
      search: location.search,
      origin: location.origin,
    },
  };
  const sandbox = { window, document, URL, URLSearchParams };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(SOURCE, sandbox, { filename: SCRIPT });
  return { window, document, anchors, listeners, api: window.TortoiseUtmForward };
}

test("exposes the allowlist twin and does nothing on an organic landing", () => {
  const anchor = makeAnchor("https://app.premiselabs.co/auth?ref=ptr_blog_cta_top");
  const { api, anchors } = load("https://premiselabs.co/blog/x", [anchor]);
  assert.deepEqual([...api.UTM_KEYS], [
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
  ]);
  assert.equal(api.UTM_VALUE_MAX, 256);
  assert.deepEqual({ ...api.sanitizeUtm("") }, {});
  assert.equal(anchors[0].getAttribute("href"), "https://app.premiselabs.co/auth?ref=ptr_blog_cta_top");
});

test("paid visitor: incoming UTMs win over hardcoded CTA utm_* and ref survives", () => {
  // The legacy CTA's campaign/medium differ from the landing's on purpose: with
  // identical values a forwarder that skipped utm_campaign/utm_medium would
  // still satisfy the assertions below by leaving the hardcoded value in place.
  const cta =
    "https://app.premiselabs.co/auth?utm_source=blog&utm_medium=article" +
    "&utm_campaign=blog_cta_legacy&utm_content=ptr_blog_cta_bottom" +
    "&ref=ptr_blog_cta_bottom";
  const { anchors } = load(PAID_PAGE, [makeAnchor(cta)]);
  const href = anchors[0].getAttribute("href");
  const url = new URL(href);
  assert.equal(url.origin + url.pathname, "https://app.premiselabs.co/auth");
  assert.equal(url.searchParams.get("utm_source"), "x");
  assert.equal(url.searchParams.get("utm_medium"), "cpc");
  assert.equal(url.searchParams.get("utm_campaign"), "paid_harness_exp1");
  assert.equal(url.searchParams.get("utm_content"), "ptr_x_paid_1b_copy");
  assert.equal(url.searchParams.get("utm_term"), "memory");
  assert.equal(url.searchParams.get("ref"), "ptr_blog_cta_bottom");
});

test("a CTA carrying only ref= is never contaminated on an organic landing", () => {
  const cta = "https://app.premiselabs.co/auth?ref=ptr_blog_cta_top";
  const { anchors } = load("https://premiselabs.co/blog/x", [makeAnchor(cta)]);
  const url = new URL(anchors[0].getAttribute("href"));
  assert.equal(url.toString(), cta);
  for (const key of ["utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"]) {
    assert.equal(url.searchParams.get(key), null, `${key} must stay absent`);
  }
});

test("an organic landing leaves a hardcoded-utm CTA untouched", () => {
  // #13645 campaign tags and the pre-migration blog CTA: with no incoming
  // allowlisted UTM the forwarder must neither add nor strip any utm_*.
  const legacy =
    "https://app.premiselabs.co/auth?utm_source=blog&utm_medium=article" +
    "&utm_campaign=blog_cta_legacy&utm_content=ptr_blog_cta_bottom" +
    "&ref=ptr_blog_cta_bottom";
  const { anchors } = load("https://premiselabs.co/blog/x", [makeAnchor(legacy)]);
  assert.equal(anchors[0].getAttribute("href"), legacy);
});

test("root-relative /auth links stay root-relative and get the incoming set", () => {
  const { anchors } = load(
    "https://premiselabs.co/tortoise?utm_source=x&utm_campaign=launch",
    [makeAnchor("/auth")],
  );
  assert.equal(anchors[0].getAttribute("href"), "/auth?utm_source=x&utm_campaign=launch");
});

test("non-auth targets are left untouched", () => {
  const hrefs = [
    "/tortoise",
    "/blog?utm_source=x",
    "https://app.premiselabs.co/graphs?utm_source=x",
    "https://premiselabs.co/other?utm_source=x",
    "https://example.com/auth?utm_source=x",
    "http://app.premiselabs.co/auth?utm_source=x",
    "https://app.premiselabs.co:8443/auth?utm_source=x",
    "/authentic",
  ];
  const anchors = hrefs.map(makeAnchor);
  load(PAID_PAGE, anchors);
  hrefs.forEach((href, i) => {
    assert.equal(anchors[i].getAttribute("href"), href, href);
  });
});

test("only the allowlisted keys ride, bounded and vocabulary-checked", () => {
  const page =
    "https://premiselabs.co/blog/x?utm_source=" + "a".repeat(300) +
    "&utm_medium=bad%3Cscript%3E&utm_campaign=launch&utm_content=" +
    "&utm_term=ok_1&utm_bad=drop&ref=ptr_blog_cta_top";
  const anchor = makeAnchor("https://app.premiselabs.co/auth?utm_source=blog");
  load(page, [anchor]);
  const url = new URL(anchor.getAttribute("href"));
  assert.equal(url.searchParams.get("utm_source"), "a".repeat(256));
  assert.equal(url.searchParams.get("utm_medium"), null);
  assert.equal(url.searchParams.get("utm_campaign"), "launch");
  assert.equal(url.searchParams.get("utm_content"), null);
  assert.equal(url.searchParams.get("utm_term"), "ok_1");
  assert.equal(url.searchParams.get("utm_bad"), null);
  assert.equal(url.searchParams.get("ref"), null);
});

test("same-origin /auth is matched as the redirecting auth surface", () => {
  const { api } = load(PAID_PAGE);
  const origin = "https://premiselabs.co";
  const auth = (href) => api.decorateUrl(href, `${origin}/blog/x`, api.sanitizeUtm(new URL(PAID_PAGE).search), origin);
  assert.ok(auth("/auth"));
  assert.ok(auth("/auth/"));
  assert.ok(auth("/auth/start"));
  assert.ok(auth("https://app.premiselabs.co/auth?ref=x"));
  assert.equal(auth("/authz"), null);
  assert.equal(auth("/authentic"), null);
  assert.equal(auth("https://app.premiselabs.co/welcome"), null);
  assert.equal(auth("http://app.premiselabs.co/auth"), null);
  assert.equal(auth("https://app.premiselabs.co:8443/auth"), null);
  assert.equal(auth("http://premiselabs.co/auth"), null);
  assert.equal(auth("https://premiselabs.co:8443/auth"), null);
});

test("links rendered after load are decorated at click time", () => {
  const later = makeAnchor(
    "https://app.premiselabs.co/auth?utm_source=blog&utm_content=ptr_blog_cta_bottom",
  );
  const { listeners, api } = load(PAID_PAGE);
  assert.ok(listeners.click && listeners.click.length === 1);
  listeners.click[0]({ target: later });
  const url = new URL(later.getAttribute("href"));
  assert.equal(url.searchParams.get("utm_source"), "x");
  assert.equal(url.searchParams.get("utm_content"), "ptr_x_paid_1b_copy");
});

test("the decorator is cookie-less, storage-less and network-free", () => {
  // #528 / #736 / #17704: nothing may be persisted or sent before consent.
  // Comment spans are cut so a prose mention in the header cannot satisfy or
  // fail the check.
  const code = SOURCE.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
  for (const forbidden of [
    "document.cookie",
    "localStorage",
    "sessionStorage",
    "indexedDB",
    "fetch(",
    "XMLHttpRequest",
    "sendBeacon",
  ]) {
    assert.ok(!code.includes(forbidden), `utm-forward.js must not use ${forbidden}`);
  }
});
