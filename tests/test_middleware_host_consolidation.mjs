// The ONE marketing host (#11762) — behavioral tests for the middleware's
// redirect map, driven OFFLINE against the real `onRequest`.
//
// Run (Node >= 22.6):
//   node --experimental-strip-types tests/test_middleware_host_consolidation.mjs
//
// ⛔ WHY THIS EXISTS, and why it is not the Playwright suite.
// `tests/e2e/test_legal_pages.py` asserts the same routing through a browser
// against a dev server, but it is gated (RUN_LEGAL_E2E=1 + a DNS preflight for
// the product host), so on most lanes it SKIPS — and a skipped assertion cannot
// fail. This file constructs the Pages Function's context directly, so every
// row of the map is asserted on every run, with no server, no network and no
// gate. The two are complementary: the E2E suite proves the deployed host is
// correct, this proves the RULES are.
//
// The mock is deliberately minimal — `request.url`, the `host` header,
// `env.ASSETS.fetch` and `next()`. That is exactly the surface `onRequest`
// reads. ⛔ `env.ASSETS.fetch` RE-ENTERS the asset router, where the committed
// `website/_redirects` DOES apply (measured — `MEMORY.md` `[deploy]`), so this
// mock APPLIES the `.html` rules from the real file. That is not pedantry: an
// earlier cut of the middleware fetched `<page>.html`, five product pages are
// `_redirects` sources, and the rewrite answered 404 for every one of them —
// i.e. five browser-persistent 301s pointing at a 404. A mock that skipped
// `_redirects` was green through all of it. It cannot be now.
//
// ⛔ THE PROPERTY THIS FILE EXISTS FOR: one hop, never a chain.
// A 301 is browser-persistent and cannot be reclaimed by a later deploy, so a
// redirect may only ship when its target is a 200 in the SAME deploy. Every
// source URL below is therefore walked TWICE: the first response must be a
// single 3xx, and re-driving the middleware at the Location must answer 200.
// The asset server is mocked from the REAL committed `website/*.html` files, so
// "the target is a 200" is a claim about files that exist, not about a string.

import { onRequest } from "../website/functions/_middleware.ts";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join, sep } from "node:path";

const HERE = dirname(fileURLToPath(import.meta.url));
const WEBSITE = join(HERE, "..", "website");

// The product set, as the map below drives it. Kept in one place so a page added
// to the middleware without a row here is a visible omission rather than a silent gap.
const PRODUCT_PAGES = [
  "/docs", "/faq", "/security", "/self-hosted", "/license",
  "/design-partners-intro", "/investors",
];

const COMPANY = "premiselabs.co";
const PRODUCT = "tortoise.premiselabs.co";
const APP = "app.premiselabs.co";

let failures = 0;

function assert(cond, msg) {
  if (!cond) {
    failures += 1;
    console.error(`  ✗ ${msg}`);
  }
}

function assertEq(actual, expected, msg) {
  assert(
    actual === expected,
    `${msg} (expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)})`,
  );
}

// ── The asset server, mocked from the REAL committed files ────────────────
// `website/*.html` is what Pages serves from the project root. Deriving the set
// from disk (rather than listing it here) is what makes "the target is a 200"
// falsifiable: delete docs.html and the map's /tortoise/docs row reds.
const ROOT_HTML = new Set(
  readdirSync(WEBSITE)
    .filter((f) => f.endsWith(".html"))
    .map((f) => `/${f}`),
);

// …and the CRAWLER surface is served from root FILES too: `robots.txt` and the sitemaps
// are static assets, not pages, so no page branch in the middleware matches them. Derived
// from disk like `ROOT_HTML`, which means this suite reds on a row that is SERVED BUT NOT
// 301'd, or that 301s in a CHAIN — and NOT on a file that is DELETED: measured 2026-11-12,
// deleting `website/sitemap-product.xml` leaves this suite green (`pass 1, fail 0`) because
// the row disappears together with the file (#12097 review P3). That python-side pin
// (`test_the_retired_hosts_crawler_surface_covers_every_sitemap_in_the_tree`) was deleted
// with `tests/test_website_docs_consistency.py` by `#14948` (wave 2) and is RESTORED at
// `tests/test_website_sitemap_contract.py`, which compares the middleware's hand-kept set
// with the tree in BOTH directions (a missing row and a row for a file that is gone).
// ⛔ THE TWO ARE COMPLEMENTS, NOT DUPLICATES, and neither is "the only witness": this file
// drives the branch for every SERVED path, and is blind to the deletion direction (above);
// the python pin sees deletion, and cannot see whether a branch actually 301s.
// ⛔ `*.xml` IS NOT "A SITEMAP" — the predicate is the ROOT ELEMENT, mirroring
// `_is_sitemap_document` in `tests/test_website_sitemap_contract.py`. A plain root
// `feed.xml` is served, but it is not a crawler surface: keying the rows on the extension
// made the harness DEMAND a `CRAWLER_SURFACE` row for it, and adding that row then red the
// python pin with "301'd but not served (a 301 onto a 404)" — two guards disagreeing about
// a file that is genuinely there, so an RSS feed at the site root was unshippable
// (#11766 round 4). A file whose NAME claims to be a sitemap must still parse as one:
// `_is_sitemap_document` re-raises rather than skipping, because a truncated sitemap that
// crawlers are sent is exactly the "a sitemap that does not work" class #11615 closes.
const SITEMAP_ROOTS = new Set(["urlset", "sitemapindex"]);

// The ROOT element, and nothing else: the XML declaration and COMMENTS are stripped first,
// then the first element tag is read. ⛔ A SUBSTRING TEST IS NOT THIS PREDICATE —
// `/<(urlset|sitemapindex)/.test(source)` classified a root RSS feed as a sitemap whenever
// its text merely NAMED the element (a comment documenting the sitemap shape is enough), so
// the harness demanded a `CRAWLER_SURFACE` row for a feed and the python pin then called
// that row "a 301 onto a 404". Measured (#11766 round 4): a `feed-probe.xml` whose comment
// contained `<urlset>` reded this suite with 3 failures while the python suite stayed green
// — the same two-guards-disagreeing defect, one level down.
function sitemapRoot(name) {
  const source = readFileSync(join(WEBSITE, name), "utf8")
    .replace(/<\?[\s\S]*?\?>/g, "")
    .replace(/<!--[\s\S]*?-->/g, "")
    .trim();
  const tag = /^<([A-Za-z_][\w:.-]*)/.exec(source);
  return tag ? tag[1].toLowerCase().replace(/^.*:/, "") : "";
}

function isSitemapDocument(name) {
  const isSitemap = SITEMAP_ROOTS.has(sitemapRoot(name));
  if (!isSitemap && name.includes("sitemap")) {
    throw new Error(
      `website/${name} claims to be a sitemap but its root element is ` +
        `<${sitemapRoot(name) || "none"}>, not <urlset>/<sitemapindex>`,
    );
  }
  return isSitemap;
}

const ROOT_ASSETS = new Set([
  ...readdirSync(WEBSITE)
    .filter((f) => f.endsWith(".xml") && isSitemapDocument(f))
    .map((f) => `/${f}`),
  "/robots.txt",
  // Agent-native discovery root files (#15902): served from the same root, so
  // they leave the retired host in one hop like the crawler surface.
  ...["llms.txt", "llms-full.txt", "setup.md", ".well-known/mcp.json"]
    .filter((f) => existsSync(join(WEBSITE, f)))
    .map((f) => `/${f}`),
]);

// …and a sitemap can be a PAGES FUNCTION rather than a file (`/blog/sitemap.xml` is
// `functions/blog/sitemap.xml.ts`). Derived from the tree so a NEW one is held to the
// crawler-surface rule the moment it lands: a Function sitemap has no root file, so a
// hand-kept row would miss it and the retired host would answer it with a 200 whose
// `<loc>`s are on the marketing host (#11766 round 3 — measured: adding
// `functions/events/sitemap.xml.ts` left every suite green).
const FUNCTION_SITEMAPS = new Set(
  readdirSync(join(WEBSITE, "functions"), { recursive: true })
    .map((p) => String(p).split(sep).join("/"))
    .filter((p) => p.endsWith("sitemap.xml.ts"))
    .map((p) => `/${p.slice(0, -".ts".length)}`),
);

// The two layers BELOW the middleware that a bare asset mock would get wrong,
// modelled explicitly so the pass-through assertions are about reality:
//   • Pages Functions — `/blog` and `/blog/*` are served by
//     `website/functions/blog/[[path]].ts`, so they are 200s, not files.
//   • `worksite/_redirects` — the retired Spanish privacy alias answers 301 on
//     ANY host, and the `.html` duplicate rules apply to an ASSET FETCH too. Both
//     are read from the REAL committed file, so adding or removing a rule changes
//     this harness rather than silently diverging from it.
const isBlogFunction = (pathname) => pathname === "/blog" || pathname.startsWith("/blog/");

// Parse the committed `_redirects` for single-hop 301 rules (the only shape this
// project uses). Anything this harness cannot model is a hard failure, not a skip.
const COMMITTED_REDIRECTS = (() => {
  const text = readFileSync(join(WEBSITE, "_redirects"), "utf8");
  const rules = new Map();
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const parts = line.split(/\s+/);
    if (parts.length !== 3 || parts[2] !== "301") {
      throw new Error("_redirects rule this harness cannot model: " + raw);
    }
    rules.set(parts[0], parts[1]);
  }
  return rules;
})();

// The asset router: `_redirects` first (YES, even for an ASSETS.fetch), then
// Pages' pretty-URL resolution of `/x` to `/x.html`, then the file itself.
async function assetsFetch(assetUrl) {
  const { pathname } = new URL(assetUrl);
  if (COMMITTED_REDIRECTS.has(pathname)) {
    // A 3xx is NOT an asset — the caller must treat this as a miss, exactly as
    // `website/apps/dashboard/functions/admin/[[path]].ts` does.
    return new Response(null, { status: 301, headers: { Location: COMMITTED_REDIRECTS.get(pathname) } });
  }
  if (ROOT_ASSETS.has(pathname)) {
    return new Response(`asset:${pathname}`, { status: 200 });
  }
  if (ROOT_HTML.has(pathname)) {
    return new Response(`<html data-asset="${pathname}"></html>`, { status: 200 });
  }
  if (ROOT_HTML.has(`${pathname}.html`)) {
    return new Response(`<html data-asset="${pathname}.html"></html>`, { status: 200 });
  }
  return new Response("Not Found", { status: 404 });
}

function ctx(urlStr, method = "GET") {
  const u = new URL(urlStr);
  return {
    request: {
      url: urlStr,
      method,
      headers: new Headers({ host: u.host }),
    },
    env: { ASSETS: { fetch: assetsFetch } },
    // The platform's fallthrough after the middleware calls next():
    // _redirects first, then Functions, then a `.html`-less path serving
    // `path + ".html"`, then the root's index.html, then 404.
    next: async () => {
      if (COMMITTED_REDIRECTS.has(u.pathname)) {
        return new Response(null, {
          status: 301,
          headers: { Location: `${u.origin}${COMMITTED_REDIRECTS.get(u.pathname)}` },
        });
      }
      // ⛔ ORDER: a SITEMAP Function is checked BEFORE the blog Function, because
      // `/blog/sitemap.xml` matches BOTH (`isBlogFunction` is `startsWith("/blog/")`).
      // Blog-first answers today's only Function sitemap with an HTML body, so the sitemap
      // branch below never models it and the comment claiming this half is covered
      // behaviourally would be overstating it for the one case it exists for (#11766 review).
      if (FUNCTION_SITEMAPS.has(u.pathname)) {
        return new Response(`<urlset data-function="sitemap"></urlset>`, { status: 200 });
      }
      if (isBlogFunction(u.pathname)) {
        return new Response(`<html data-function="blog"></html>`, { status: 200 });
      }
      // ⛔ `/contact`'s form posts to `functions/contact/submit.ts`, which is a Pages
      // FUNCTION and so resolves ABOVE the asset router. Its contract is TWO-branch
      // (`submit.ts:392-399`): `OPTIONS` answers **204** with `Allow: POST, OPTIONS`
      // (the CORS preflight), and every OTHER non-POST method is refused with **405**.
      // Modelled faithfully on both — ⛔ "refuses every method but POST with 405"
      // would be false for `OPTIONS`, the very method its own `Allow` names, and a mock
      // that 405'd the preflight would let a later CORS arm here encode a behaviour the
      // Function does not have (review finding, cycle 2).
      //
      // Modelled AT ALL because (review finding, cycle 1) without this branch
      // `/contact/submit` fell through to this router's bare 404 and the arm below only
      // asserted "not a 301/302" — i.e. it was green over an endpoint nothing served,
      // proving "un-redirected" while its comment claimed "reached".
      if (u.pathname === "/contact/submit") {
        const allow = { Allow: "POST, OPTIONS" };
        return method === "OPTIONS"
          ? new Response(null, { status: 204, headers: allow })
          : new Response("method_not_allowed", { status: 405, headers: allow });
      }
      if (u.pathname === "/") {
        return new Response(`<html data-asset="/index.html"></html>`, { status: 200 });
      }
      if (ROOT_ASSETS.has(u.pathname)) {
        return new Response(`asset:${u.pathname}`, { status: 200 });
      }
      if (ROOT_HTML.has(u.pathname) || ROOT_HTML.has(`${u.pathname}.html`)) {
        return new Response(`<html data-asset="${u.pathname}"></html>`, { status: 200 });
      }
      return new Response("Not Found", { status: 404 });
    },
  };
}

async function hit(urlStr, method = "GET") {
  const res = await onRequest(ctx(urlStr, method));
  return { status: res.status, location: res.headers.get("location") };
}

// Drive a source URL and assert it is a SINGLE 3xx onto a 200 (or onto an
// explicitly-allowed external origin, for the app-origin handoffs).
async function assertOneHop(src, { expectStatus = 301, expectLocation = null, external = false } = {}) {
  const first = await hit(src);
  assertEq(first.status, expectStatus, `${src} answers ${expectStatus}`);
  if (expectLocation !== null) {
    assertEq(first.location, expectLocation, `${src} redirects to the declared target`);
  }
  if (!first.location) {
    assert(true && false, `${src} answered a 3xx with NO Location`);
    return;
  }
  const locHost = new URL(first.location).host;
  if (external) {
    // The app origin is a SEPARATE Pages project (`tortoise-dashboard`); this
    // mock cannot answer for it, so the assertion is that we hand off to it in
    // exactly ONE hop rather than chaining through our own host.
    assertEq(locHost, APP, `${src} hands off to the app origin in one hop`);
    return;
  }
  assertEq(locHost, COMPANY, `${src} lands on the company host (the one marketing host)`);
  const second = await hit(first.location);
  assert(
    second.status !== 301 && second.status !== 302,
    `${src} → ${first.location} is a CHAIN (second hop ${second.status} ${second.location ?? ""})`,
  );
  assertEq(second.status, 200, `${src} → ${first.location} lands on a 200`);
}

// ── The map, row by row (#11762) ───────────────────────────────────────────
//   tortoise.premiselabs.co/                      → premiselabs.co/tortoise
//   tortoise.premiselabs.co/{docs,faq,self-hosted,security}
//                                                 → premiselabs.co/tortoise/…
//   tortoise.premiselabs.co/license               → premiselabs.co/tortoise/license
//   tortoise.premiselabs.co/{privacy,dpa,tos}     → premiselabs.co/…
//   tortoise.premiselabs.co/contact               → premiselabs.co/contact  (#13636)
//   tortoise.premiselabs.co/blog/*                → premiselabs.co/blog/*
{
  const productRows = [
    ["/", "/tortoise"],
    ["/product", "/tortoise"],
    ["/product.html", "/tortoise"],
    ["/index.html", "/tortoise"],
    ["/docs", "/tortoise/docs"],
    ["/docs.html", "/tortoise/docs"],
    ["/faq", "/tortoise/faq"],
    ["/self-hosted", "/tortoise/self-hosted"],
    ["/security", "/tortoise/security"],
    ["/license", "/tortoise/license"],
    ["/license.html", "/tortoise/license"],
    ["/design-partners-intro", "/tortoise/design-partners-intro"],
    ["/investors", "/tortoise/investors"],
  ];
  for (const [from, to] of productRows) {
    await assertOneHop(`https://${PRODUCT}${from}`, {
      expectLocation: `https://${COMPANY}${to}`,
    });
  }

  // The legal pages land at the company ROOT — they govern the business, not
  // the product. This split is the whole reason #11762's child 1 precedes the
  // children that move files.
  for (const [from, to] of [
    ["/privacy", "/privacy"],
    ["/privacy.html", "/privacy"],
    ["/tos", "/tos"],
    ["/dpa", "/dpa"],
  ]) {
    await assertOneHop(`https://${PRODUCT}${from}`, {
      expectLocation: `https://${COMPANY}${to}`,
    });
  }

  // ⛔ `/contact` IS A COMPANY PAGE AT THE ROOT (#13636) — and this row is the one
  // that was MISSING, not one that existed and did not fire. `website/_redirects`
  // carries `/contact/` and `/contact.html` → `/contact` HOST-AGNOSTICALLY (those
  // collapse SPELLINGS; they do not move a page between hosts), so with no branch
  // in `_middleware.ts` `/contact` fell through to `context.next()` and Pages served
  // `website/contact.html` with a 200 on BOTH hosts — measured live, the last
  // marketing document left on two addresses after #11762. Every sibling row in the
  // loops above fired because it was a member of a set; this one was in no set.
  //
  // ALL THREE SPELLINGS, one hop each — and the trailing-slash arm is WHY the row is
  // keyed on the middleware's own slash-stripped `path`: without that, `/contact/`
  // would take `_redirects`' same-host 301 onto `/contact` and then this hop, which
  // is the two-hop chain `assertOneHop` exists to refuse.
  const contactRows = ["/contact", "/contact.html", "/contact/"];
  for (const from of contactRows) {
    await assertOneHop(`https://${PRODUCT}${from}`, {
      expectLocation: `https://${COMPANY}/contact`,
    });
  }
  // ⛔ AND THE SET CANNOT GROW SILENTLY. Those rows are hand-kept, so a member added
  // to `CONTACT_AT_ROOT` without a row here would be a behaviour change with no
  // assertion over it — the silent-gap class. So the rows are compared with the
  // POPULATION (the literal in the middleware) instead of trusted, the same shape as
  // the crawler-surface pin in `tests/test_website_sitemap_contract.py`. Mutation-
  // measured: adding `"/contact-us"` to the set reds here and nowhere else.
  const contactSet = new Set(
    (
      /const CONTACT_AT_ROOT = new Set\(\[(.*?)\]\)/s.exec(
        readFileSync(join(WEBSITE, "functions", "_middleware.ts"), "utf8"),
      )?.[1] ?? ""
    )
      .match(/"[^"]+"/g)
      ?.map((s) => s.slice(1, -1)) ?? [],
  );
  assert(
    contactSet.size > 0,
    "CONTACT_AT_ROOT is no longer a `new Set([...])` literal this harness can read — " +
      "re-derive the contact rows by hand rather than letting this comparison pass empty",
  );
  for (const member of contactSet) {
    assert(
      contactRows.includes(member),
      `${member} is in CONTACT_AT_ROOT but has no row above — add the row (this arm ` +
        `exists so an edit to the set cannot change behaviour with no assertion over it)`,
    );
  }
  // ⛔ AND IT IS EXACT-PATH KEYED, which is the constraint the row must keep: the
  // contact form posts to `/contact/submit` (`website/functions/contact/submit.ts`),
  // so a PREFIX row (`path.startsWith("/contact")`) would answer a POST with a 301 —
  // the browser re-issues it as a GET and the message body is gone. Asserted on the
  // path alone (this harness drives GET), because a 3xx here is the defect whatever
  // the method: the endpoint must be reached, not redirected. Mutation-measured —
  // swapping the membership test for `path.startsWith("/contact")` reds THIS arm
  // while every other row in the map stays green.
  for (const from of ["/contact/submit"]) {
    const { status, location } = await hit(`https://${PRODUCT}${from}`);
    assert(
      status !== 301 && status !== 302,
      `${from} on the product host must NOT be redirected — a 301 turns the POST into ` +
        `a GET and drops the body (got ${status})`,
    );
    assertEq(location, null, `${from} emits no Location`);
    // ⛔ AND IT MUST BE REACHED, not merely un-redirected (review finding, cycle 1).
    // The mock answers the Function as `submit.ts` does for a non-POST, so a 405 is
    // positive evidence the request ARRIVED. Without this the arm was green on the
    // mock's bare 404 — "not a 3xx" over an endpoint nothing served, which is the
    // silent-gap shape this whole file exists to refuse.
    assertEq(
      status,
      405,
      `${from} must be REACHED — the Function answers a GET with 405 (POST only), so ` +
        `anything else means the request never arrived`,
    );
    // ⛔ AND THE CORS PREFLIGHT MUST BE REACHED TOO, with the Function's OWN status —
    // `OPTIONS` is the one method `Allow` names besides POST, and `submit.ts:392-396`
    // answers it 204 rather than 405 (review finding, cycle 2). A redirect here breaks
    // the preflight the form's cross-origin POST depends on just as surely as a 301 on
    // the POST does.
    const preflight = await hit(`https://${PRODUCT}${from}`, "OPTIONS");
    assertEq(
      preflight.status,
      204,
      `${from} preflight (OPTIONS) must be REACHED — the Function answers 204 ` +
        `(\`Allow: POST, OPTIONS\`), so anything else means it was intercepted`,
    );
    assertEq(preflight.location, null, `${from} preflight emits no Location`);
  }

  // ⛔ `/tortoise-for-product-teams` IS THE SECOND ROOT-LEVEL COMPANY PAGE (#13645),
  // and it is the row `ROOT_PAGE` in `_middleware.ts` exists for. It is NOT a
  // `PRODUCT_PAGES` member (that set 301s its members UNDER the prefix, which would
  // send the canonical URL to `/tortoise/tortoise-for-product-teams`, a 404) and NOT
  // a `PRODUCT_ROOT` asset (that maps onto `/tortoise`). The shared Pages project
  // serves every static asset on BOTH hosts, so without the row the retired product
  // host answers a second 200 copy of this document — measured here: with the
  // `ROOT_PAGE` branch deleted, `/tortoise-for-product-teams` on the product host
  // falls to `next()` and the asset router answers **200**, which is why this block
  // has to drive the row rather than assume it.
  //
  // ALL THREE SPELLINGS, one hop each. The trailing-slash arm is the interesting one:
  // `website/_redirects` carries `/tortoise-for-product-teams/` →
  // `/tortoise-for-product-teams` HOST-AGNOSTICALLY, so without the middleware's
  // slash-stripped `path` that request would take the same-host 301 and THEN this
  // cross-host hop — the two-hop chain `assertOneHop` exists to refuse.
  const rootPageRows = [
    "/tortoise-for-product-teams",
    "/tortoise-for-product-teams.html",
    "/tortoise-for-product-teams/",
  ];
  for (const from of rootPageRows) {
    await assertOneHop(`https://${PRODUCT}${from}`, {
      expectLocation: `https://${COMPANY}/tortoise-for-product-teams`,
    });
  }
  // ⛔ AND THE SET CANNOT GROW SILENTLY — the same arm, for the same reason, as
  // `CONTACT_AT_ROOT` above. These rows are hand-kept, so a member added to
  // `ROOT_PAGE` without a row here would be a behaviour change with no assertion
  // over it. Compared against the middleware's own literal rather than trusted.
  const rootPageSet = new Set(
    (
      /const ROOT_PAGE = new Set\(\[(.*?)\]\)/s.exec(
        readFileSync(join(WEBSITE, "functions", "_middleware.ts"), "utf8"),
      )?.[1] ?? ""
    )
      .match(/"[^"]+"/g)
      ?.map((s) => s.slice(1, -1)) ?? [],
  );
  assert(
    rootPageSet.size > 0,
    "ROOT_PAGE is no longer a `new Set([...])` literal this harness can read — " +
      "re-derive the root-page rows by hand rather than letting this comparison pass empty",
  );
  for (const member of rootPageSet) {
    assert(
      rootPageRows.includes(member),
      `${member} is in ROOT_PAGE but has no row above — add the row (this arm ` +
        `exists so an edit to the set cannot change behaviour with no assertion over it)`,
    );
  }
  // ⛔ AND IT IS EXACT-PATH KEYED, like `CONTACT_AT_ROOT` and for a related reason:
  // `path.replace(/\.html$/, "")` on a PREFIX match would forward an arbitrary suffix
  // to the company host — a 301 onto a 404, the class this file already refuses for
  // `/tortoise/nope` below. So an unknown child path must stay a 404 on the product
  // host. Swapping the membership test for `path.startsWith("/tortoise-for-product-teams")`
  // reds THIS arm while every other row in the map stays green.
  for (const from of ["/tortoise-for-product-teams/nope"]) {
    const { status, location } = await hit(`https://${PRODUCT}${from}`);
    assertEq(status, 404, `${from} is a 404 on the product host, never a 301 onto a 404`);
    assertEq(location, null, `${from} on the product host emits no Location`);
  }
  // ⛔ AND THE OTHER HOST'S HALF: the committed `website/_redirects` twins. The arms
  // above walk the PRODUCT host, where `ROOT_PAGE` answers BEFORE the asset router
  // ever reads `_redirects` — so none of them can see the two rows this page's
  // spellings actually depend on. Measured on the head before this arm existed:
  // retarget `/tortoise-for-product-teams.html` to `/nowhere-at-all` in `_redirects`
  // and every arm above (and this whole suite) stayed GREEN, while the COMPANY host
  // answered a browser-persistent 301 onto a 404. That is the mutant the first
  // fix missed — only the product-host walk was added, so nothing could see it —
  // and with this arm it reds.
  //
  // Derived from `ROOT_PAGE` + the committed file rather than listed here, for the same
  // reason as the population arm above: a new member must bring its twins, and a twin
  // must keep a row AND land on the canonical 200 in the same deploy.
  const rootPageCanonical = [
    ...new Set([...rootPageSet].map((m) => m.replace(/\.html$/, "").replace(/\/$/, ""))),
  ];
  for (const canonical of rootPageCanonical) {
    for (const twin of [`${canonical}.html`, `${canonical}/`]) {
      assert(
        COMMITTED_REDIRECTS.has(twin),
        `website/_redirects has no row for ${twin} — the canonical form is ` +
          `${canonical}, so this spelling is a second indexable 200 on the company host ` +
          `(the duplicate address #11762 removed for every other page)`,
      );
      await assertOneHop(`https://${COMPANY}${twin}`, {
        expectLocation: `https://${COMPANY}${canonical}`,
      });
    }
  }

  // ⛔ THE CRAWLER SURFACE IS NOT A PAGE (#11766). `robots.txt` and the sitemaps are root
  // ASSETS, so without an explicit branch the retired host falls through to the asset
  // router and answers 200 with a sitemap index whose <loc>s are all on the marketing
  // host — an index naming sitemaps off its own site, which the Sitemaps protocol forbids
  // (a subdomain is the spec's own counterexample). Measured on the live site before this
  // branch existed: `tortoise.premiselabs.co/sitemap.xml` → 200. The alias maps straight
  // to the index in ONE hop rather than chaining through the company host's `_redirects`.
  //
  // ⛔ DERIVED FROM THE TREE, not a hand-kept list (round 3). Every root sitemap DOCUMENT
  // (root element, not extension — see `isSitemapDocument`), `robots.txt`, and every
  // Function-served sitemap must leave the retired host in ONE hop; a page branch does not
  // catch them, because they are not pages. The static half is the SAME population
  // `tests/test_website_sitemap_contract.py` compares its served set against (both use
  // `_is_sitemap_document`'s predicate); the Function half is the one that list cannot
  // express.
  for (const from of [...ROOT_ASSETS, ...FUNCTION_SITEMAPS].sort()) {
    await assertOneHop(`https://${PRODUCT}${from}`, {
      expectLocation: `https://${COMPANY}${from}`,
    });
  }
  // `/sitemap_index.xml` is a CONVENTION, not a file: it maps straight onto the index in
  // one hop rather than chaining through the company host's own `_redirects` row.
  await assertOneHop(`https://${PRODUCT}/sitemap_index.xml`, {
    expectLocation: `https://${COMPANY}/sitemap.xml`,
  });

  // ⛔ `/index` IS THE SAME ASSET AS `/index.html` ON THE RETIRED HOST, and is 301'd there.
  // Pages' pretty-URL resolution serves `website/index.html` for `/index`, so leaving it out
  // answered a 200 copy of the COMPANY homepage on the retired host while `/index.html` 301'd
  // — measured (#11766 round 4). One-hop row rather than a member of the canonical loop below,
  // because the target is the product root, not a `/tortoise/<page>`.
  //
  // ⛔ The COMPANY host's `/index` is the surviving twin and is a RECORDED RESIDUAL, not a fix
  // here: redirecting it makes `_in_scope_pages()` drop `website/index.html` from the blog
  // guard's pinned page set (measured — `test_blog_guard_covers_every_served_indexable_page`
  // red on `missing=['index.html']` before `#14948` wave 2 deleted that suite, which leaves
  // this a RECORDED residual with no witness), because that derivation reads served-ness off the `/index`
  // route while `index.html` is really served at `/`. Fixing it means teaching that derivation
  // first; see `website/website_architecture.md` §6.5. Asserting it here without the rule would
  // be a red no author could clear.
  await assertOneHop(`https://${PRODUCT}/index`, {
    expectLocation: `https://${COMPANY}/tortoise`,
  });

  // ⛔ The product host must hand off the CANONICAL form in ONE hop. Forwarding
  // the raw path chains (`/tortoise/docs.html` -> `.../tortoise/docs.html` ->
  // `.../tortoise/docs`) and turns an unknown path into a 301 onto a 404 — and
  // both hosts derive the canonical form from ONE helper so they cannot drift.
  for (const [from, to] of [
    ["/tortoise/docs.html", "/tortoise/docs"],
    ["/tortoise//docs", "/tortoise/docs"],
    ["/tortoise/docs/", "/tortoise/docs"],
  ]) {
    await assertOneHop(`https://${PRODUCT}${from}`, {
      expectLocation: `https://${COMPANY}${to}`,
    });
  }
  for (const from of ["/tortoise/nope", "/tortoise/index"]) {
    const { status, location } = await hit(`https://${PRODUCT}${from}`);
    assertEq(status, 404, `${from} on the product host is a 404, never a 301 onto a 404`);
    assertEq(location, null, `${from} on the product host emits no Location`);
  }

  // The blog prefix keeps its exact-prefix semantics: /blogpost and /blog-extra
  // must NOT match (E2E-7), so they stay un-redirected on the product host.
  for (const from of ["/blog", "/blog/", "/blog/types-of-agent-memory"]) {
    const { status, location } = await hit(`https://${PRODUCT}${from}`);
    assertEq(status, 301, `${from} on the product host is redirected`);
    assert(location?.startsWith(`https://${COMPANY}/blog`), `${from} lands on the company blog`);
  }
  for (const from of ["/blogpost", "/blog-extra"]) {
    const { status } = await hit(`https://${PRODUCT}${from}`);
    assert(
      status !== 301 && status !== 302,
      `${from} is NOT caught by the blog prefix rule (exact prefix only) — got ${status}`,
    );
  }
}

// ── The company host IS the site now ──────────────────────────────────────
{
  for (const p of ["/", "/blog", "/blog/types-of-agent-memory", "/privacy", "/tos", "/dpa", "/contact"]) {
    const { status } = await hit(`https://${COMPANY}${p}`);
    assertEq(status, 200, `company ${p} is SERVED here, not redirected off-host`);
  }
  // The retired route is answered by the committed `_redirects` (→ /privacy),
  // which this middleware must not pre-empt with a cross-host hop: the 301 the
  // client sees must be SAME-HOST, so the canonical host is named once and the
  // terminal URL is /privacy on this host.
  const retired = await hit(`https://${COMPANY}/aviso-privacidad`);
  assertEq(retired.status, 301, "company /aviso-privacidad passes through to _redirects");
  assertEq(
    new URL(retired.location).host,
    COMPANY,
    "the retired alias consolidates SAME-HOST through _redirects (no cross-host hop)",
  );
  assertEq(new URL(retired.location).pathname, "/privacy", "…onto /privacy");
}

// ── The product URL is SERVED, so every 301 above lands on a 200 ──────────
{
  const rows = [
    ["/tortoise", "/product.html"],
    ["/tortoise/docs", "/docs.html"],
    ["/tortoise/faq", "/faq.html"],
    ["/tortoise/self-hosted", "/self-hosted.html"],
    ["/tortoise/security", "/security.html"],
    ["/tortoise/license", "/license.html"],
    ["/tortoise/investors", "/investors.html"],
    ["/tortoise/design-partners-intro", "/design-partners-intro.html"],
  ];
  for (const [from, asset] of rows) {
    const res = await onRequest(ctx(`https://${COMPANY}${from}`));
    assertEq(res.status, 200, `company ${from} is SERVED (rewrite), not redirected`);
    const body = await res.text();
    assert(
      body.includes(`data-asset="${asset}"`),
      `company ${from} serves ${asset} (got ${body.slice(0, 40)})`,
    );
  }
  // ⛔ ONE URL PER PAGE INSIDE THE PREFIX TOO. `.html`, a trailing slash and a
  // doubled slash are all the same document; serving them alongside the canonical
  // form is four indexable copies of one page, and `_redirects` cannot collapse
  // them because this rewrite returns before the static rules run. Each must be a
  // single 301 onto the canonical form — which is itself a 200 in this deploy.
  for (const [from, to] of [
    ["/tortoise/", "/tortoise"],
    ["/tortoise/docs.html", "/tortoise/docs"],
    ["/tortoise/docs/", "/tortoise/docs"],
    ["/tortoise//docs", "/tortoise/docs"],
    ["/tortoise/investors.html", "/tortoise/investors"],
  ]) {
    const res = await onRequest(ctx(`https://${COMPANY}${from}`));
    assertEq(res.status, 301, `${from} canonicalises (one hop), it is not a second 200`);
    assertEq(res.headers.get("location"), `https://${COMPANY}${to}`, `${from} → ${to}`);
    const landed = await onRequest(ctx(res.headers.get("location")));
    assertEq(landed.status, 200, `${from}'s canonical form is a 200 in the same deploy`);
  }

  // A prefix match must not turn into a wildcard 200: an unknown product page
  // is a 404, never a redirect onto a 404.
  const missing = await onRequest(ctx(`https://${COMPANY}/tortoise/nope`));
  assertEq(missing.status, 404, "an unknown /tortoise/* path is a 404, not a 200 or a redirect");

  // ⛔ THE PREFIX IS NOT A WILDCARD. Only the product set is servable under it —
  // otherwise `/tortoise/index` answers the COMPANY homepage at a product URL and
  // `/tortoise/product` is a second URL for the product page, both 200. That is
  // the duplicate-canonical condition the whole change exists to remove, and the
  // `/tortoise/nope` row above does NOT discriminate it (`nope` is not a file).
  for (const from of ["/tortoise/index", "/tortoise/contact", "/tortoise/product", "/tortoise/privacy"]) {
    const res = await onRequest(ctx(`https://${COMPANY}${from}`));
    assertEq(
      res.status,
      404,
      `${from} must NOT resolve — only the product set (${[...PRODUCT_PAGES].join(", ")}) is servable under the prefix`,
    );
  }
}

// ── The app origin's pinned decisions survive the host move ────────────────
// #4054 / #4171 / #4409: these are HOST-INDEPENDENT branches and the product
// host's 301 must not pre-empt them.
{
  for (const host of [PRODUCT, COMPANY]) {
    await assertOneHop(`https://${host}/signin`, { external: true });
    await assertOneHop(`https://${host}/signin.html`, { external: true });
  }
  const auth = await hit(`https://${PRODUCT}/auth`);
  assertEq(auth.status, 301, "product /auth keeps its grandfathered 301");
  assertEq(auth.location, `https://${APP}/auth`, "product /auth still goes to the APP origin");

  const admin = await hit(`https://${PRODUCT}/admin`);
  assertEq(admin.status, 302, "product /admin keeps its 302 (#4409 — a NEW branch is 302)");
  assertEq(admin.location, `https://${APP}/admin`, "product /admin still goes to the APP origin");
}

// ── /blog/api/* is NEVER redirected (a POST must not become a GET) ────────
{
  for (const host of [PRODUCT, COMPANY]) {
    const { status } = await hit(`https://${host}/blog/api/session`);
    assertEq(status, 200, `${host}/blog/api/* is not redirected on ${host}`);
  }
}

// ── The retired privacy alias is ONE hop onto a canonical-host 200 ─────────
{
  await assertOneHop(`https://${PRODUCT}/aviso-privacidad`, {
    expectLocation: `https://${COMPANY}/privacy`,
  });
}

// ── Previews and local dev keep the pass-through ──────────────────────────
// The legal E2E suite runs against `wrangler pages dev` (host 127.0.0.1) and
// depends on the tortoise-only pages answering 200 there; previews stay
// navigable and are never indexed.
{
  for (const host of ["127.0.0.1:8788", "feat-x.premise-labs.pages.dev"]) {
    for (const p of ["/docs", "/privacy", "/blog"]) {
      const { status } = await hit(`http://${host}${p}`);
      assertEq(status, 200, `${host}${p} passes through (dev/preview)`);
    }
    // …and the product URL is exercisable there too, which is what lets the
    // E2E suite cover the rewrite without a production DNS preflight.
    const prod = await onRequest(ctx(`http://${host}/tortoise/docs`));
    assertEq(prod.status, 200, `${host}/tortoise/docs is served on dev/preview too`);
  }
}

// ── A stray OAuth code is still refused, and still BEFORE any branch ──────
// #10088: the refusal sits above the host blocks because those branches carry
// the query string into a `Location`. The host move must not change that.
{
  const code = "?code=50605f24-15a1-40f0-8e86-f3722cccce13";
  for (const host of [PRODUCT, COMPANY]) {
    const { status, location } = await hit(`https://${host}/docs${code}`);
    assertEq(status, 400, `${host}/docs with a stray code is REFUSED, not redirected`);
    assertEq(location, null, `${host}/docs with a stray code emits no Location (code cannot travel)`);
  }
  // /tortoise is not an exempt surface either — it renders a page.
  const under = await hit(`https://${COMPANY}/tortoise/docs${code}`);
  assertEq(under.status, 400, "the new product prefix is not an exempt surface for a stray code");
}

console.log("");
if (failures > 0) {
  console.error(`${failures} host-consolidation assertion(s) failed`);
  process.exitCode = 1;
} else {
  console.log("all host-consolidation assertions passed");
}
