/**
 * blog-api — typed functions over supabase-js for the Tortoise blog CMS.
 *
 * The `blog_posts` reads/writes and the `blog-images` uploads ride the BFF-backed
 * Supabase client (`src/lib/backend.ts`): each `rest/v1`/`storage/v1` request is
 * rewritten to the same-origin `/api/sb/*` Token Handler, which attaches the
 * server-minted credential. For the BFF session the browser holds only the
 * HttpOnly `__Host-session` — the JS-readable `sb-tortoise-auth-token` cookie is
 * gone (#4178, parent #3501).
 * The `/blog/api/*` calls below ride the BFF session the same way.
 * (RLS: blog_posts admin_all policy gates on is_admin() membership — migration 20260827000001).
 * No service-role keys client-side.
 *
 * Status model (plan W4): draft → published → archived (terminal);
 * published → draft (unpublish / request-changes clears review state).
 * Review queue (W2) = agent-drafts (status=draft) + unreviewed published
 * (status='published' AND reviewed_at IS NULL) + held (hold_for_review=true).
 */

import { bff, SUPABASE_URL } from '@/lib/backend';
import type { BlogPostRow, BlogPostInsert, BlogPostUpdate } from '@/lib/types';

export type { BlogPostRow };

export type PostStatus = BlogPostRow['status'];

export interface QueueItem {
  kind: 'agent-draft' | 'unreviewed-published' | 'held';
}

export function queueKind(post: BlogPostRow): QueueItem['kind'] | null {
  if (post.hold_for_review && post.status !== 'archived') return 'held';
  if (post.status === 'published' && !post.reviewed_at) return 'unreviewed-published';
  if (post.status === 'draft') return 'agent-draft';
  return null;
}

export const POST_SELECT = `
  id, slug, title, body, excerpt, cover_image_url, tags, author, author_image_url, status,
  meta_title, meta_description, published_at, published_by, created_by,
  reviewed_by, reviewed_at, review_note, hold_for_review, created_at, updated_at
`;

/**
 * The shipped author identity (#1383). Must agree with the DB `author` DEFAULT
 * (migration 20261021000001) and `DEFAULT_AUTHOR` in
 * website/functions/blog/_lib.ts — a create default that disagrees with either
 * prints a different author for the same post depending on which path wrote it.
 */
export const DEFAULT_AUTHOR = 'Daniel Ospina';
/** The shipped avatar, also applied by the migration's backfill. */
export const DEFAULT_AUTHOR_IMAGE_URL =
  'https://tortoise.premiselabs.co/blog/author-daniel-ospina.jpg';

/** All posts for the admin surface (admin RLS allows SELECT ALL). */
export async function listPosts(): Promise<BlogPostRow[]> {
  const { data, error } = await bff
    .from('blog_posts')
    .select(POST_SELECT)
    .order('updated_at', { ascending: false });
  if (error) throw error;
  return (data ?? []) as BlogPostRow[];
}

/** Review queue — the three item kinds from plan W2 (archived rows excluded — archive is terminal). */
export async function listQueue(): Promise<BlogPostRow[]> {
  const { data, error } = await bff
    .from('blog_posts')
    .select(POST_SELECT)
    .or(`status.eq.draft,and(status.eq.published,reviewed_at.is.null),hold_for_review.eq.true`)
    .neq('status', 'archived')
    .order('updated_at', { ascending: false });
  if (error) throw error;
  return (data ?? []) as BlogPostRow[];
}

export async function getPost(id: string): Promise<BlogPostRow | null> {
  const { data, error } = await bff
    .from('blog_posts')
    .select(POST_SELECT)
    .eq('id', id)
    .maybeSingle();
  if (error) throw error;
  return (data as BlogPostRow | null) ?? null;
}

export async function createPost(input: Partial<BlogPostRow>): Promise<BlogPostRow> {
  const record = sanitizeInsert(input);
  const { data, error } = await bff
    .from('blog_posts')
    .insert(record)
    .select(POST_SELECT)
    .single();
  if (error) throw error;
  return data as BlogPostRow;
}

export async function updatePost(id: string, patch: Partial<BlogPostRow>): Promise<BlogPostRow> {
  const record = sanitizeUpdate(patch);
  const { data, error } = await bff
    .from('blog_posts')
    .update(record)
    .eq('id', id)
    .select(POST_SELECT)
    .single();
  if (error) throw error;
  return data as BlogPostRow;
}

// ── Status transitions (plan W2/W4 semantics) ─────────────────────────────

export interface AuditIdentity {
  /** user id (owner) — written to published_by / reviewed_by */
  userId: string;
}

/**
 * Publish: status → published with audit fields. Republish semantics (W2):
 * a subsequent publish re-enters the review queue (reviewed_at=NULL) — never
 * silently pre-reviewed. hold_for_review is NOT cleared here (E2E-2's
 * "clear hold" is its own action).
 */
export async function publishPost(post: BlogPostRow, identity: AuditIdentity): Promise<BlogPostRow> {
  const updated = await updatePost(post.id, {
    status: 'published',
    published_at: new Date().toISOString(),
    published_by: identity.userId,
    reviewed_by: null,
    reviewed_at: null,
  });
  // #9803: the drafts-queue one-click Publish is the OTHER publish entry point in
  // this console, and it never passes through the editor form's save. Without
  // this line the whole agent-draft queue publishes unsubmitted. The endpoint
  // re-checks "live" itself, so a held row answers 409 and nothing is submitted.
  if (updated.slug) void notifyPublished(updated.slug);
  return updated;
}

/** Unpublish: status → draft, clears review state, drops stale review notes. */
export async function unpublishPost(post: BlogPostRow): Promise<BlogPostRow> {
  const updated = await updatePost(post.id, {
    status: 'draft',
    published_at: null,
    published_by: null,
    reviewed_by: null,
    reviewed_at: null,
    review_note: null,
  });
  void purgePostCache(post.slug); // #1865: stale 200 must not survive unpublish
  return updated;
}

/** Mark reviewed — leaves the queue (E2E-3). */
export async function markReviewedPost(post: BlogPostRow, identity: AuditIdentity): Promise<BlogPostRow> {
  return updatePost(post.id, {
    reviewed_by: identity.userId,
    reviewed_at: new Date().toISOString(),
  });
}

/**
 * Request changes (W2): status → draft + review_note (the note survives the
 * transition; the agent reads it and rewrites via the agent API PATCH).
 * Archived posts are terminal — refuse rather than corrupting the row.
 */
export async function requestChangesPost(post: BlogPostRow, note: string): Promise<BlogPostRow> {
  if (post.status === 'archived') {
    throw new Error('Archived posts are terminal — cannot request changes');
  }
  const updated = await updatePost(post.id, {
    status: 'draft',
    published_at: null,
    published_by: null,
    reviewed_by: null,
    reviewed_at: null,
    review_note: note.trim(),
  });
  void purgePostCache(post.slug); // #1865: request-changes → draft on a published post
  return updated;
}

/** Archive — terminal (no transitions out; trigger-enforced). */
export async function archivePost(post: BlogPostRow): Promise<BlogPostRow> {
  const updated = await updatePost(post.id, { status: 'archived' });
  void purgePostCache(post.slug); // #1865: archive must not leave a stale 200
  return updated;
}

/** Clear hold_for_review (E2E-2 after-clear step — post goes public everywhere). */
export async function clearHoldPost(post: BlogPostRow): Promise<BlogPostRow> {
  const updated = await updatePost(post.id, { hold_for_review: false });
  // #9803, the MIRROR of the publish guard: clearing the hold on an already-
  // published post is the transition that makes its URL live, so it is the
  // event worth submitting. The endpoint re-checks "live" itself (a held post
  // answers 409), so firing here on a draft is a no-op by construction.
  if (updated.status === 'published' && updated.slug) void notifyPublished(updated.slug);
  return updated;
}

// ── Input sanitization (mirrors the agent API zod surface) ────────────────

function sanitizeInsert(input: Partial<BlogPostRow>): BlogPostInsert {
  const record: BlogPostInsert = {
    title: input.title,
    slug: input.slug,
    body: input.body ?? '',
    tags: input.tags ?? [],
    author: input.author ?? DEFAULT_AUTHOR,
    author_image_url: input.author_image_url ?? null,
    status: input.status ?? 'draft',
    hold_for_review: input.hold_for_review ?? false,
    created_by: input.created_by ?? null,
  };
  if (input.excerpt !== undefined) record.excerpt = input.excerpt;
  if (input.cover_image_url !== undefined) record.cover_image_url = input.cover_image_url;
  if (input.meta_title !== undefined) record.meta_title = input.meta_title;
  if (input.meta_description !== undefined) record.meta_description = input.meta_description;
  if (input.review_note !== undefined) record.review_note = input.review_note;
  if (input.published_at !== undefined) record.published_at = input.published_at;
  if (input.published_by !== undefined) record.published_by = input.published_by;
  return record;
}

function sanitizeUpdate(patch: Partial<BlogPostRow>): BlogPostUpdate {
  const record: BlogPostUpdate = {};
  if (patch.title !== undefined) record.title = patch.title;
  if (patch.slug !== undefined) record.slug = patch.slug;
  if (patch.body !== undefined) record.body = patch.body;
  if (patch.status !== undefined) record.status = patch.status;
  if (patch.author !== undefined) record.author = patch.author;
  if (patch.author_image_url !== undefined) record.author_image_url = patch.author_image_url;
  if (patch.excerpt !== undefined) record.excerpt = patch.excerpt;
  if (patch.cover_image_url !== undefined) record.cover_image_url = patch.cover_image_url;
  if (patch.meta_title !== undefined) record.meta_title = patch.meta_title;
  if (patch.meta_description !== undefined) record.meta_description = patch.meta_description;
  if (patch.review_note !== undefined) record.review_note = patch.review_note;
  if (patch.published_at !== undefined) record.published_at = patch.published_at;
  if (patch.published_by !== undefined) record.published_by = patch.published_by;
  if (patch.reviewed_by !== undefined) record.reviewed_by = patch.reviewed_by;
  if (patch.reviewed_at !== undefined) record.reviewed_at = patch.reviewed_at;
  if (patch.tags !== undefined) record.tags = patch.tags;
  if (patch.hold_for_review !== undefined) record.hold_for_review = patch.hold_for_review;
  return record;
}

// ── Save contract helpers (shared with PostEditor's save mutation) ────────

/** Slug contract — lowercase letters/numbers separated by single dashes. */
export const SLUG_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
export const MAX_SLUG_LENGTH = 100;
export const MAX_TAGS = 10;

export function isValidSlug(slug: string): boolean {
  return SLUG_RE.test(slug) && slug.length <= MAX_SLUG_LENGTH;
}

/** Split a comma-separated tag input into a clean tag array. */
export function parseTags(raw: string): string[] {
  return raw
    .split(',')
    .map(t => t.trim())
    .filter(Boolean);
}

/** Client-side tag-cap check — returns an error message or null (max 10). */
export function tagsError(raw: string): string | null {
  return parseTags(raw).length > MAX_TAGS ? `Too many tags — max ${MAX_TAGS}` : null;
}

/** Form fields that flow into the saved record (subset of PostFormData). */
export interface SaveFormFields {
  title: string;
  slug: string;
  excerpt: string;
  cover_image_url: string;
  tags: string;
  author: string;
  author_image_url: string;
  meta_title: string;
  meta_description: string;
  hold_for_review: boolean;
}

export type SaveMode = 'draft' | 'publish';

/**
 * Build the record for a save (draft or publish) from form fields + the
 * editor's CURRENT body. Pure — no I/O, so it is unit-testable and the
 * mutation reads current state at execution time (stale-closure guard).
 */
export function buildSaveRecord(
  form: SaveFormFields,
  body: string,
  mode: SaveMode,
  userId: string,
): Partial<BlogPostRow> {
  const tags = parseTags(form.tags);
  if (tags.length > MAX_TAGS) {
    throw new Error(`Too many tags — max ${MAX_TAGS}`);
  }

  const record: Partial<BlogPostRow> = {
    title: form.title,
    slug: form.slug,
    body,
    excerpt: form.excerpt.trim() || null,
    cover_image_url: form.cover_image_url || null,
    // Blank author → the shipped author (never an empty byline). Blank avatar →
    // NULL, which the article page renders as the name ALONE; `''` would not be
    // nullish and would ship <img src="">.
    author: form.author.trim() || DEFAULT_AUTHOR,
    author_image_url: form.author_image_url.trim() || null,
    tags,
    meta_title: form.meta_title.trim() || null,
    meta_description: form.meta_description.trim() || null,
    hold_for_review: form.hold_for_review,
  };

  if (mode === 'publish') {
    record.status = 'published';
    record.published_at = new Date().toISOString();
    record.published_by = userId;
    // Republish semantics (W2): a publish always re-enters the review
    // queue (reviewed_at=NULL) — never silently pre-reviewed.
    record.reviewed_by = null;
    record.reviewed_at = null;
  } else {
    // Save as draft. If the post was published this is an unpublish —
    // the caller confirms first (human gate, plan W2).
    record.status = 'draft';
    record.published_at = null;
    record.published_by = null;
    record.reviewed_by = null;
    record.reviewed_at = null;
  }

  return record;
}

// ── Image upload (plan §4 blog-images contract) ───────────────────────────

// ── Edge-cache purge (#1865) ──────────────────────────────────────────────
// Best-effort, server-side only (admin-gated /blog/api/purge). The editor
// writes status changes directly to Supabase, so unpublish/archive must
// explicitly purge the article URL from the Cloudflare edge cache or a stale
// 200 survives up to the cache TTL. Fail-open: purge errors never block save.
let purgeInFlight = new Map<string, Promise<void>>();

export async function purgePostCache(slug: string): Promise<void> {
  if (!slug) return;
  const key = slug;
  const existing = purgeInFlight.get(key);
  if (existing) return existing;
  const run = (async () => {
    try {
      // #3501/#4171: no token to attach — the HttpOnly `__Host-session` cookie
      // rides along on this same-origin request, and the app-origin /blog/api
      // proxy attaches the server-minted credential upstream. Attaching a bearer
      // token here was the exposure.
      await fetch('/blog/api/purge', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slug }),
        // Bounded for the same reason as the notification below, against this
        // function's own queue (`purgeInFlight`): a request that never settles
        // would keep its slot, and every later purge for that slug would queue
        // behind it and never run.
        signal: AbortSignal.timeout(15_000),
      });
    } catch {
      // fail-open — purge is best-effort correctness, never blocks the write
    } finally {
      purgeInFlight.delete(key);
    }
  })();
  purgeInFlight.set(key, run);
  return run;
}

// ── IndexNow on publish (#9803) ───────────────────────────────────────────
// Best-effort, server-side only (admin-gated /blog/api/notify-publish). The
// editor writes status directly to Supabase, so it bypasses the agent API's
// publish transition — which was the ONLY place IndexNow fired. This is the
// editor's seam onto the same submission path: the endpoint re-reads the row
// with the service role and refuses an unpublished slug (409), so the browser
// cannot nominate a URL.
//
// Triggered by the THREE console write paths that can make a row publishable:
// the editor form's publish save (`save.ts`), the drafts-queue one-click Publish
// (`publishPost`), and clearing a hold (`clearHoldPost`). Fail-open: a
// notification never blocks or fails a save.
//
// ⚠️ EACH CALLER DECIDES WHETHER ITS WRITE IS A TRANSITION; this function does
// not, and neither does the endpoint (it answers "is this row live NOW?"). The
// editor save is the only one of the three reachable on a post that is BOTH
// published AND already live — its publish button reads "Save & Republish" — so
// no transition can be inferred from the fact that it fired, and it is the one
// that must gate on the rule (`lib/publish-transition.ts`). The other two are
// transition-only by construction, and NOT for the same reason as each other:
// the drafts-queue Publish is bounded by its render guard (`status === 'draft'`),
// while Clear-hold IS reachable on a published row by design and is bounded by
// its own function's `updated.status === 'published'` — a render state cannot
// classify a transition, and that button is rendered for a held draft too.
//
// ⚠️ Do not read the paragraph above as "the other two are safe because of their
// buttons". Widening either bound makes that call site an untransitioned
// submitter; both are pinned in `tests/test_blog_publish_notify_admin.py`.
//
// Repeat calls are SERIALISED, not dropped. The pair that makes dropping visible
// is queue-Publish-then-clear-hold: the first submission is refused 409
// `not_live` (the row is held), and the clear-hold is the transition that
// actually makes it live — returning the in-flight promise would leave that
// publish unsubmitted with nothing logged. Dedupe buys nothing here anyway: the
// endpoint re-checks the row and the 24h window server-side.
let notifyInFlight = new Map<string, Promise<void>>();

export async function notifyPublished(slug: string): Promise<void> {
  if (!slug) return;
  const key = slug;
  const previous = notifyInFlight.get(key) ?? Promise.resolve();
  const run = previous.then(async () => {
    try {
      // #3501/#4171: no token to attach — the HttpOnly `__Host-session` cookie
      // rides along on this same-origin request, and the app-origin /blog/api
      // proxy attaches the server-minted credential upstream.
      const res = await fetch('/blog/api/notify-publish', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slug }),
        // Bounded like the server's own reads (3s row + 5s window): without this
        // one request that never settles keeps its slot in `notifyInFlight`, and
        // every later notification for that slug queues behind it and never runs.
        signal: AbortSignal.timeout(15_000),
      });
      // The endpoint answers with an OUTCOME, and an outcome nobody reads is not
      // an improvement on a boolean: every arm other than `submitted` is
      // surfaced, so "why was my publish not submitted?" has an answer in the
      // console as well as in the server log. Not a toast: a skipped
      // notification is normal (the 24h window), and a publish never fails here.
      const body = (await res.json().catch(() => ({}))) as { result?: string; error?: string };
      const result = body.result ?? (res.ok ? "unknown" : body.error ?? `http-${res.status}`);
      if (result !== 'submitted') {
        console.warn(`[indexnow] ${slug}: ${result}`);
      }
    } catch {
      // fail-open — a missed notification is never a failed publish
    } finally {
      // only the LAST request in the chain clears the slot; an earlier one
      // finishing must not delete a successor's entry
      if (notifyInFlight.get(key) === run) notifyInFlight.delete(key);
    }
  });
  notifyInFlight.set(key, run);
  return run;
}

// ── AI generation (#1861 generate-seo, #1863 generate-cover) ─────────────
// Server-side only (admin-gated /blog/api/*, reached through the app-origin
// same-origin proxy #4171 — for the BFF session the browser holds no credential).
// Fail-open for the caller: generation errors surface as thrown errors the
// editor catches (toast) — generation never blocks save.

export interface GenerateSeoResult {
  slug: string;
  excerpt: string;
  tags: string[];
  meta_title: string;
  meta_description: string;
  /**
   * The keyword the response is verified against, or `null` when none could be
   * derived. Read it together with `keyword_ok`.
   */
  primary_keyword: string | null;
  /**
   * Whether the returned `meta_title`/`meta_description` are the MODEL'S OWN
   * text with `primary_keyword` in them, unshortened by the length caps.
   *
   * It does NOT promise the field is byte-identical to the raw model output —
   * the contract normalises trailing punctuation and removes a brand suffix the
   * model wrote. It promises the keyword is the model's own placement and no cap
   * cut it.
   *
   * ⛔ Deliberately CONSERVATIVE, and narrower than the #8293 contract of
   * "the returned fields contain the keyword" (which the repair always
   * satisfies). `false` means the model needed help — it omitted the keyword, or
   * wrote a field past its cap — so the returned meta is not purely the model's
   * work. Treat `false` as "consider regenerating", NOT as "the keyword is
   * missing": the keyword IS present, because the repair guarantees it. `null`
   * means no keyword was derived and nothing was verified — never a success.
   */
  keyword_ok: boolean | null;
  provider: string;
  input_tokens: number;
  output_tokens: number;
  cost_estimate: number;
}

export async function generateSeo(input: {
  title: string;
  body: string;
  tags: string[];
}): Promise<GenerateSeoResult> {
  const res = await fetch('/blog/api/generate-seo', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (!res.ok) {
    throw new Error((body.message as string) || `Generation failed (${res.status})`);
  }
  return body as unknown as GenerateSeoResult;
}

export interface GenerateCoverResult {
  image_url: string;
  provider: string;
  cost_estimate: number;
  mode: 'founder' | 'abstract';
}

export async function generateCover(input: {
  title: string;
  tags: string[];
  mode: 'founder' | 'abstract';
  slug?: string;
}): Promise<GenerateCoverResult> {
  const res = await fetch('/blog/api/generate-cover', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (!res.ok) {
    throw new Error((body.message as string) || `Generation failed (${res.status})`);
  }
  return body as unknown as GenerateCoverResult;
}


export const IMAGE_BUCKET = 'blog-images';
export const MAX_IMAGE_BYTES = 5 * 1024 * 1024; // 5MB cap
export const IMAGE_MIME_TYPES = new Set(['image/jpeg', 'image/png', 'image/webp']);

/**
 * SanitizeObjectKey — path-traversal guard for storage object keys.
 * Contract (plan §4 / issue #1793): basename only, strip `..`, `/`,
 * backslash from filenames. Also strips control chars + spaces so the key
 * round-trips through URL encoding cleanly.
 *
 * Everything left that is not `[A-Za-z0-9._-]` becomes `_` (#8908). Storage
 * rejects a key with a non-ASCII byte outright (`Invalid key`), so a file
 * named after a headline — `AI’s new bottleneck.png`, whose apostrophe is
 * U+2019 — failed to upload with no hint about why. Mapping to ASCII here
 * keeps the key valid for every input instead of rejecting a filename the
 * user cannot see anything wrong with.
 */
export function sanitizeObjectKey(filename: string): string {
  // Basename only — strips any directory components (Windows + POSIX).
  let base = filename.replace(/\\/g, '/').split('/').pop() ?? '';
  // Remove any residual path-traversal sequences.
  base = base.replace(/\.\./g, '');
  base = base.replace(/[/\\]/g, '');
  // Every run outside the storage key alphabet → ONE underscore: control
  // chars, whitespace, non-ASCII letters, typographic punctuation, emoji.
  // Collapsing the run is what keeps `café crème.PNG` at `caf_cr_me.PNG`
  // rather than `caf__cr_me.PNG`, and a CJK name at `_.png` rather than
  // `______.png` (#8908).
  base = base.replace(/[^A-Za-z0-9._-]+/g, '_');
  return base;
}

/**
 * Validate + upload an image to the blog-images bucket.
 * Path: {slug}/{timestamp}-{sanitized-filename}; 5MB cap; jpeg/png/webp only.
 * Returns the public CDN URL.
 */
export async function uploadBlogImage(file: File, slug: string): Promise<string> {
  if (!IMAGE_MIME_TYPES.has(file.type)) {
    throw new Error('Unsupported image type — use JPEG, PNG, or WebP');
  }
  if (file.size > MAX_IMAGE_BYTES) {
    throw new Error('Image too large — max 5MB');
  }
  // Slug is user-controlled until the post is saved — never trust it in the
  // storage key. Invalid slugs fall back to the 'draft' folder (the same
  // fallback the editor uses for unsaved posts).
  const folder = isValidSlug(slug) ? slug : 'draft';
  const safe = sanitizeObjectKey(file.name);
  const filename = `${Date.now()}-${safe || 'image'}`;
  const path = `${folder}/${filename}`;

  const { error } = await bff.storage.from(IMAGE_BUCKET).upload(path, file, {
    contentType: file.type,
    cacheControl: '31536000',
  });
  if (error) throw error;

  const { data } = bff.storage.from(IMAGE_BUCKET).getPublicUrl(path);
  return data.publicUrl;
}

const STORAGE_OBJECT_PREFIX = `/storage/v1/object/public/${IMAGE_BUCKET}/`;

/**
 * Delete an image object from its public URL (cover removal).
 * Only deletes when the URL belongs to THIS Supabase project and points at
 * the blog-images public object path — arbitrary external URLs are ignored
 * (never let an attacker point the delete at another bucket/object).
 */
export async function deleteBlogImage(publicUrl: string): Promise<void> {
  if (!publicUrl) return;
  let url: URL;
  try {
    url = new URL(publicUrl);
  } catch {
    return; // not a parseable URL — nothing to delete
  }

  const projectOrigin = new URL(SUPABASE_URL).origin;
  if (url.origin !== projectOrigin) return;
  if (!url.pathname.startsWith(STORAGE_OBJECT_PREFIX)) return;

  const path = url.pathname.slice(STORAGE_OBJECT_PREFIX.length);
  if (!path) return;
  const { error } = await bff.storage.from(IMAGE_BUCKET).remove([path]);
  if (error) throw error;
}
