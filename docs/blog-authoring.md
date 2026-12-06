# Writing a blog post body

The blog renderer accepts a **fixed markdown subset** — it escapes raw HTML by design, so an
unsupported construct publishes as literal text rather than being silently interpreted. This page is
the contract: what the body may contain, and what each construct renders as.

> Verified against `website/functions/blog/_lib.ts`, which is the source of truth. If a construct is
> missing from this page, assume it is **not** supported rather than assuming it works. The page's own
> section structure was guarded by `tests/test_blog_authoring_doc.py` until `#14924` deleted it as a
> document-shape pin (it rendered this page with a real CommonMark parser); nothing polices this
> page's structure now, so treat a broken fence as yours to fix in the page.

---

## Basics

| You write | You get |
|---|---|
| `#`–`####` headings | `<h2>`–`<h4>` — the post title supplies the page's `<h1>`, so a single `#` is demoted to `<h2>` (a body `<h1>` would be an SEO defect) |
| `**bold**`, `*italic*`, `` `code` `` | the obvious tags |
| `[text](https://example.com)` | an external link, `target="_blank"` + `rel="noopener"` |
| `[text](/blog/other-post)` or `[text](#a-heading)` | an **internal** link — same tab, no `target` |
| `![alt](https://…/x.png)` | an image |
| pipe tables (`\| a \| b \|`) | a real `<table>`, wrapped so it scrolls on mobile |
| `> quote` | a blockquote |

**Headings get anchors automatically.** Every heading below the title — `#` through `####` — is given
an `id` derived from its text, so a deep link like `/blog/a-post#why-it-matters` works without you
doing anything.

⚠️ **Raw HTML does not render.** `<table>`, `<div>`, `<iframe>` etc. publish as visible text. Use the
markdown construct instead.

---

## Table of contents

Write the marker on its own line:

```text
[[toc]]
```

It is replaced with a linked table of contents built from the article's level-2 headings (`#` and
`##`) **after** parsing — so the links can never drift from the headings they name.

**If your body already has a hand-written TOC** in this shape, it is recognised and replaced too —
no need to convert it:

```text
**Table of contents**

1. First section
2. Second section
```

The generated version replaces the paragraph *and* the list. If there is no level-2 heading (`#`
or `##`) to link to, your hand-written list is left alone (content is never deleted to make room for
an empty replacement).

---

## Callouts (including the answer box)

GitHub-style alerts, as a blockquote whose first line is the marker:

```text
> [!ANSWER] Agent memory is any system that lets an agent retain and use information
> beyond what is immediately available in its current context.

> [!WARNING] Self-hosting requires a FalkorDB sidecar.
```

Supported: `[!ANSWER]`, `[!KEY]` / `[!TAKEAWAY]` / `[!TAKEAWAYS]`, `[!NOTE]`, `[!TIP]`,
`[!IMPORTANT]`, `[!WARNING]`.

An unrecognised marker degrades to an ordinary blockquote — it never eats your text.

### The answer box, house style

A blockquote whose first line is `**Quick answer:** …` renders as the answer box directly:

```text
> **Quick answer:** Agent memory is any system that lets an agent retain and use
> information beyond what is immediately available in its current context.
```

This is what the article templates already produce. **The quick answer belongs in the first ~150
words**, before the first `##`.

The rule, so you can predict it: the marker must **start** the quote, and it must be followed by a
colon. `> Quick answers are short.` is an ordinary blockquote — only `Quick answer:` is the marker.

---

## Key takeaways

```text
> [!KEY]
> - One per line.
> - Five to seven of them.
```

---

## FAQ section

Give the section a level-2 heading (`#` or `##`) containing **"FAQ"** or **"Frequently asked"**, then
make **each question an `###` heading** and the answer the prose beneath it:

```text
## FAQ

### What is agent memory?

Any system that lets an agent retain and use information beyond its current context.

### Is Tortoise open source?

Tortoise is BSL 1.1 — free below $5M revenue.
```

The page then emits `FAQPage` structured data built from exactly those pairs, so the questions are
worth writing as real search queries.

⚠️ **Google will not show an FAQ rich result for this site.** Since 2023-08-08 Google restricts FAQ
rich results to well-known government and health sites. The schema is still worth emitting — it is
read by Bing and by AI answer engines — but do not expect a Google SERP feature from it.

---

## Video

Write the marker on its own line, with the video's URL:

```text
[[video: https://www.youtube.com/watch?v=dQw4w9WgXcQ]]
```

That renders the embed **and** emits `VideoObject` structured data. YouTube and Vimeo are supported
(`youtu.be/ID`, `/watch?v=ID`, `/embed/ID`, `/shorts/ID`, `vimeo.com/ID`).

⚠️ **The id has to be the real one, in the shape the provider uses** — a YouTube id is exactly **11
characters** from `[A-Za-z0-9_-]` and a Vimeo id is **6–12 digits**. `dQw4w9WgXcQ` above is a real id; a
shorter placeholder such as `VIDEOID` is not recognised, and the marker publishes as ordinary text.

Optional fields, after `|` — a title, an ISO-8601 duration, and a `YYYY-MM-DD` date. The two typed
fields are recognised **by shape**, so they may appear in any order:

```text
[[video: https://youtu.be/dQw4w9WgXcQ | The 2026 interview | PT42M10S | 2026-10-14]]
```

Anything the marker does not supply falls back to the post's own metadata — its title, its
`meta_description`, and its publish date. For a companion interview published with its article those
fallbacks are correct, which is why the bare form is the normal one.

Two notes on the structured data:

- `thumbnailUrl` is **derived automatically for YouTube** from `hqdefault.jpg` — the poster every
  uploaded video has. `maxresdefault.jpg` is deliberately not used: it 404s for any video without an
  HD source, and `thumbnailUrl` is a required field for a video rich result. The
  `youtube-nocookie.com` embed is privacy-preserving. For Vimeo no thumbnail is derivable without an
  API call, so none is emitted rather than a URL that would 404 — the same rule.
- **Each marker gets its own embed and its own `VideoObject`.** Two markers on one page describe two
  videos; the same video written twice embeds twice but is described once. The embed and the
  structured data share the same rule for what counts as code, so a marker the renderer treats as
  code is not described either.
- A marker the renderer does not recognise is left as **ordinary text** — it never becomes a broken
  iframe.

### Transcripts

**A transcript is a normal post.** There is deliberately no separate route or content type: write the
transcript as the post body and include the `[[video: …]]` marker, and the page renders with the video
embedded and `VideoObject` emitted, exactly like any other article.

The convention:

1. **The transcript is its own post** — a distinct slug, e.g.
   `state-of-agentic-memory-2026-transcript`, titled `… — transcript`.
2. **Its body carries the same `[[video: …]]` marker**, so the video is embedded at the top and the
   `VideoObject` is emitted.
3. **The article links to it, and it links back**, with an internal link:
   `[Read the full transcript](/blog/state-of-agentic-memory-2026-transcript)`.

Point 3 is not cosmetic — reciprocal internal links are most of the SEO value of publishing a
transcript separately rather than pasting it into the article.

---

## IndexNow notifications (Bing, Yandex and the other IndexNow engines)

Publishing an article notifies **IndexNow**, which passes the URL to the search engines that
implement it: **Bing, Yandex, Seznam, Naver, Amazon, Yep**.

⚠️ **Google does not consume IndexNow.** This has no effect on Google's index and does not shorten
Google's crawl latency — Google's equivalent is Search Console's request-indexing, which is a
separate, authenticated API that is not wired up. Do not report this feature as "indexing on
Google".

**What fires it.** Two callers reach the same submission path — the agent API, and the console (which
has four call sites across three user actions):

1. **The agent API**, in `api/posts/[[path]].ts`. Three arms, all "the row became publicly readable":
   a `PATCH` with `status: "published"`; a `PATCH` with `hold_for_review: false` on a row that is
   already `published` and held (no status change, but the URL stops answering 404); and a **`POST`
   that is born `published`** — a create that lands a publicly readable row is a publish transition
   like any other, so it submits. A `POST` that creates a **draft** submits nothing.
2. **The console**, which writes status straight to Supabase with supabase-js and therefore never
   passes through the agent API. Every console write that can make a row publishable notifies, via
   `POST /blog/api/notify-publish { slug }` (#9803):
   - the **editor form's publish save** — when it makes the URL live. The editor decides that with the
     same predicate the agent API uses (`lib/publish-transition.ts`, `becomesLive`), so a save that
     leaves the post exactly as live as it was submits **nothing**. ⚠️ The publish button on an
     already-published post reads **"Save & Republish"**, and that is NOT a transition: editing a live
     article and saving it does not notify. There is no content-hash check and no "this URL changed"
     detection, so a material edit is **not** detected: re-submitting an already-live URL needs a real
     transition (unpublish → publish, once the 24-hour window has passed) or the deliberate backfill
     below.
   - the **drafts-queue one-click Publish** (`publishPost`) — the path the agent-draft backlog is
     actually published through. Its button is rendered only for a `draft` row, so the call is a
     transition by construction;
   - **clearing a hold** on a published post (`clearHoldPost`) — the transition that makes a held
     post's URL live, since the hold itself is not cleared by publishing. The binding guard here is in
     the **function**, not the button: `clearHoldPost` notifies only when the row it just wrote is
     `published` (`blog-api.ts`), so clearing the hold on a held *draft* submits nothing — the status
     is unchanged and the URL stays 404 either way. (The button is *also* rendered only for a held
     row, but a render state cannot classify a transition: it is true for a held draft too.)

   The endpoint does not write the post: it re-reads the row with the service role and answers **409
   `not_live`** for anything not live, so a slug from the browser can never nominate a draft URL.
   **"Live" is two columns**: `status = 'published'` AND `hold_for_review = false`. A held post has the
   status but is filtered out of every public surface, so its URL answers 404 — the endpoint refuses it
   rather than submitting a dead URL.

It submits **one** URL — the article's canonical URL — in the background, so the publish never waits
for it. The agent API and the console share `_shared/indexnow.ts`: one rule, both doors.

**Never fired:**

- writing a draft (from either caller);
- an edit that leaves the row as live as it already was — through **either** caller. The agent API
  refuses it in `becameLive` (unchanged `status` and `hold_for_review`), and since #9680 the editor
  refuses it with the same predicate: saving a live article, even via "Save & Republish", submits
  nothing. This used to notify and lean on the 24-hour window below, which was wrong — a window
  bounds repeats, it cannot tell a re-publish from an edit, so an edit saved the next day submitted a
  URL that had not changed;
- unpublishing;
- re-publishing the same URL within 24 hours (`blog_posts.indexnow_submitted_at` records the last
  attempt);
- bulk submission — deliberately **not** part of the publish path (see the backfill below).

**When it fails.** The publish still succeeds — the article is live either way — and there is no
retry. The failure is logged instead. Filter the Pages/Cloudflare logs for `[indexnow]`. These are
the shapes the path produces:

| Log line | Meaning | What to do |
|---|---|---|
| `submitted (status 200)` | accepted | nothing |
| `submitted (status 202)` | received, the endpoint is verifying the key — the normal answer to a key's **first** submission | nothing |
| `submit failed (status 403)` | the key file was not found at the host root | check the `curl` below; the file did not deploy |
| `submit failed (status 422)` | a URL does not belong to the host, or the key does not match the protocol's schema | check `host`/`urlList` in the payload |
| `submit failed (status 400)` | the payload itself was rejected | check `host`/`key`/`keyLocation` in `_shared/indexnow.ts` |
| `submit failed (status 429)` | **rate-limited** — you are submitting too often | nothing on the publish path (the 24 h window prevents it); if a hand-run backfill triggers this, stop and retry tomorrow |
| `submit failed (status 5xx)` | the endpoint is failing — a vendor-side fault, not ours | nothing urgent; the next publish of a *different* article is unaffected |
| `submit failed (no status — timeout/network)` | the request did not complete inside the timeout, or the network refused it | same — nothing to do; a submission is best-effort |
| `submit failed (unusable url)` | `SITE_URL` and the slug did not form a valid URL | a code/config fault, not a vendor one — fix `SITE_URL` |
| `stamp failed (supabase <n>)` | the submission was attempted but the 24-hour window was **not recorded** (the control-plane write failed) | nothing to do, but do **not** treat it as deduped: a re-publish within 24 h will submit again |
| `stamp failed (upstream unreachable)` | same — the window was **not recorded**, because the network failed before the write landed | as above |
| `skipped (submitted <ts>)` | inside the 24-hour window | nothing |
| `skipped (state unreadable, supabase 400)` | the column is not in the schema — what a deploy that ran **ahead of its migration** looks like | apply the migration, then re-publish (or backfill by hand) — until then **nothing is submitted** and the publish still succeeds |
| `skipped (state unreadable, supabase 401\|403\|5xx)` | the read failed for another reason: a rotated/wrong service-role key, or a Supabase fault | check the key / the Supabase status — **the migration will not help here**. Nothing was submitted |
| `skipped (state unreadable, upstream unreachable)` | the state read timed out or the network failed — **not** a migration problem | nothing urgent; the publish is live and the next publish of that article will submit |
| `skipped (state unreadable, no row)` | the row was gone when the stamp was read (a concurrent delete) | nothing — but note the state was unknown, so nothing was submitted |
| `skipped (not live: status=…, hold_for_review=…)` | the console asked for a submission and the row is not publicly readable (a draft, or a published-but-held post), so nothing was submitted and the endpoint answered 409 `not_live` | this is the answer to "why was my publish not submitted?" — clear the hold, then publish again |
| `admin path read failed (supabase <n>)` | the editor's endpoint could not read the row, so it answered 503 `skipped-unreadable` and submitted nothing | check the service-role key and Supabase status — the migration is **not** implicated |
| `admin path read failed (upstream unreachable)` | same, when the read timed out or the network failed | as above; nothing was submitted |
| `unexpected failure` | a bug-shaped error inside the notification | file it; the publish itself already succeeded |

⚠️ **The admin console reaches the notification through its own endpoint.** The console writes the
status change directly to Supabase, so it never passes through the agent API — the editor therefore
calls `POST /blog/api/notify-publish { slug }` after a publish save (#9803). That endpoint answers
**409 `not_live`** for anything the public cannot read — a draft, or a published-but-held post — so it
cannot be used to nominate a dead URL. If you publish by editing the row directly in Supabase, nothing
is submitted.

The endpoint answers with a `result`, and it is an OUTCOME, not a success flag: `submitted` (the
vendor accepted), `submit-failed` (the attempt was made and the vendor rejected it or did not answer —
read the corresponding `submit failed` log line above for which), `skipped-window` (inside the 24h
window) or `skipped-unreadable` (the state could not be read, so nothing was submitted). Only
`submitted` means an engine received the URL. A `skipped-unreadable` from the endpoint's own row read
arrives as a **503**; the same arm from the submission stamp arrives as a 200 carrying that result.
The console logs every arm other than `submitted` as `[indexnow] <slug>: <arm>`, so the browser console
and the server log answer the same question.

⚠️ **Known limit of the 24-hour window.** The stamp is per post *row* and is read before the
submission and written after it. Two publish transitions of the same post that overlap (both read the
old stamp while the first submission is in flight), or an unpublish → delete → re-create of the same
slug, can therefore each submit once. It takes a deliberate double action within seconds, so the
exposure is one extra submission — not a flood — but it is not zero.

### The key file

The key is a public value, checked in rather than a secret: the endpoint proves we own the host by
fetching `https://premiselabs.co/<key>.txt`, so the file must be readable by anyone. It is
committed at `website/<key>.txt` (that directory is the deploy root) and its only content is the key.
After a deploy, this must answer 200 with the key alone:

```bash
KEY=$(grep -o 'INDEXNOW_KEY = "[a-f0-9]*"' website/functions/blog/_shared/indexnow.ts | cut -d'"' -f2)
curl -sS -D- "https://premiselabs.co/$KEY.txt"
```

That command is a spot check, not the gate. `deploy-pages` asserts the deployed surface in two
**blocking** post-deploy steps, each in the job that deploys the surface it speaks about. `deploy`
(`Post-deploy — the IndexNow key file and notify route are live (#9680)`) asserts 200, `text/plain`,
and a body byte-identical to the constant the submitter sends — a trailing newline answers 403 to
every submission, so the byte count is compared, not just the text. It reads the file through a
per-run nonce and refuses a `cf-cache-status: HIT` answer, so a cached copy of the previous
deployment cannot satisfy it (#4050), and then reads the canonical URL the endpoint is handed, which
is where the file has to be intact as well — that URL is `https://premiselabs.co/<key>.txt`, because
since #11765 the endpoint is told `host=premiselabs.co` and resolves `keyLocation` against it. It also
asserts that `/blog/api/notify-publish` still refuses an anonymous caller with its admin gate — that
probe is on the PRODUCT host (`tortoise.premiselabs.co`), not on the marketing origin: `/blog/api/*`
is deliberately excluded from the `/blog*` 301, so it is the one blog surface the retired host still
serves. `deploy-dashboard`
(`Post-deploy — the app-origin IndexNow proxy answers its session gate (#9680)`) asserts the hop the
console actually calls: that the app-origin proxy route exists and answers its own session gate. It is
the route's presence that one proves, not the upstream handler — an anonymous call is refused at the
cookie check, before anything is forwarded. No credential is needed and nothing is written.

### Backfilling the articles published before this existed

Backfill is a **deliberate, one-off operator act** — one request, by hand, once the key file above is
verified live. The publish handler has no bulk path on purpose: a loop there is a submission flood
waiting for a retry.

> **OVERRIDES:** indexnow.org's FAQ answers "Should I submit URLs that changed before I started using
> IndexNow?" with **"No"** (it points at sitemaps with accurate `lastmod` instead) — this one-off
> submits five URLs once, deliberately, because those articles shipped before the capability existed
> and their `lastmod` alone would not surface them. It is not a precedent for retroactive bulk
> submission, and the publish path must never grow one.

```bash
KEY=$(grep -o 'INDEXNOW_KEY = "[a-f0-9]*"' website/functions/blog/_shared/indexnow.ts | cut -d'"' -f2)
curl -sS -o /dev/null -w '%{http_code}\n' -X POST https://api.indexnow.org/indexnow \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d "{\"host\":\"premiselabs.co\",\"key\":\"$KEY\",
       \"keyLocation\":\"https://premiselabs.co/$KEY.txt\",
       \"urlList\":[\"https://premiselabs.co/blog\",
         \"https://premiselabs.co/blog/state-of-agentic-memory-2026\",
         \"https://premiselabs.co/blog/agent-memory-software-engineering-bottleneck\",
         \"https://premiselabs.co/blog/types-of-agent-memory\",
         \"https://premiselabs.co/blog/agents-dont-need-more-memory-they-need-a-world-model\"]}"
```

A `200` or `202` means accepted. A `403` means the key file was not found at the host root (deploy it
first); a `422` means a URL does not belong to the host.

---

## What is *not* supported

- Raw HTML — escaped, publishes as text.
- Footers/footnote syntax, definition lists, `<details>`.
- Autolinked bare URLs — link them explicitly.
- Anything requiring a custom `id`: heading anchors are generated from heading text.
