// Blog SSR render — /blog (index) + /blog/:slug (article) — issue #1794.
//
// Server-rendered HTML (no client JS required for content — AI-crawler
// visible). Renders published, non-held posts from Supabase; markdown→HTML
// sanitized (plan §6). Catch-all: a non-post path under /blog/ is offered to
// ASSETS first — today that is `/blog/blog.js` (emitted on every article page)
// and `/blog/author-daniel-ospina.jpg` (`_lib.ts` DEFAULT_AUTHOR_IMAGE_URL).
//
// NOTE: /blog/sitemap.xml and /blog/feed.xml are routed by more-specific
// Function files (#1796) — longest-prefix routing wins over this catch-all.

import {
  type Env, fetchPublishedPosts, fetchPostBySlug, renderMarkdown,
  headHtml, htmlPage, navHtml, formatDate, shareBarHtml, handoffCtaHtml, validCoverUrl,
  ok, notFound, upstreamError, SITE_URL, escapeHtml, SLUG_RE,
  articleJsonLd, authorBylineHtml,
} from "./_lib.ts";

export const onRequestGet: PagesFunction<Env> = async (context) => {
  const { request, env, params } = context;
  const url = new URL(request.url);
  const path = url.pathname; // "/blog" or "/blog/<slug>"

  // ── ASSETS fallback for non-post paths (blog.js, the author avatar) ──────
  // A path with a dot is not a post slug, so it is offered to ASSETS before the
  // router. This branch is LIVE, not dead code: every article page emits
  // `/blog/blog.js` (below), `_lib.ts` ships `/blog/author-daniel-ospina.jpg` as
  // DEFAULT_AUTHOR_IMAGE_URL, and with no `_routes.json` this Function sees both
  // before the asset layer — delete the branch and both 404. NO TEST DRIVES IT:
  // `tests/e2e/test_blog.py` fetches `/blog` and `/blog/<slug>`, neither contains
  // a dot, and the markdown harness's ASSETS stub answers 404, so serving a static
  // path under /blog/ needs its own test. (`/blog/feed.xml` and `/blog/sitemap.xml`
  // never reach here — longest-prefix routing sends them to their own Function
  // files, #1796.)
  if (path.includes(".")) {
    const res = await env.ASSETS.fetch(request);
    if (res.status !== 404) return res;
    return notFound();
  }

  try {
    const segments = (params.path as string[] | undefined) ?? [];
    const slug = segments.join("/");

    if (!slug) {
      return renderIndex(env, url);
    }
    return renderArticle(env, slug, url.search);
  } catch {
    // Supabase unreachable / upstream failure → never serve stale HTML
    return upstreamError();
  }
};

// ── /blog index ────────────────────────────────────────────────────────────
async function renderIndex(env: Env, url: URL): Promise<Response> {
  const posts = await fetchPublishedPosts(env);
  const tag = url.searchParams.get("tag");
  const filtered = tag ? posts.filter((p) => p.tags.includes(tag)) : posts;

  const tags = [...new Set(posts.flatMap((p) => p.tags))].sort();

  const cards = filtered.map((p) => {
    const coverUrl = p.cover_image_url && validCoverUrl(p.cover_image_url) ? p.cover_image_url : null;
    const cover = coverUrl ? `style="background-image:url('${escapeHtml(coverUrl)}')"` : "";
    const excerpt = p.excerpt ? `<p>${escapeHtml(p.excerpt)}</p>` : "";
    return `<a class="card" href="/blog/${escapeHtml(p.slug)}">
  <div class="cover" ${cover}></div>
  <div class="body">
    <h3>${escapeHtml(p.title)}</h3>
    ${excerpt}
    <div class="meta"><span>${formatDate(p.published_at)}</span></div>
  </div>
</a>`;
  }).join("\n");

  const tagRow = `<div class="tags">
<a class="tag ${tag ? "" : "on"}" href="/blog">All</a>
${tags.map((t) => `<a class="tag ${tag === t ? "on" : ""}" href="/blog?tag=${encodeURIComponent(t)}">${escapeHtml(t)}</a>`).join("")}
</div>`;

  const listHtml = filtered.length
    ? `<div class="grid">${cards}</div>`
    : posts.length
      ? `<div class="empty">No posts tagged “${escapeHtml(tag ?? "")}” yet.</div>`
      : `<div class="empty">No posts yet — the first one is being written by an agent right now.</div>`;

  const indexUrl = tag ? `${SITE_URL}/blog?tag=${encodeURIComponent(tag)}` : `${SITE_URL}/blog`;
  const head = headHtml({
    title: tag ? `Blog · ${tag} — Tortoise` : "Blog — Tortoise",
    description:
      "Memory for agents to remember why, not just what. Notes on the epistemic graph, EP belief propagation, and building agents that reason over what they know.",
    url: indexUrl,
    imageAlt: "Tortoise blog — memory for agents to remember why, not just what.",
    type: "website",
    jsonLd: [
      {
        "@context": "https://schema.org",
        "@type": "Blog",
        name: "Tortoise Blog",
        url: `${SITE_URL}/blog`,
        blogPost: posts.slice(0, 20).map((p) => ({
          "@type": "BlogPosting",
          headline: p.title,
          url: `${SITE_URL}/blog/${p.slug}`,
          datePublished: p.published_at,
        })),
      },
    ],
  });

  const body = `${navHtml("blog")}
<div class="wrap">
  <div class="head"><h1>Blog</h1><p>Memory for agents to remember why, not just what. Notes on the epistemic graph, EP belief propagation, and building agents that reason over what they know.</p></div>
  ${tagRow}
  ${listHtml}
</div>`;

  return ok(htmlPage({ head, body, extraHead: analyticsHead() }), "public, max-age=300");
}

// ── /blog/:slug article ────────────────────────────────────────────────────
async function renderArticle(env: Env, slug: string, search = ""): Promise<Response> {
  if (!SLUG_RE.test(slug)) return notFound();

  const post = await fetchPostBySlug(env, slug);
  if (!post) return notFound();

  const title = post.meta_title ?? `${post.title} | Tortoise`;
  const description = post.meta_description ?? (post.excerpt ?? post.title);
  const url = `${SITE_URL}/blog/${post.slug}`;
  const bodyHtml = renderMarkdown(post.body);
  const updated = formatDate(post.updated_at);
  const published = formatDate(post.published_at);
  const noCache = isRecentlyEdited(post.updated_at) ? "no-cache" : "public, max-age=300";

  const head = headHtml({
    title,
    description,
    url,
    image: post.cover_image_url,
    imageAlt: post.title,
    type: "article",
    // BlogPosting + BreadcrumbList, plus FAQPage when the body has an FAQ
    // section — see articleJsonLd (pure, so the wiring is unit-tested).
    jsonLd: articleJsonLd(post, url),
  });

  const tags = post.tags.map((t) => `<span class="tag">${escapeHtml(t)}</span>`).join(" ");
  const cover = post.cover_image_url && validCoverUrl(post.cover_image_url)
    ? `<img class="cover-img" src="${escapeHtml(post.cover_image_url)}" alt="" fetchpriority="high">`
    : "";

  const config = `<script id="blog-config" type="application/json">${JSON.stringify({
    slug: post.slug,
    url,
    title: post.title,
  }).replace(/</g, "\\u003c")}</script>
<script src="/blog/blog.js" defer></script>`;

  const body = `${navHtml("blog")}
<div class="art">
  <div class="crumb"><a href="/blog">Blog</a><span class="sep">/</span><span>${escapeHtml(post.title)}</span></div>
  <h1 class="art-title">${escapeHtml(post.title)}</h1>
  <div class="art-meta">
    ${authorBylineHtml(post)}<span class="dot">·</span><span>${published}</span>
    ${updated && updated !== published ? `<span class="dot">·</span><span>Updated ${updated}</span>` : ""}
    ${tags ? `<span class="dot">·</span>${tags}` : ""}
  </div>
  ${shareBarHtml(url, post.title)}
  ${handoffCtaHtml(search)}
  ${cover}
  <div class="art-body">${bodyHtml}</div>
  <div class="end-note"><strong>More from the blog →</strong> Follow Tortoise updates via <a href="/blog/feed.xml">RSS</a>.</div>
</div>`;

  return ok(htmlPage({ head, body, extraHead: analyticsHead() + config }), noCache);
}

function isRecentlyEdited(updatedAtIso: string): boolean {
  try {
    const updated = new Date(updatedAtIso).getTime();
    return Date.now() - updated < 30 * 60 * 1000; // 30-min no-cache window (plan W5)
  } catch {
    return false;
  }
}

function analyticsHead(): string {
  // consent.js owns PostHog init (#1794): always loads posthog-js opted-out by
  // default, opt-ins on granted consent. #1799's blog.js fires events when
  // posthog exists (SDK-level gating decides whether they flow). No second
  // PostHog snippet, no inline init.
  //
  // utm-forward.js carries the landing URL's allowlisted acquisition UTMs onto
  // outbound /auth links (#18056) — cookie-less and storage-less, so it needs
  // no consent gate: the parameters ride the URL the visitor already has.
  return `<script src="/consent.js" defer></script>
<script src="/assets/utm-forward.js" defer></script>`;
}
