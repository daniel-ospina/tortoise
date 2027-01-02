// Shared blog rendering helpers — used by functions/blog/[[path]].ts.
// Not routed (underscore-prefixed helper file). ZERO-DEPENDENCY: a compact,
// safety-first markdown renderer (escape everything; emit only allowlisted
// tags) — keeps the site's deploy pipeline dependency-free (no functions
// node_modules, no wrangler bundling, no nanoid/esbuild issues).
//
// Env bindings required (Pages Function environment variables):
//   SUPABASE_URL       e.g. https://ybetwichurajbfswfeqa.supabase.co
//   SUPABASE_ANON_KEY  public anon key (client-safe — public reads only)
// Local dev: wrangler pages dev reads .env / .dev.vars

import { RELAXED_CSP } from "../_shared/security-headers.ts";
import { unescapeMd } from "./_shared/md-escape.ts";
import { createAnchorAllocator } from "./_shared/slug.ts";
import { parseVideoMarker, videoObjectJsonLd, type VideoRef } from "./_shared/video.ts";

// ── Types ──────────────────────────────────────────────────────────────────
export interface BlogPost {
  id: string;
  slug: string;
  title: string;
  body: string; // markdown
  excerpt: string | null;
  cover_image_url: string | null;
  tags: string[];
  author: string | null;
  // NULL = no avatar; the byline renders the NAME ALONE (see authorBylineHtml).
  author_image_url: string | null;
  meta_title: string | null;
  meta_description: string | null;
  published_at: string | null;
  updated_at: string;
}

export interface Env {
  SUPABASE_URL?: string;
  SUPABASE_ANON_KEY?: string;
  SUPABASE_SERVICE_ROLE_KEY?: string; // Pages Function secret — server-side only (agent API, admin)
  OPENROUTER_API_KEY?: string; // Pages Function secret — AI generation (#1861/#1863), server-side only
  CF_API_TOKEN?: string; // Pages Function secret — edge-cache purge (#1865), server-side only
  CF_ZONE_ID?: string; // Pages Function secret — edge-cache purge (#1865), server-side only
  ASSETS: { fetch: (req: Request | string) => Promise<Response> };
}

// ⛔ THE BLOG'S CANONICAL ORIGIN, AND THE ONLY PLACE IT IS WRITTEN (#11765).
//
// It flipped from `tortoise.premiselabs.co` to `premiselabs.co` because the blog
// is content marketing and belongs on the company domain (epic #11762, owner
// decision 2026-11-10). The PATH does not change — `/blog` stays `/blog` — so
// this constant is the whole behavioural delta: canonical, `og:url`, the three
// JSON-LD graphs, the blog sitemap's `loc`s, the feed's `link`/`guid`/`atom:link`,
// the edge-purge URLs, the IndexNow `host`/`urlList`, and the agent API's `url`
// all derive from it. Nothing reaches the head from the request origin: the
// Function reads `new URL(request.url)` for the PATH only, so a request on the
// retired host still renders canonical URLs on this one.
//
// Compile-time on purpose — deliberately NOT an `Env` binding. A per-deploy
// runtime canonical is the drift this constant exists to prevent, and it would
// make the same page emit two different canonicals depending on the deploy.
export const SITE_URL = "https://premiselabs.co";

/**
 * Hosts that used to be a site origin and are now a PERMANENT 301 to `SITE_URL`
 * (#11762 decision: `tortoise.premiselabs.co` is never deleted, it redirects).
 *
 * ⛔ Why a list and not "any stored origin": see `normaliseRetiredHostUrl`.
 */
export const RETIRED_SITE_HOSTS: readonly string[] = ["tortoise.premiselabs.co"];

/**
 * Map a STORED absolute URL's host onto `SITE_URL` when — and only when — it names
 * a retired host. The path (and query/hash) is preserved verbatim.
 *
 * ⛔ WHY THIS EXISTS AT ALL, INSTEAD OF A DATA MIGRATION (owner decision on
 * #11765). `blog_posts.author_image_url` carries the retired host in every
 * published row, and the writers that put it there (the agent API's insert
 * default, the console's editor prefill, two backfill migrations) all still
 * write it. A Supabase migration could rewrite the rows we can count — the six
 * published ones — and silently miss drafts and archived rows, which are RLS- or
 * status-invisible, and would then emit a redirecting host inside
 * `BlogPosting.author.image`: structured data consumed by machines that never
 * show a 404 to a human. Normalising at RENDER covers every row that exists,
 * every row that is a draft, and every row an older admin build writes; it needs
 * no production write, so it cannot half-succeed; and it is reversible by
 * reverting a commit. The column keeps whatever the author typed, which keeps it
 * honest about its own history.
 *
 * ⛔ WHY IT IS SCOPED TO RETIRED HOSTS AND NOT "rewrite every origin". These are
 * AUTHOR-SUPPLIED URLs: a `gravatar`/company-CDN avatar or a cover on another
 * project's origin is a perfectly valid value. Rewriting such an origin onto
 * `SITE_URL` would point it at a path we do not serve — a 404 in the byline and
 * inside structured data, which is the exact silent failure the render-time
 * decision is meant to remove. So an unrecognised host is left untouched.
 *
 * A value that is not an absolute URL is returned unchanged, so the callers' own
 * `validUrl` scheme check remains the one gate (`javascript:`, `data:` and
 * protocol-relative values are still dropped there, not here).
 */
export function normaliseRetiredHostUrl(u: string | null | undefined): string | null {
  if (!u) return null;
  let parsed: URL;
  try {
    parsed = new URL(u);
  } catch {
    return u;
  }
  if (!RETIRED_SITE_HOSTS.includes(parsed.hostname)) return u;
  const site = new URL(SITE_URL);
  parsed.protocol = site.protocol;
  parsed.host = site.host;
  return parsed.toString();
}

// The link-preview card every coverless blog surface falls back to — the index,
// tag pages, and a post whose cover_image_url is NULL. It is the SAME 1200x630
// card the static pages use (`website/assets/og-tortoise.jpg`, an author-supplied
// image with the wordmark and the product line on it), served from the site root,
// so there is one card to keep and no second artwork to drift from it.
//
// ⛔ It replaces `/blog/og-image.png`, which was a 4.6 KB PLACEHOLDER — two
// colours, 99.2% flat background, a bare accent rule, no wordmark and no text.
// Dimensions are all a guard could see, so it sat there looking like a card while
// a real link preview would have rendered an empty dark block. Deleted rather than
// fixed: the same 1200x630 image measures 411,673 B as PNG (sips) against 94,066 B
// as the JPEG that already exists.
// `website/assets/` is classified `public` for the upload, and the card's own file
// is asserted to be a non-trivial JPEG by tests/test_blog_seo_meta.mjs.
export const DEFAULT_OG_IMAGE = `${SITE_URL}/assets/og-tortoise.jpg`;
export const DEFAULT_OG_IMAGE_WIDTH = 1200;
export const DEFAULT_OG_IMAGE_HEIGHT = 630;
// The authored card is a JPEG; a post cover's format is whatever the author
// uploaded, so `image:type` is declared for the default card only — the same rule
// as the dimensions.
export const DEFAULT_OG_IMAGE_TYPE = "image/jpeg";

/**
 * The article author — ONE name, four places that must agree (#1383): this
 * constant (the SSR renderer's fallback), the `author` column DEFAULT
 * (migration 20261021000001), the agent API's insert default, and
 * `DEFAULT_AUTHOR` in website/apps/blog-admin/src/lib/blog-api.ts.
 *
 * They must agree because a fallback that differs from the DB default prints two
 * different names for the same post depending on which path wrote it — which is
 * how every post shipped as the anonymous 'Tortoise team' with no way to tell.
 */
export const DEFAULT_AUTHOR = "Daniel Ospina";

/** The shipped author avatar (website/blog/author-daniel-ospina.jpg, 400×400, 26,742 B). */
export const DEFAULT_AUTHOR_IMAGE_URL = `${SITE_URL}/blog/author-daniel-ospina.jpg`;

export const SLUG_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/; // shared with the agent API (#1795)
export const HSTS = { "Strict-Transport-Security": "max-age=31536000; includeSubDomains" };

export function escapeHtml(s: string): string {
  return s
    .replace(/[\x00-\x08\x0B\x0C\x0E-\x1F]/g, "") // strip XML-invalid control chars (whole-feed blast radius)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// https/http absolute URLs only — blocks javascript:, data:, protocol-relative.
export function validUrl(u: string): boolean {
  try {
    const p = new URL(u);
    return p.protocol === "https:" || p.protocol === "http:";
  } catch {
    return false;
  }
}

/**
 * A safe `href` for an author-written link (#8313).
 *
 * `validUrl` correctly rejects `javascript:`/`data:`/`//host`, but it ALSO
 * rejected every RELATIVE reference — so `[another post](/blog/foo)` and
 * `[jump](#a-heading)` were both rewritten to a literal `"#"`, silently: the
 * stored markdown was right, the CMS showed the right link, and only the
 * rendered HTML was wrong. Internal linking is how a hub-and-spoke content set
 * works at all, so this was a live defect for the SEO engine.
 *
 * The fix accepts a same-origin RELATIVE reference while keeping the scheme
 * rejection intact — the two are different jobs and only the second was wrong.
 * Anything carrying a scheme must still be http(s), which is what stops
 * `javascript:` and `data:`. Protocol-relative (`//host`) is rejected because it
 * inherits the page scheme and points off-origin, which is not "relative" here.
 *
 * Backslashes are path separators to WHATWG URL parsing for special schemes, so
 * a backslash-escaped `//host` resolves off-origin exactly like `//host` while
 * failing a literal `startsWith("//")`. A raw backslash has no place in a URL
 * (a real one is percent-encoded), so the whole class is rejected — fail-closed,
 * and it cannot be mislabelled as same-origin (#8379 finding 1).
 */
export function validHref(href: string): boolean {
  const h = href.trim();
  if (!h) return false;
  // Reject backslashes BEFORE anything else: `\/\/host` and `\\host` are the
  // same off-origin reference as `//host` to a browser, and a backslash-prefixed
  // form passes the literal `startsWith("//")` test below.
  if (h.includes("\\")) return false;
  // Protocol-relative: off-origin, and not what an author means by "relative".
  if (h.startsWith("//")) return false;
  // Carries a scheme? Then it must be http(s) — the original security property.
  if (/^[a-z][a-z0-9+.-]*:/i.test(h)) return validUrl(h);
  // No scheme: an in-page fragment, an absolute path, or a relative path.
  // Reject control characters and whitespace, which have no business in an href
  // and are a common smuggling vector.
  return !/[\u0000-\u001f\u007f\s]/.test(h);
}

// Cover URLs embedded in CSS style attributes — stricter: scheme-checked AND
// no quotes/parens/spaces (escapeHtml cannot protect a CSS url('...') string
// from quote-decoding; validated here before embedding).
export function validCoverUrl(u: string): boolean {
  return validUrl(u) && /^https?:\/\/[^\s"'()<>]+$/i.test(u);
}

// ── Supabase REST (anon — published-only reads are RLS-gated) ──────────────
function supabaseBase(env: Env): string {
  if (!env.SUPABASE_URL) throw new Error("SUPABASE_URL not configured");
  return `${env.SUPABASE_URL}/rest/v1`;
}

function rqlHeaders(env: Env): Record<string, string> {
  const key = env.SUPABASE_ANON_KEY ?? "";
  return { apikey: key, Authorization: `Bearer ${key}`, Accept: "application/json" };
}

const POST_COLS =
  "id,slug,title,body,excerpt,cover_image_url,tags,author,author_image_url,meta_title,meta_description,published_at,updated_at";

/**
 * The render-time seam for STORED URLs (#11765): every row the blog renders passes
 * through here, so no template has to remember the rule.
 *
 * ⛔ WHY THE SEAM IS AT THE ROW SOURCE AND NOT PER TEMPLATE. `cover_image_url` reaches
 * the page by four different routes — `og:image` through `headHtml`, `image` through
 * `blogPostingJsonLd`, the index card's `style="background-image:url('…')"` (which goes
 * STRAIGHT from the row and passes no helper at all) and the article hero's escaped
 * `<img src>` — and `author_image_url` by two more (the byline and
 * `BlogPosting.author.image`). A per-template rule is six chances to miss one, and a
 * missed one is invisible: the page still renders, it just names a host that 301s.
 * Normalising the row means a NEW template is covered by default.
 *
 * The helpers keep their own call as well (`authorBylineHtml`, `authorJsonLd`,
 * `headHtml`, `blogPostingJsonLd`): they are exported and can be called with a row that
 * never went through this seam, and the map is idempotent — normalising a normalised URL
 * is a no-op — so the second pass costs one host comparison and removes the ordering
 * question entirely.
 */
function normaliseStoredUrls(r: BlogPost): BlogPost {
  return {
    ...r,
    tags: r.tags ?? [],
    author_image_url: normaliseRetiredHostUrl(r.author_image_url),
    cover_image_url: normaliseRetiredHostUrl(r.cover_image_url),
  };
}

export async function fetchPublishedPosts(env: Env): Promise<BlogPost[]> {
  // Index does NOT need body — omit it (no N+1, no 100KB/post over-fetch).
  const cols = POST_COLS.replace(",body", "");
  const url = `${supabaseBase(env)}/blog_posts?select=${encodeURIComponent(cols)}` +
    `&status=eq.published&hold_for_review=eq.false&order=published_at.desc`;
  const res = await fetch(url, { headers: rqlHeaders(env) });
  if (!res.ok) throw new Error(`supabase ${res.status}`);
  const rows = (await res.json()) as BlogPost[];
  return rows.map(normaliseStoredUrls);
}

export async function fetchPostBySlug(env: Env, slug: string): Promise<BlogPost | null> {
  const url = `${supabaseBase(env)}/blog_posts?select=${encodeURIComponent(POST_COLS)}` +
    `&slug=eq.${encodeURIComponent(slug)}&status=eq.published&hold_for_review=eq.false&limit=1`;
  const res = await fetch(url, { headers: rqlHeaders(env) });
  if (!res.ok) throw new Error(`supabase ${res.status}`);
  const rows = (await res.json()) as BlogPost[];
  return rows[0] ? normaliseStoredUrls(rows[0]) : null;
}

// ── Markdown → HTML (zero-dep, escape-first — plan §6 markdown contract) ───
// Supported subset: h2/h3/h4, p, ul/ol/li, blockquote, pre/code, inline
// strong/em/code, links, images, tables, hr. ALL text content is escaped;
// only allowlisted tags are emitted; href/src validated https/http.

// CommonMark backslash escapes (#4481) now live in `_shared/md-escape.ts` so the
// body renderer and the video-marker parser share ONE rule (#8379 finding 1).

// Nesting depth for inline spans (#1385) — bold → link → em with one level of
// slack. See `inline()` for why this stays linear.
const MAX_INLINE_DEPTH = 3;

/** True when `text[index]` is preceded by an odd run of backslashes (escaped). */
function isEscaped(text: string, index: number): boolean {
  let n = 0;
  for (let i = index - 1; i >= 0 && text[i] === "\\"; i--) n++;
  return n % 2 === 1;
}

function inline(text: string, depth = 0): string {
  // Bounded quantifiers: catastrophic backtracking on attacker input is a CPU
  // DoS on the edge function (verified: 100K "[" → 16.8s before bounding, 100ms
  // after). Link/image content capped at 200 chars, href/src at 300.
  // Span content is escape-aware — `(?:\.|[^\\*\n])` consumes a backslash pair
  // OR a char that cannot start one, never both, so each position has exactly
  // one parse and the bounded repetition stays linear (a class that also
  // matched `\` would make the alternation ambiguous and the run exponential).
  //
  // #1385 — the TOP-LEVEL alternation is unchanged. Nesting (`[**bold**](url)`,
  // which used to emit the label's asterisks literally) is handled by
  // re-parsing a span's CONTENT, not by widening the pattern: a new pattern
  // would have to re-earn the anti-ReDoS bound above, and re-earning it is how
  // the 16.8s regression gets reintroduced. Recursion is depth-capped
  // (`MAX_INLINE_DEPTH`) and only ever runs on content the regex already
  // isolated (≤200 chars), so sibling spans are disjoint and one nesting level
  // costs O(len): the whole render is O(MAX_INLINE_DEPTH · len).
  //
  // #1602 — the LINK's label content gained exactly ONE alternative, and it is
  // an IMAGE TOKEN, not a new nesting level. `[![alt](src)](href)` was mangled
  // because a label ends at the first `]`, and that `]` belongs to the image:
  // the link alternative matched label `![alt` with href `src` (the image's
  // src), leaking the alt as literal text and the real destination as the
  // tail. Consuming `![…](…)` as a unit is what puts the boundary back where
  // CommonMark puts it, and the label is then re-parsed by `nested()` like any
  // other span content, so the image renders inside the anchor.
  //
  // The alternative is DISJOINT from the plain-char alternative by first
  // character — the image starts `![`, the char class excludes `!`, and a bare
  // `!` is admitted only by `!(?!\[)` — so each position still has exactly one
  // parse and the bounded repetition stays linear (the property the paragraph
  // above pins). The bound is now `{0,200}` UNITS where one unit may be a whole
  // image (≤506 chars: 200 alt + 300 url + syntax), i.e. a label is bounded by
  // 200·506 ≈ 101 KB of *input*, still linear and still capped — a label
  // containing one image with a 300-char src is the realistic case, and it is
  // the case that was broken.
  const re =
    /(`[^`]+`)|(\*\*(?:\\.|[^\\*\n]){1,200}\*\*)|(\*(?:\\.|[^\\*\n]){1,200}\*)|(!\[((?:\\.|[^\\\]\n]){0,200})\]\(([^)\s]{1,300})\))|(\[((?:!\[(?:\\.|[^\\\]\n]){0,200}\]\([^)\s]{1,300}\)|\\.|[^\\!\]\n]|!(?!\[)){0,200})\]\(([^)\s]{1,300})\))/g;
  // A span's content is inline MARKDOWN, not text — parse it so nested spans
  // survive. At the depth cap the content degrades to escaped text, never to
  // a half-open tag.
  const nested = (raw: string): string =>
    depth < MAX_INLINE_DEPTH ? inline(raw, depth + 1) : escapeHtml(unescapeMd(raw));
  let out = "";
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    // An escaped delimiter is literal text, not markup: leave it to the plain
    // text path (which unescapes) and resume scanning one char in.
    if (isEscaped(text, m.index)) {
      re.lastIndex = m.index + 1;
      continue;
    }
    out += escapeHtml(unescapeMd(text.slice(last, m.index)));
    if (m[1] !== undefined) {
      // Code spans are verbatim in CommonMark — backslash escapes do NOT apply.
      out += `<code>${escapeHtml(m[1].slice(1, -1))}</code>`;
    } else if (m[2] !== undefined) {
      out += `<strong>${nested(m[2].slice(2, -2))}</strong>`;
    } else if (m[3] !== undefined) {
      out += `<em>${nested(m[3].slice(1, -1))}</em>`;
    } else if (m[4] !== undefined) {
      const src = m[6] ?? "";
      const safeSrc = validUrl(src) ? escapeHtml(src) : "";
      // `alt` lands in an ATTRIBUTE, so it is text and never markup — it must
      // not go through `nested()`, which would emit tags into the attribute.
      out += `<img src="${safeSrc}" alt="${escapeHtml(unescapeMd(m[5] ?? ""))}">`;
    } else if (m[7] !== undefined) {
      const href = m[9] ?? "";
      // Validate first, then emit only what was validated. A backslash form of
      // `//host` is the same off-origin reference to a browser, so it is
      // REJECTED by `validHref` — and a rejected reference never gets the
      // external shape, whatever it looks like (#8379 finding 1).
      const accepted = validHref(href);
      const safeHref = accepted ? escapeHtml(href.trim()) : "#";
      // An INTERNAL link (relative/fragment) opens in the same tab and needs no
      // `noopener`; an off-site absolute link keeps the hard-won `_blank` +
      // `noopener`. Previously every link was treated as external (#8313).
      const external = accepted && /^https?:\/\//i.test(href.trim());
      // The link label is inline markdown (a URL is not): `[**x**](u)` is a
      // bold link. A label may now contain an IMAGE token (#1602 — its `]` is
      // consumed by the image, so it cannot end the label) but still never a
      // nested `<a>`: a link starts `[`, which the label admits only as a plain
      // char, so the next `]` closes the label anyway. An `<a>` inside an `<a>`
      // is therefore still unrepresentable, not merely unlikely.
      out += external
        ? `<a href="${safeHref}" target="_blank" rel="noopener">${nested(m[8] ?? "")}</a>`
        : `<a href="${safeHref}">${nested(m[8] ?? "")}</a>`;
    }
    last = re.lastIndex;
  }
  out += escapeHtml(unescapeMd(text.slice(last)));
  return out;
}

/**
 * Render a callout body as blocks: prose paragraphs plus real lists. The body
 * is a blockquote's lines with the `>` prefix already stripped, so a `-`/`1.`
 * run becomes a <ul>/<ol> instead of one run-on paragraph. Runs of non-list
 * lines stay a single paragraph (spaces joined), matching the previous shape.
 */
function renderCalloutBody(lines: string[]): string {
  const parts: string[] = [];
  let buf: string[] = [];
  const flush = (): void => {
    if (buf.length) parts.push(`<p>${inline(buf.join(" "))}</p>`);
    buf = [];
  };
  let i = 0;
  while (i < lines.length) {
    if (/^[-*]\s+/.test(lines[i])) {
      flush();
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^[-*]\s+/, ""));
        i++;
      }
      parts.push(`<ul>${items.map((it) => `<li>${inline(it)}</li>`).join("")}</ul>`);
      continue;
    }
    if (/^\d+\.\s+/.test(lines[i])) {
      flush();
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\d+\.\s+/, ""));
        i++;
      }
      parts.push(`<ol>${items.map((it) => `<li>${inline(it)}</li>`).join("")}</ol>`);
      continue;
    }
    buf.push(lines[i]);
    i++;
  }
  flush();
  return parts.join("");
}

// ── Headings, table of contents, callouts ──────────────────────────────────
// A heading gets a stable `id` so an in-article table of contents (and a shared
// deep link) has a real target. The slug is derived from the heading's TEXT, so
// it never depends on surrounding markup, and it is restricted to [a-z0-9-] —
// the only characters that may appear in an unescaped HTML attribute.

const HEADING_SLUG_MAX = 80;

/**
 * Markdown → plain text (for slugs, TOC labels and FAQ questions).
 *
 * Derived from the RENDERER, not a second hand-rolled stripper: `inline()` is
 * the sole authority on what a heading shows, so running it and stripping the
 * allowlisted tags yields exactly the text the reader sees. A second stripper
 * drifted on every construct `inline()` treats as literal — underscores
 * (`snake_case` → `snakecase`), tildes (`~~old~~` → `old`), and backslash-
 * escaped delimiters (`\*fair use\*` → `fair use`) — and it deleted a heading's
 * leading list marker (`## 3. Hybrid retrieval` → `Hybrid retrieval`), which the
 * heading body keeps. One classifier, so the label/id/question cannot diverge.
 */
function plainText(md: string): string {
  return htmlToText(inline(md));
}

/**
 * Plain text of a markdown fragment, derived from the renderer itself: render
 * with the SAME block/inline logic the page uses, then strip the allowlisted
 * tags and decode the entities `escapeHtml()` emitted. This is what keeps
 * `FAQPage.acceptedAnswer.text` byte-equal to the visible answer — a second
 * hand-rolled stripper is what let the two drift.
 */
function markdownToText(md: string): string {
  return htmlToText(renderMarkdown(md));
}

/** HTML → text for an already-rendered fragment (see `markdownToText`). */
function htmlToText(html: string): string {
  return html
    // A callout's label is chrome (its own styled heading), not answer text.
    .replace(/<p class="callout-label">[\s\S]*?<\/p>/g, " ")
    // An image contributes its alt text, the same rule the renderer applies to
    // a heading label.
    .replace(/<img[^>]*\balt="([^"]*)"[^>]*>/g, " $1 ")
    .replace(/<[^>]*>/g, " ")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&#39;/g, "'")
    .replace(/&quot;/g, '"')
    .replace(/&amp;/g, "&")
    .replace(/\s+/g, " ")
    .trim();
}

/** Heading text → URL-safe anchor id. Empty results fall back to "section". */
function slugifyHeading(md: string): string {
  const slug = plainText(md)
    .toLowerCase()
    .replace(/&/g, " and ")
    .replace(/['\u2019]/g, "") // apostrophes vanish: isn't → isnt
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, HEADING_SLUG_MAX)
    .replace(/-+$/g, "");
  return slug || "section";
}

// GitHub-style alerts: `> [!ANSWER]` / `[!NOTE]` / `[!TIP]` / `[!WARNING]`.
// TipTap backslash-escapes the brackets, so the pattern tolerates `\[`.
const MD_ALERT_RE = /^\\?\[!(\w+)\\?\]\s*(.*)$/;
const MD_ALERTS: Record<string, { slug: string; label: string }> = {
  ANSWER: { slug: "answer", label: "Quick answer" },
  KEY: { slug: "key", label: "Key takeaways" },
  TAKEAWAY: { slug: "key", label: "Key takeaways" },
  TAKEAWAYS: { slug: "key", label: "Key takeaways" },
  NOTE: { slug: "note", label: "Note" },
  TIP: { slug: "tip", label: "Tip" },
  IMPORTANT: { slug: "important", label: "Important" },
  WARNING: { slug: "warning", label: "Warning" },
};

// Table-of-contents placeholder. Replaced after every heading is known, so the
// list can never drift from the headings it points at.
const MD_TOC_RE = /^\\?\[\\?\[\s*toc\s*\\?\]\\?\]$/i;

// ── House style (#8310; the `[[toc]]`/anchors dependency is #8291) ──────────
// The house-style templates write a table of contents as a `**Table of contents**`
// paragraph followed by a numbered list, and the answer box as a
// `> **Quick answer:** …` blockquote. Recognising those two shapes means a body
// that already carries them gains real links and a styled answer box with NO body
// edit. (The two live articles do NOT carry them yet — verified 0 occurrences on
// both pages; this makes the renderer ready for when their bodies are written.)
//
// That matters because the CMS has no revision history and no read path
// (`tortoise#8002`): rewriting a body to introduce the `[[toc]]` / `[!ANSWER]`
// markers would be an unrecoverable write performed blind. Recognising the shape
// is also strictly better than a body edit — a hand-written list can DRIFT from
// the headings it names, whereas the generated one cannot.
// The marker is the BOLDED line itself, matched on the RAW source. Matching
// `plainText(line)` was too loose: it also equalled "Table of contents" for an
// authored `[Table of contents](#x)` link, an image, or the tail line of a
// wrapped paragraph — and intercepting those deletes authored content. Anchoring
// on the bold spelling accepts TipTap's escaped `\*\*…\*\*` form too. `:?`
// tolerates the `**Table of contents:**` spelling.
const MD_HOUSE_TOC_RE = /^(?:\\?\*\\?\*|__)\s*table of contents\s*:?\s*(?:\\?\*\\?\*|__)$/i;
// `> **Quick answer:** …`. The colon is REQUIRED — it is what bounds the label,
// so `> Quick answers are hard.` / `> Quick answerable claims.` stay prose. The
// closing bold delimiter is bound to the opening one by backreference AND
// consumed in EXACTLY ONE position — either before the colon (`**Quick answer**:`)
// or after it (`**Quick answer:**`), never both. Allowing it in both positions
// let the second copy reach past the colon and eat a BODY-leading `**` / `__`,
// amputating the body's first word and leaking a stray delimiter:
// `> **Quick answer**: **Bold** start.` published as `Bold** start.`. See the
// colon-outside-bold regression cases in `tests/test_blog_markdown.mjs`.
const MD_HOUSE_ANSWER_RE =
  /^\s*(?:(\\?\*\\?\*|__)\s*quick answer\s*\1\s*:|(\\?\*\\?\*|__)\s*quick answer\s*:\s*\2\s*|quick answer\s*:)\s*/i;

/**
 * A fenced-code delimiter line. ONE definition, used by every body scan below
 * (`renderMarkdown`, `hasPublishedH2`, `extractFaq`, `extractVideo`): when two of
 * them keep their own fence rule the embed, the structured data and the table of
 * contents disagree about what is code. Measured on a 1–3 space indented fence
 * (valid CommonMark — the shape a list item produces): `renderMarkdown` emitted a
 * live iframe while `extractVideo` skipped it, so the page shipped a video with
 * no `VideoObject` (#8379 finding 4).
 *
 * Up to three spaces of indent, per CommonMark; four or more is an indented code
 * block, where a ``` is literal.
 */
function isFenceLine(line: string): boolean {
  return /^ {0,3}```/.test(line);
}

/**
 * Whether the body publishes at least one LEVEL-2 heading. The generated nav is
 * level-2-only, so this decides whether a house-style marker has a replacement
 * at all — without one the marker and its list must stay ordinary content rather
 * than be deleted in exchange for nothing. Fenced code blocks are skipped via
 * the SAME predicate `renderMarkdown` uses, so this cannot disagree with it.
 *
 * `#{1,2}` — not `##` — because the renderer DEMOTES a single `#` to `<h2>`
 * (#1385, the post title owns the page's only <h1>), so a body written with
 * `#` sections also emits level-2 headings and therefore also gets a nav.
 * Matching only `##` here would leave such a body's house-style marker
 * unreplaced while `renderMarkdown` had a TOC to put there.
 */
function hasPublishedH2(lines: string[]): boolean {
  let inFence = false;
  for (const line of lines) {
    if (isFenceLine(line)) {
      inFence = !inFence;
      continue;
    }
    if (!inFence && /^#{1,2}\s/.test(line)) return true;
  }
  return false;
}

/**
 * Advance past the author's hand-written table-of-contents list, from its first
 * item, to the first line that is not part of it. Loose (blank-separated) items
 * of the SAME marker type and indented nested items are consumed — stopping at
 * the first contiguous run would leave the tail behind as a stray list — and
 * blank lines between same-type items are crossed with no upper bound. It does
 * NOT follow a wrapped item's continuation line: the renderer continues no list
 * that way, so the region ends there exactly as every other list branch would
 * end it.
 *
 * Membership is bounded by the FIRST item's marker type: a top-level item of
 * the other type begins a SEPARATE list (so does the renderer — its ordered
 * branch stops at `-`, its bullet branch stops at `1.`), and consuming it with
 * the TOC would silently delete authored content the marker never claimed.
 * Returns the index of the first line after the region.
 */
function consumeTocList(lines: string[], start: number): number {
  const kind = (s: string): "ordered" | "bullet" | null =>
    /^\s*\d+\.\s+/.test(s) ? "ordered" : /^\s*[-*]\s+/.test(s) ? "bullet" : null;
  const indent = (s: string): number => /^\s*/.exec(s)?.[0].length ?? 0;
  const firstKind = kind(lines[start]);
  const firstIndent = indent(lines[start]);
  // Same marker type (top level or nested), or a nested item of the other type.
  const belongs = (s: string): boolean => {
    const k = kind(s);
    return k !== null && (k === firstKind || indent(s) > firstIndent);
  };
  let i = start;
  while (i < lines.length) {
    if (belongs(lines[i])) {
      i++;
      continue;
    }
    if (lines[i].trim() === "") {
      let k = i;
      while (k < lines.length && lines[k].trim() === "") k++;
      if (k < lines.length && belongs(lines[k])) {
        i = k;
        continue;
      }
    }
    break;
  }
  return i;
}

export function renderMarkdown(markdown: string): string {
  const paragraphBuf: string[] = []; // per-render buffer (no cross-render leakage)
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  const out: string[] = [];
  const tocEntries: { level: number; id: string; text: string }[] = [];
  // Every `[[toc]]` placeholder / house-style marker position, spliced once the
  // headings are known. A LIST, not a scalar: with two markers a scalar
  // overwrote the first position, which then stayed `""` and its TOC vanished.
  const tocIndices: number[] = [];
  // The generated nav is H2-only, so a body with no H2 has nothing to put in
  // place of a marker + list. Gating on this keeps the author's own label and
  // list rendered as ordinary content instead of silently deleting them.
  const hasH2 = hasPublishedH2(lines);
  // Set when a house-style TOC marker is followed by its list; the generated nav
  // replaces that list, and the flag is consumed by the whole list region.
  let skipListAfterToc = false;
  let i = 0;

  // Duplicate headings get `-1`, `-2`, … allocated against the ids ALREADY
  // ISSUED — not just the base's own counter, or `A`, `A`, `A 1` both take
  // `a-1`. Every id stays unique and stable. The allocator RESUMES each base's
  // suffix cursor, so a body that repeats one heading thousands of times stays
  // linear rather than rescanning from `-1` on every duplicate (≈23 s at 8 000
  // headings — see `_shared/slug.ts`).
  const uniqueSlug = createAnchorAllocator();

  const flushPara = (buf: string[]): void => {
    if (buf.length) out.push(`<p>${inline(buf.join("\n"))}</p>`);
    buf.length = 0;
  };

  while (i < lines.length) {
    const line = lines[i];

    // Video embed (#7751). Intercepted BEFORE the link/paragraph branches so
    // the marker is never rendered as literal text; an unrecognised payload
    // falls through and stays ordinary content, exactly like an unknown
    // `[!X]` alert degrades to a blockquote. The iframe `src` is CONSTRUCTED
    // from a provider-validated id (see _shared/video.ts), never taken from the
    // author's URL, so no off-site or `javascript:` frame can reach the page.
    const videoMarker = MD_VIDEO_RE.exec(line.trim());
    if (videoMarker) {
      const payload = videoMarker[1].replace(/\\?\]\\?\]\s*$/, "").trim();
      const ref = payload ? parseVideoMarker(payload) : null;
      if (ref) {
        flushPara(paragraphBuf);
        out.push(
          `<figure class="video-embed"><iframe src="${escapeHtml(ref.embedUrl)}" ` +
            `title="${escapeHtml(ref.title ?? "Video")}" loading="lazy" ` +
            `allow="accelerometer; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" ` +
            `referrerpolicy="strict-origin-when-cross-origin" allowfullscreen></iframe></figure>`,
        );
        i++;
        continue;
      }
    }

    // Table-of-contents placeholder (filled in once every heading is known)
    if (MD_TOC_RE.test(line.trim())) {
      flushPara(paragraphBuf);
      tocIndices.push(out.length);
      out.push("");
      i++;
      continue;
    }

    // House-style table of contents: the marker paragraph, dropped, and the
    // numbered list beneath it, replaced by the generated nav. Only fires when a
    // list actually FOLLOWS and there is an H2 to build the nav from — a stray
    // sentence reading "Table of contents" (or a body with no H2) stays ordinary
    // content. It must also START a block: markdown does not break a paragraph at
    // a newline, so a bolded TAIL line of a wrapped paragraph is a continuation,
    // not its own paragraph — intercepting it split the paragraph and ate the
    // list beneath it.
    if (hasH2 && paragraphBuf.length === 0 && MD_HOUSE_TOC_RE.test(line.trim())) {
      let lookahead = i + 1;
      while (lookahead < lines.length && lines[lookahead].trim() === "") lookahead++;
      if (lookahead < lines.length && /^(\d+\.|[-*])\s+/.test(lines[lookahead])) {
        flushPara(paragraphBuf);
        tocIndices.push(out.length);
        out.push("");
        skipListAfterToc = true;
        i++;
        continue;
      }
    }

    // Fenced code block
    if (isFenceLine(line)) {
      const lang = line.trim().slice(3).trim();
      const buf: string[] = [];
      i++;
      while (i < lines.length && !isFenceLine(lines[i])) {
        buf.push(lines[i]);
        i++;
      }
      i++; // skip closing fence
      out.push(`<pre><code${lang ? ` class="language-${escapeHtml(lang)}"` : ""}>${escapeHtml(buf.join("\n"))}</code></pre>`);
      continue;
    }

    // Heading. `#{2,4}` missed a single `#`, which then fell through to the
    // paragraph path and rendered its marker as literal text (#1385). The post
    // page already emits the post TITLE as its only <h1>, so a body `#` is
    // demoted to <h2> (the standard CMS treatment) rather than becoming a
    // second <h1> — an SEO defect. `#` and `##` therefore share a level;
    // `###`/`####` keep theirs, so existing posts that use `##` render exactly
    // as before (and keep their TOC depth).
    const h = /^(#{1,4})\s+(.*)$/.exec(line);
    if (h) {
      flushPara(paragraphBuf);
      const level = Math.max(h[1].length, 2);
      const text = h[2];
      const id = uniqueSlug(slugifyHeading(text));
      // The TOC label is PLAIN TEXT (markdown stripped), like the slug. Inline
      // markup here would nest an <a> inside the TOC's <a> (invalid HTML — a
      // browser closes the outer one) or inject an <img>.
      tocEntries.push({ level, id, text: plainText(text) });
      out.push(`<h${level} id="${escapeHtml(id)}">${inline(text)}</h${level}>`);
      i++;
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(line)) {
      flushPara(paragraphBuf);
      const buf: string[] = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        buf.push(lines[i].replace(/^>\s?/, ""));
        i++;
      }
      const firstLine = buf[0] ?? "";
      const alert = MD_ALERT_RE.exec(firstLine);
      // House style: `> **Quick answer:** …` — the answer box the published
      // articles already use, recognised without a body edit (see
      // MD_HOUSE_ANSWER_RE). The label is dropped from the body because the
      // callout renders its own.
      const houseAnswer = alert ? null : MD_HOUSE_ANSWER_RE.exec(firstLine);
      const kind = alert
        ? MD_ALERTS[alert[1].toUpperCase()]
        : houseAnswer
          ? MD_ALERTS.ANSWER
          : undefined;
      if (kind && alert) {
        const bodyLines = [alert[2], ...buf.slice(1)].map((s) => s.trim()).filter(Boolean);
        out.push(
          `<aside class="callout callout-${kind.slug}">` +
            `<p class="callout-label">${escapeHtml(kind.label)}</p>` +
            renderCalloutBody(bodyLines) +
            `</aside>`,
        );
      } else if (kind && houseAnswer) {
        const bodyLines = [firstLine.slice(houseAnswer[0].length), ...buf.slice(1)]
          .map((s) => s.trim())
          .filter(Boolean);
        out.push(
          `<aside class="callout callout-${kind.slug}">` +
            `<p class="callout-label">${escapeHtml(kind.label)}</p>` +
            renderCalloutBody(bodyLines) +
            `</aside>`,
        );
      } else {
        out.push(`<blockquote>${inline(buf.join(" "))}</blockquote>`);
      }
      continue;
    }

    // Unordered list
    if (/^[-*]\s+/.test(line)) {
      flushPara(paragraphBuf);
      if (skipListAfterToc) {
        skipListAfterToc = false; // the generated nav replaces this whole list
        i = consumeTocList(lines, i);
        continue;
      }
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^[-*]\s+/, ""));
        i++;
      }
      out.push(`<ul>${items.map((it) => `<li>${inline(it)}</li>`).join("")}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(line)) {
      flushPara(paragraphBuf);
      if (skipListAfterToc) {
        skipListAfterToc = false; // the generated nav replaces this whole list
        i = consumeTocList(lines, i);
        continue;
      }
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\d+\.\s+/, ""));
        i++;
      }
      out.push(`<ol>${items.map((it) => `<li>${inline(it)}</li>`).join("")}</ol>`);
      continue;
    }

    // Table (consecutive | rows; second row = separator)
    if (line.trim().startsWith("|") && i + 1 < lines.length && /^\|[\s:|-]+\|?$/.test(lines[i + 1].trim())) {
      flushPara(paragraphBuf);
      const headerCells = line.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      i += 2;
      const bodyRows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        bodyRows.push(lines[i].trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim()));
        i++;
      }
      out.push(
        `<div class="table-wrap"><table><thead><tr>${headerCells.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead>` +
        `<tbody>${bodyRows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`,
      );
      continue;
    }

    // Horizontal rule
    if (/^\s*(---|\*\*\*)\s*$/.test(line)) {
      flushPara(paragraphBuf);
      out.push("<hr>");
      i++;
      continue;
    }

    // Paragraph line (accumulate until a structural line or blank)
    if (line.trim() === "") {
      flushPara(paragraphBuf);
      i++;
      continue;
    }
    paragraphBuf.push(line);
    i++;
  }
  flushPara(paragraphBuf);

  if (tocIndices.length) {
    // H2 only — the article's section structure, matching the author's intent.
    // `splice` rather than `out[index] = …`: the guard counts a computed member
    // assignment as an unattributable header stamp, so naming the write site
    // keeps `_lib.ts` clean rather than requiring the guard to be widened.
    const top = tocEntries.filter((e) => e.level === 2);
    const nav = top.length
      ? `<nav class="toc" aria-label="Table of contents">` +
        `<ol>${top.map((e) => `<li><a href="#${escapeHtml(e.id)}">${escapeHtml(e.text)}</a></li>`).join("")}</ol>` +
        `</nav>`
      : "";
    // `splice(index, 1, nav)` replaces one element with one, so the array length
    // never changes and the indices cannot shift — the iteration order is not
    // load-bearing. (Descending is kept only because it reads as the safer one.)
    for (const index of [...tocIndices].sort((a, b) => b - a)) out.splice(index, 1, nav);
  }

  return out.join("\n");
}

// ── FAQ extraction (#8292) ─────────────────────────────────────────────────
// The `FAQPage` structured data is derived from the SAME markdown the page
// renders: the question is the rendered heading text and the answer is the
// RENDERED text of the answer's markdown (markdownToText), so the schema can
// never claim a question the reader cannot see — or publish text they cannot.

export interface FaqEntry {
  question: string;
  answer: string;
}

// `#{1,2}`: a lone `#` is DEMOTED to a level-2 heading (#1385), so it must open
// an FAQ section exactly like `##` — otherwise a body whose FAQ heading is `#`
// renders a visible FAQ section while `extractFaq` returns nothing, and the page
// ships the section without its FAQPage schema.
const FAQ_SECTION_RE = /^#{1,2}\s+.*(faq|frequently asked)/i;

/**
 * Pull the question/answer pairs out of an article's FAQ section.
 *
 * The section is the level-2 heading (`#` or `##`) whose text matches
 * `FAQ/frequently asked`; each `###` heading in it is a question and the text
 * beneath it is the answer. Returns `[]` when the article has no FAQ section,
 * so the caller can simply skip the schema.
 */
export function extractFaq(markdown: string): FaqEntry[] {
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  const entries: FaqEntry[] = [];
  let inFaq = false;
  let inFence = false;
  let question: string | null = null;
  let answer: string[] = [];

  const flush = (): void => {
    if (question) {
      // The answer text is the RENDERED text of the answer's own markdown — the
      // same renderMarkdown() the page uses — so the schema cannot drift from
      // what the reader sees (underscores/tildes stay, `---` is an <hr>, a lone
      // `|` line is a paragraph, an unknown `[!WORD]` is literal, `[[toc]]` is
      // replaced by nav). A second hand-rolled stripper is what let them drift.
      const text = answer.length ? markdownToText(answer.join("\n")) : "";
      if (text) entries.push({ question, answer: text });
    }
    question = null;
    answer = [];
  };

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    if (isFenceLine(line)) {
      inFence = !inFence;
      // Keep the fence markers so markdownToText renders the block as code
      // (otherwise a `#` inside the snippet would parse as a heading).
      if (inFaq && question) answer.push(line);
      i++;
      continue;
    }
    if (inFence) {
      // Fenced code IS visible to the reader (rendered as <pre><code>), so its
      // content belongs in the answer — otherwise an answer that is only a code
      // block yields an empty text and the whole question is dropped. Its lines
      // are never scanned for headings, so the fence cannot open a question.
      if (inFaq && question) answer.push(line);
      i++;
      continue;
    }

    // Same demotion as the renderer above (#1385): a body `#` is classified
    // exactly like `##`, so an FAQ answer cannot lose a heading the reader sees.
    const h = /^(#{1,4})\s+(.*)$/.exec(line);
    if (h) {
      const level = Math.max(h[1].length, 2);
      if (level === 2) {
        flush();
        inFaq = FAQ_SECTION_RE.test(line);
      } else if (level === 3 && inFaq) {
        flush();
        question = plainText(h[2]);
      } else if (inFaq && question) {
        // An h4 inside an answer is part of that answer — its text is visible
        // to the reader, so the schema must carry it too. Push the WHOLE line
        // (`#### …`), not just its text: the answer is re-rendered by
        // markdownToText(), and a bare text line whose first characters look
        // like a block marker (`- item`, `1. Plan`, `> quote`, `---`) would be
        // reclassified — so the schema text would differ from the visible <h4>.
        answer.push(line);
      }
      i++;
      continue;
    }

    // Every other line is kept verbatim; the block structure (blockquote,
    // table, list, `[[toc]]`) is resolved by the renderer in markdownToText,
    // so extraction and rendering share one classifier instead of two.
    if (inFaq && question) answer.push(line);
    i++;
  }

  flush();
  return entries;
}

/** The `FAQPage` node for an article's FAQ section (or `null`). */
export function faqPageJsonLd(entries: FaqEntry[]): unknown | null {
  if (!entries.length) return null;
  return {
    "@context": "https://schema.org",
    "@type": "FAQPage",
    mainEntity: entries.map((e) => ({
      "@type": "Question",
      name: e.question,
      acceptedAnswer: { "@type": "Answer", text: e.answer },
    })),
  };
}

// ── Author identity — byline + structured data (#1383) ─────────────────────
/**
 * The article byline's author fragment: a small round avatar plus the name.
 *
 * ⛔ NULL-SAFE BY CONTRACT. When `author_image_url` is null (or is not an
 * absolute http(s) URL) the fragment is the name ALONE — no `<img>`, no empty
 * circle, no leftover wrapper. That is the path that would otherwise ship a
 * broken image: `<img src="">` renders as a broken-image icon in every browser,
 * so the absence is decided HERE, once, instead of by CSS or by the template.
 *
 * The name and the URL keep the byline's existing escaping discipline, and the
 * URL is additionally scheme-checked by `validUrl`, so a `javascript:` / `data:`
 * / relative value in the column is dropped rather than embedded. `alt=""` is
 * deliberate: the avatar is decorative beside the visible name.
 */
export function authorBylineHtml(
  post: Pick<BlogPost, "author" | "author_image_url"> | null | undefined,
): string {
  const name = escapeHtml(post?.author ?? DEFAULT_AUTHOR);
  const imageUrl = normaliseRetiredHostUrl(post?.author_image_url ?? null);
  const avatar = imageUrl && validUrl(imageUrl)
    ? `<img class="byline-avatar" src="${escapeHtml(imageUrl)}" alt="" width="22" height="22" loading="lazy">`
    : "";
  return `<span class="byline">${avatar}<span>By ${name}</span></span>`;
}

/**
 * The `author` node for `BlogPosting` — a `Person` with an `image`, not an
 * `Organization` (#1383): a named byline is a person, and `image` is the field
 * search engines read for authorship.
 *
 * `image` is OMITTED (never `null`, never `""`) when there is no usable avatar —
 * an absent property says "no image", while `image: null` claims there is one and
 * it is empty. The name reaches the `<script>` through `jsonLd()`'s JSON
 * escaping, never HTML escaping: `O&#39;Brien` inside valid JSON is a different
 * author than `O'Brien`.
 */
export function authorJsonLd(
  post: Pick<BlogPost, "author" | "author_image_url"> | null | undefined,
): { "@type": "Person"; name: string; image?: string } {
  const node: { "@type": "Person"; name: string; image?: string } = {
    "@type": "Person",
    name: post?.author ?? DEFAULT_AUTHOR,
  };
  const imageUrl = normaliseRetiredHostUrl(post?.author_image_url ?? null);
  if (imageUrl && validUrl(imageUrl)) node.image = imageUrl;
  return node;
}

/** `BlogPosting` for an article. */
function blogPostingJsonLd(post: BlogPost, url: string): unknown {
  const description = post.meta_description ?? (post.excerpt ?? post.title);
  return {
    "@context": "https://schema.org",
    "@type": "BlogPosting",
    headline: post.title,
    description,
    url,
    // Same render-time host normalisation as the byline: a hand-pasted cover on a
    // retired host must not survive into `BlogPosting.image` (#11765).
    image: normaliseRetiredHostUrl(post.cover_image_url) ?? undefined,
    author: authorJsonLd(post),
    datePublished: post.published_at,
    dateModified: post.updated_at,
  };
}

/** `BreadcrumbList` for an article. */
function breadcrumbJsonLd(post: BlogPost, url: string): unknown {
  return {
    "@context": "https://schema.org",
    "@type": "BreadcrumbList",
    itemListElement: [
      { "@type": "ListItem", position: 1, name: "Blog", item: `${SITE_URL}/blog` },
      { "@type": "ListItem", position: 2, name: post.title, item: url },
    ],
  };
}

// Video embed marker (#7751): `[[video: <url>]]`, optionally
// `[[video: <url> | <title> | PT12M34S | 2026-10-10]]`. TipTap escapes the
// brackets, so the pattern tolerates `\[`. The PAYLOAD is captured to the end
// of the line and the trailing `]]` stripped afterwards, because the payload
// itself may contain separators.
const MD_VIDEO_RE = /^\\?\[\\?\[\s*video\s*:\s*(.*)$/i;

/**
 * The video references in an article body — the renderer's promotion of the
 * `[[video: …]]` convention (#7751). Pure, so the structured data it feeds is
 * testable without a runtime.
 *
 * It scans with the SAME fence predicate `renderMarkdown` uses (`isFenceLine`),
 * so the markers it returns are exactly the ones that became an embed: a marker
 * the renderer left as code is not here, and a marker it embedded is (#8379
 * finding 4 — the two used to hold different fence rules and disagreed on a
 * 1–3 space indented fence).
 */
export function extractVideo(markdown: string): VideoRef[] {
  const found: VideoRef[] = [];
  let inFence = false;
  for (const raw of markdown.split(/\r?\n/)) {
    const line = raw.trim();
    if (isFenceLine(raw)) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const m = MD_VIDEO_RE.exec(line);
    if (!m) continue;
    const payload = m[1].replace(/\\?\]\\?\]\s*$/, "").trim();
    const ref = parseVideoMarker(payload);
    if (ref) found.push(ref);
  }
  return found;
}

/** `FAQPage` for an article that has an FAQ section, or `null` when it has none. */
function faqPageJsonLdFor(post: BlogPost): unknown | null {
  return faqPageJsonLd(extractFaq(post.body));
}

/**
 * `VideoObject` for every video an article embeds, or `null` when it embeds
 * none. A body may carry MORE THAN ONE marker (each one renders its own iframe),
 * so this returns one node per DISTINCT video rather than silently keeping the
 * first — previously `const [video] = extractVideo(...)` dropped every video
 * after the first while the page still embedded it (#8379 finding 4).
 *
 * The video is a ranking surface of its own (#7751), so these are emitted
 * ALONGSIDE `BlogPosting`/`BreadcrumbList`/`FAQPage` rather than replacing
 * anything. `post.published_at`/title/excerpt stand in for a video's own
 * metadata when the marker does not carry it, which is correct for the intended
 * shape: an interview published with its article.
 */
function videoObjectsJsonLdFor(post: BlogPost, url: string): unknown[] | null {
  const nodes: unknown[] = [];
  const seen = new Set<string>();
  for (const video of extractVideo(post.body)) {
    // Two markers for one video embed it twice; the schema should not duplicate.
    if (seen.has(video.embedUrl)) continue;
    seen.add(video.embedUrl);
    nodes.push(videoObjectJsonLd(video, post, url));
  }
  return nodes.length ? nodes : null;
}

/**
 * The schema types an article composes, in output order. Adding a type (e.g.
 * #7751's `VideoObject`) is a local change to THIS list plus one small builder
 * function — not an edit to a fixed JSON literal a contributor has to find in
 * the page (#8292 indicator 2).
 */
const ARTICLE_SCHEMA_BUILDERS: ReadonlyArray<(post: BlogPost, url: string) => unknown> = [
  blogPostingJsonLd,
  breadcrumbJsonLd,
  faqPageJsonLdFor,
  videoObjectsJsonLdFor,
];

/**
 * The JSON-LD array for an article, composed from `ARTICLE_SCHEMA_BUILDERS`.
 * Pure, so the wiring is testable without a Cloudflare runtime; a builder that
 * returns `null` is omitted, and a builder may return an ARRAY of nodes (one
 * video marker per iframe, many markers per body), which is flattened so the
 * result is always a flat list of schema nodes.
 */
export function articleJsonLd(post: BlogPost, url: string): unknown[] {
  return ARTICLE_SCHEMA_BUILDERS.flatMap((build) => {
    const node = build(post, url);
    if (node === null || node === undefined) return [];
    return Array.isArray(node) ? node : [node];
  });
}

// ── HTML shell ─────────────────────────────────────────────────────────────
// JSON-LD must never break out of the <script> block (stored XSS): escape < >.
export function jsonLd(obj: unknown): string {
  const json = JSON.stringify(obj)
    .replace(/</g, "\\u003c")
    .replace(/>/g, "\\u003e")
    .replace(/&/g, "\\u0026");
  return `<script type="application/ld+json">${json}</script>`;
}

export function headHtml(opts: {
  title: string;
  description: string;
  url: string;
  image?: string | null;
  imageAlt?: string | null;
  type?: "website" | "article";
  jsonLd?: unknown[];
  noindex?: boolean;
}): string {
  const { title, description, url, image = null, imageAlt = null, type = "website", jsonLd: schemas = [], noindex = false } = opts;
  // ⛔ A CARD WITHOUT AN IMAGE IS NOT A CARD, and `twitter:card` below says
  // `summary_large_image` unconditionally — so every surface with no cover used
  // to advertise a large image and ship none, which renders as a bare title.
  // The fallback is the shared 1200x630 card the static pages use
  // (`website/assets/og-tortoise.jpg`), a static asset under `/assets/`.
  // ⛔ The stored cover is author-supplied and may name a retired host; normalise
  // at RENDER so `og:image` / `twitter:image` never advertise a redirecting URL
  // (#11765). This is the belt, not the only guard: both callers today arrive with a
  // value `normaliseStoredUrls` already canonicalised (the article route passes
  // `post.cover_image_url` out of `fetchPostBySlug`, the index passes no image), so
  // reverting THIS line changes no rendered page — which is exactly why it has its
  // own assertion against the exported helper rather than a rendered-surface one
  // (`tests/test_blog_seo_meta.mjs`, §"the blog's link preview and icon": a cover
  // naming the retired host must emit the canonical host). Keep it and keep that
  // assertion: it is the contract for any caller that hands over a raw value.
  // The check is BEFORE `isDefaultCard`, so a normalised image can never be
  // mistaken for the authored card (or vice versa).
  const normalised = image && validUrl(image) ? normaliseRetiredHostUrl(image) : null;
  const safeImage = normalised ? escapeHtml(normalised) : DEFAULT_OG_IMAGE;
  // Dimensions are declared ONLY for the card we authored. A post cover is
  // whatever the author uploaded, and stating 1200x630 for it would be a
  // promise the bytes do not keep — scrapers that trust the tag then crop the
  // wrong region.
  const isDefaultCard = safeImage === DEFAULT_OG_IMAGE;
  const sizeTags = isDefaultCard
    ? `\n<meta property="og:image:type" content="${DEFAULT_OG_IMAGE_TYPE}">\n<meta property="og:image:width" content="${DEFAULT_OG_IMAGE_WIDTH}">\n<meta property="og:image:height" content="${DEFAULT_OG_IMAGE_HEIGHT}">`
    : "";
  // `alt` is what a reader gets when the image is suppressed. The description
  // is the honest default: it is already the sentence this page is about.
  const safeAlt = escapeHtml((imageAlt ?? description ?? "").trim() || title);
  const imageTags = `<meta property="og:image" content="${safeImage}">${sizeTags}
<meta property="og:image:alt" content="${safeAlt}">
<meta name="twitter:image" content="${safeImage}">
<meta name="twitter:image:alt" content="${safeAlt}">`;
  const noindexTag = noindex ? `<meta name="robots" content="noindex,nofollow">` : "";
  const schemaTags = schemas.map(jsonLd).join("\n");
  return `
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>${escapeHtml(title)}</title>
<meta name="description" content="${escapeHtml(description)}">
<meta property="og:title" content="${escapeHtml(title)}">
<meta property="og:description" content="${escapeHtml(description)}">
<meta property="og:type" content="${type}">
<meta property="og:url" content="${escapeHtml(url)}">
${imageTags}
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="${escapeHtml(title)}">
<meta name="twitter:description" content="${escapeHtml(description)}">
<link rel="canonical" href="${escapeHtml(url)}">
${noindexTag}
${schemaTags}`;
}

export function htmlPage(opts: { head: string; body: string; extraHead?: string }): string {
  return `<!DOCTYPE html>
<html lang="en">
<head>
${opts.head}
<link rel="icon" href="/favicon.ico?v=62885cadb6d1" sizes="32x32 48x48">
<link rel="icon" type="image/png" href="/favicon.png?v=49f77b817262" sizes="256x256">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=d528e4e4021a">
${opts.extraHead ?? ""}
<style>
:root{--bg:#060b14;--bg-soft:#0b1220;--text:#cbd5e1;--text-dim:#94a3b8;--accent:#06b6d4;--border:#1e293b;--serif:Georgia,'Times New Roman',serif;--mono:ui-monospace,SFMono-Regular,'SF Mono',Menlo,'Cascadia Code','Fira Code','JetBrains Mono',monospace}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--mono);font-size:14px;line-height:1.6;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
nav{display:flex;align-items:center;justify-content:space-between;padding:18px 32px;border-bottom:1px solid var(--border)}
.brand{font-size:15px;letter-spacing:.08em;color:#fff;font-weight:700}.brand span{color:var(--accent)}
nav .links a{margin-left:24px;color:var(--text-dim);font-size:13px}nav .links a.active{color:var(--accent)}
nav .links .cta{background:var(--accent);color:#04141a;padding:6px 14px;border-radius:6px;font-weight:700}
.wrap{max-width:1080px;margin:0 auto;padding:56px 32px 80px}
.head h1{font-family:var(--serif);font-size:42px;color:#fff;font-weight:400}
.head p{color:var(--text-dim);margin-top:8px;max-width:560px}
.tags{display:flex;gap:8px;margin:28px 0;flex-wrap:wrap}
.tag{border:1px solid var(--border);color:var(--text-dim);padding:4px 12px;border-radius:999px;font-size:12px}
.tag.on{border-color:var(--accent);color:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:24px;margin-top:8px}
.card{background:var(--bg-soft);border:1px solid var(--border);border-radius:12px;overflow:hidden;display:block;transition:border-color .15s}
.card:hover{border-color:var(--accent)}
.card .cover{height:160px;display:flex;align-items:flex-end;padding:12px 16px;font-size:11px;color:rgba(255,255,255,.85);background-size:cover;background-position:center;background-color:#0e7490}
.card .body{padding:16px}
.card h3{font-family:var(--serif);font-size:20px;color:#fff;font-weight:400;line-height:1.35}
.card p{color:var(--text-dim);font-size:13px;margin-top:8px}
.card .meta{display:flex;gap:12px;margin-top:12px;color:#64748b;font-size:11px}
.empty{border:1px dashed var(--border);border-radius:12px;padding:64px 24px;text-align:center;color:var(--text-dim);margin-top:24px}
.art{max-width:720px;margin:0 auto;padding:48px 32px 100px}
.crumb{color:var(--text-dim);font-size:12px}.crumb a{color:var(--text-dim)}.crumb a:hover{color:var(--accent)}.crumb .sep{margin:0 8px;opacity:.5}
h1.art-title{font-family:var(--serif);font-size:40px;line-height:1.2;color:#fff;font-weight:400;margin-top:16px}
.art-meta{display:flex;align-items:center;gap:14px;margin-top:14px;color:var(--text-dim);font-size:12px;flex-wrap:wrap}
.art-meta .dot{opacity:.4}
.byline{display:inline-flex;align-items:center;gap:8px}
.byline-avatar{width:22px;height:22px;border-radius:999px;object-fit:cover;border:1px solid var(--border);flex:none}
.share-bar{display:flex;align-items:center;gap:10px;margin:20px 0;padding:14px 0;border-top:1px solid var(--border);border-bottom:1px solid var(--border)}
.share-bar .label{color:var(--text-dim);font-size:12px;margin-right:4px}
.share-bar a,.share-bar button{width:34px;height:34px;border-radius:8px;border:1px solid var(--border);background:var(--bg-soft);color:var(--text-dim);display:flex;align-items:center;justify-content:center;font-size:14px;cursor:pointer}
.share-bar a:hover,.share-bar button:hover{color:var(--accent);border-color:var(--accent)}
.cover-img{display:block;box-sizing:border-box;width:auto;max-width:100%;height:auto;max-height:480px;margin:24px auto;border-radius:12px;border:1px solid var(--border);background-color:#0e7490}
.art-body{font-size:15px;line-height:1.75;color:var(--text)}
.art-body h2{font-family:var(--serif);font-size:26px;color:#fff;font-weight:400;margin:40px 0 14px;scroll-margin-top:84px}
.art-body h3{font-family:var(--serif);font-size:20px;color:#fff;font-weight:400;margin:28px 0 10px;scroll-margin-top:84px}
.art-body h4{font-family:var(--serif);font-size:17px;color:#fff;font-weight:400;margin:22px 0 8px;scroll-margin-top:84px}
.art-body p{margin:14px 0}
.art-body ul,.art-body ol{margin:14px 0 14px 22px}
.art-body li{margin:6px 0}
.art-body blockquote{border-left:2px solid var(--accent);padding-left:16px;color:var(--text-dim);margin:20px 0;font-style:italic}
.art-body .toc{border:1px solid var(--border);border-radius:10px;background:var(--bg-soft);padding:18px 24px;margin:22px 0}
.art-body .toc ol{margin:0 0 0 20px}
.art-body .toc li{margin:5px 0}
.art-body .toc a{color:var(--text);text-decoration:none;border-bottom:1px solid transparent;transition:color .15s,border-color .15s}
.art-body .toc a:hover{color:var(--accent);border-bottom-color:var(--accent)}
.art-body .callout{border:1px solid var(--border);border-left:3px solid var(--accent);border-radius:10px;background:var(--bg-soft);padding:18px 20px;margin:22px 0;font-style:normal}
.art-body .callout-label{margin:0 0 6px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--accent);font-weight:600}
.art-body .callout p:last-child{margin-bottom:0}
.art-body .callout-note{border-left-color:#64748b}.art-body .callout-note .callout-label{color:#94a3b8}
.art-body .callout-tip{border-left-color:#22c55e}.art-body .callout-tip .callout-label{color:#4ade80}
.art-body .callout-important{border-left-color:#8b5cf6}.art-body .callout-important .callout-label{color:#a78bfa}
.art-body .callout-warning{border-left-color:#f59e0b}.art-body .callout-warning .callout-label{color:#fbbf24}
.art-body code{font-family:var(--mono);background:#0b1220;border:1px solid var(--border);padding:1px 6px;border-radius:4px;font-size:13px;color:#4ade80}
.art-body pre{font-family:var(--mono);background:#0b1220;border:1px solid var(--border);border-radius:8px;padding:16px;overflow-x:auto;margin:16px 0}
.art-body pre code{font-family:inherit;border:0;background:transparent;padding:0;color:inherit}
.art-body .table-wrap{overflow-x:auto;margin:16px 0}
.art-body .video-embed{margin:22px 0;border:1px solid var(--border);border-radius:10px;overflow:hidden;background:#000}
.art-body .video-embed iframe{display:block;width:100%;aspect-ratio:16/9;height:auto;border:0}
.art-body table{border-collapse:collapse;margin:16px 0;width:100%}
.art-body .table-wrap table{margin:0}
.art-body th,.art-body td{border:1px solid var(--border);padding:8px 12px;text-align:left}
.art-body th{background:var(--bg-soft);color:#fff;font-weight:600}
.art-body img{max-width:100%;border-radius:8px;border:1px solid var(--border);margin:20px 0}
.art-body hr{border:0;border-top:1px solid var(--border);margin:24px 0}
.end-note{margin-top:40px;padding:20px;border:1px solid var(--border);border-radius:10px;background:var(--bg-soft);color:var(--text-dim);font-size:13px}
.end-note strong{color:var(--accent)}
.mobile-share{display:none}
.handoff{display:none}
@media(max-width:720px){
  .wrap{padding:36px 20px 60px}.head h1{font-size:32px}
  .art{padding:32px 20px 120px}h1.art-title{font-size:30px}
  .mobile-share{display:flex;position:fixed;bottom:0;left:0;right:0;background:rgba(6,11,20,.96);border-top:1px solid var(--border);padding:10px 16px;gap:10px;justify-content:center;z-index:40}
  .mobile-share a,.mobile-share button{width:38px;height:38px;border-radius:8px;border:1px solid var(--border);background:var(--bg-soft);color:var(--text-dim);display:flex;align-items:center;justify-content:center;cursor:pointer}
  .handoff{display:block;border:1px solid var(--border);border-radius:10px;background:var(--bg-soft);padding:14px 16px;margin:18px 0}
  .handoff-title{color:var(--text);font-size:13px;line-height:1.5;margin:0 0 10px}
  .handoff-actions{display:flex;flex-wrap:wrap;gap:8px}
  .handoff-btn{font-family:inherit;font-size:12px;padding:8px 12px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--text);cursor:pointer;text-decoration:none;display:inline-flex;align-items:center}
  .handoff-btn:hover,.handoff-btn:focus-visible{color:var(--accent);border-color:var(--accent)}
  .handoff [hidden]{display:none}
}
</style>
</head>
<body>
${opts.body}
</body>
</html>`;
}

export function navHtml(active: string): string {
  return `<nav>
<div class="brand">Tortoise<span>.</span></div>
<div class="links">
  <a href="https://premiselabs.co/tortoise/docs" >Docs</a>
  <a href="/blog" class="${active === "blog" ? "active" : ""}">Blog</a>
  <a href="https://premiselabs.co/tortoise#pricing-section">Pricing</a>
  <a href="https://app.premiselabs.co/auth" class="cta">Log in</a>
</div>
</nav>`;
}

export function formatDate(iso: string | null): string {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleDateString("en-US", { year: "numeric", month: "short", day: "numeric" });
  } catch {
    return "";
  }
}

// ── Mobile-to-desktop handoff (#18057) ─────────────────────────────────────
// Setup happens in a desktop coding terminal while most blog readers arrive
// on a phone. This CTA moves the reader to the MCP setup guide in one tap,
// with NO server-side email: owner ruling #2409 reserves outbound email for
// replying to user mail and auth flows (receiving is the mechanism, sending is
// the exception). Every action is client-side — native share, clipboard copy,
// or a `mailto:` URI the reader's own mail client opens. Nothing is sent by us.
//
// The five marketing parameters are the ONLY ones carried across, bounded and
// vocabulary-checked like the dashboard's acquisition UTM contract
// (`website/apps/dashboard/functions/_shared/auth/utm.ts`): an unknown key,
// control character, or out-of-vocabulary value is dropped fail-closed.
const HANDOFF_BASE_URL = `${SITE_URL}/tortoise/docs`;
const HANDOFF_FRAGMENT = "mcp";
export const HANDOFF_DESTINATION = `${HANDOFF_BASE_URL}#${HANDOFF_FRAGMENT}`;
export const HANDOFF_UTM_KEYS = [
  "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term",
] as const;
const HANDOFF_UTM_VALUE_MAX = 256;
const HANDOFF_UTM_VALUE_RE = /^[A-Za-z0-9._~+\-:=% ]+$/;
// Mobile mail clients cap URI length (Outlook near 2k; RFC 6068 leaves the
// limit to the client). Keep the prefilled mailto well under 2k: if sanitized
// UTMs are pathologically long, drop optional ones from the tail until it fits,
// keeping `ref=mobile_handoff` for desktop attribution.
export const HANDOFF_MAILTO_MAX = 1800;

function handoffUtmParams(search: string | URLSearchParams | null | undefined): URLSearchParams {
  return search instanceof URLSearchParams ? search : new URLSearchParams(search ?? "");
}

export function sanitizeHandoffUtm(input: URLSearchParams): Record<string, string> {
  const entries: string[][] = [];
  for (const key of HANDOFF_UTM_KEYS) {
    const raw = input.get(key);
    if (typeof raw !== "string") continue;
    let value = raw.trim();
    if (!value) continue;
    if (value.length > HANDOFF_UTM_VALUE_MAX) value = value.slice(0, HANDOFF_UTM_VALUE_MAX);
    if (!HANDOFF_UTM_VALUE_RE.test(value)) continue;
    entries.push([key, value]);
  }
  return Object.fromEntries(entries);
}

function buildHandoffUrl(utms: Record<string, string>, keys: readonly string[]): string {
  const selected: string[][] = [];
  for (const key of keys) {
    const value = utms[key];
    if (value !== undefined) selected.push([key, value]);
  }
  selected.push(["ref", "mobile_handoff"]);
  return `${HANDOFF_BASE_URL}?${new URLSearchParams(selected).toString()}#${HANDOFF_FRAGMENT}`;
}

export function handoffUrl(search: string | URLSearchParams | null | undefined): string {
  const utms = sanitizeHandoffUtm(handoffUtmParams(search));
  return buildHandoffUrl(utms, HANDOFF_UTM_KEYS);
}

export function handoffMailtoUrl(search: string | URLSearchParams | null | undefined): string {
  const utms = sanitizeHandoffUtm(handoffUtmParams(search));
  const subject = "2-min Tortoise MCP setup for your laptop";
  const build = (selected: string[]): string => {
    const body = `Tortoise MCP setup (2 minutes):\r\n${buildHandoffUrl(utms, selected)}`;
    return `mailto:?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
  };
  let keys: string[] = HANDOFF_UTM_KEYS.filter((key) => utms[key] !== undefined);
  let url = build(keys);
  while (url.length > HANDOFF_MAILTO_MAX && keys.length > 0) {
    keys = keys.slice(0, -1);
    url = build(keys);
  }
  return url;
}

export function handoffCtaHtml(search: string | URLSearchParams | null | undefined): string {
  const mailto = escapeHtml(handoffMailtoUrl(search));
  return `<aside class="handoff" data-handoff aria-label="Save the MCP setup for your laptop">
<p class="handoff-title">On your phone? Save the 2-min MCP setup for your laptop.</p>
<div class="handoff-actions">
<button type="button" class="handoff-btn" data-handoff-action="native_share" hidden>Share</button>
<button type="button" class="handoff-btn" data-handoff-action="copy">Copy link</button>
<a class="handoff-btn" data-handoff-action="mailto" href="${mailto}">Email to myself</a>
</div>
</aside>`;
}

export function shareBarHtml(url: string, title: string): string {
  const text = encodeURIComponent(title);
  const utm = (n: string) => `${url}?utm_source=${n}&utm_medium=share`;
  return `<div class="share-bar">
<span class="label">Share</span>
<a href="https://twitter.com/intent/tweet?text=${text}&url=${encodeURIComponent(utm("twitter"))}" target="_blank" rel="noopener" title="Share on X" data-share="twitter">𝕏</a>
<a href="https://www.linkedin.com/sharing/share-offsite/?url=${encodeURIComponent(utm("linkedin"))}" target="_blank" rel="noopener" title="Share on LinkedIn" data-share="linkedin">in</a>
<a href="https://www.facebook.com/sharer/sharer.php?u=${encodeURIComponent(utm("facebook"))}" target="_blank" rel="noopener" title="Share on Facebook" data-share="facebook">f</a>
<a href="https://wa.me/?text=${text}%20${encodeURIComponent(url)}" target="_blank" rel="noopener" title="Share on WhatsApp" data-share="whatsapp">wa</a>
<button type="button" title="Copy link" data-share="copy">⧉</button>
</div>
<div class="mobile-share">
<a href="https://twitter.com/intent/tweet?text=${text}&url=${encodeURIComponent(utm("twitter"))}" target="_blank" rel="noopener" data-share="twitter">𝕏</a>
<a href="https://www.linkedin.com/sharing/share-offsite/?url=${encodeURIComponent(utm("linkedin"))}" target="_blank" rel="noopener" data-share="linkedin">in</a>
<a href="https://wa.me/?text=${text}%20${encodeURIComponent(url)}" target="_blank" rel="noopener" data-share="whatsapp">wa</a>
<button type="button" title="Copy link" data-share="copy">⧉</button>
</div>`;
}

// ── Shared-response helpers ─────────────────────────────────────────────────
export function ok(html: string, cache: string): Response {
  return new Response(html, {
    status: 200,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": cache,
      // #3525: `_headers` does not apply to Pages Functions responses, and this
      // is one. The blog page is a pre-#3501 page (inline style, JSON-LD and
      // the consent loader), so it takes the project's relaxed policy.
      "Content-Security-Policy": RELAXED_CSP,
      ...HSTS,
    },
  });
}

export function notFound(): Response {
  return new Response("Not Found", {
    status: 404,
    headers: { "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", ...HSTS },
  });
}

export function upstreamError(): Response {
  return new Response("Service Unavailable", {
    status: 503,
    headers: { "Cache-Control": "no-store", ...HSTS },
  });
}
