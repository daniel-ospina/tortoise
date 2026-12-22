// Agent image upload API — issue #17059.
//
// POST /blog/api/images — upload a PNG, JPEG, or WebP image into the
// `blog-images` Supabase Storage bucket and return its public CDN URL so
// agents authoring posts via `POST/PATCH /blog/api/posts` can attach cover
// images and inline diagrams without manual drag-and-drop in the Blog Admin UI.
//
// Auth: X-Agent-Key header via shared `_shared/agent-auth.ts` (same sha256
// lookup, 401/404 contract, and per-isolate rate limiting as `/blog/api/posts`).
//
// Security invariants (mirroring `generate-cover.ts` and `uploadBlogImage`):
//   - Magic-byte sniff IS the sole MIME authority — never trust client
//     `Content-Type` or filename extension (blocks SVG/HTML/JS/WAV/AVI polyglots).
//   - Size capped at 5 MiB decoded (7.5 MB raw request body cap for base64/multipart).
//   - Storage folder derived via `isValidSlug(slug) ? slug : "draft"` and filename
//     stem strictly sanitized to `[a-z0-9-]` (≤60 chars) + timestamp + random UUID
//     prefix + sniffed extension, eliminating path traversal and collisions.
//   - Uploads with `x-upsert: false` using server-side `SUPABASE_SERVICE_ROLE_KEY`.

import { type Env, HSTS } from "../_lib.ts";
import { authenticate, rateLimited, type RateLimit } from "../_shared/agent-auth.ts";
import { isValidSlug } from "../_shared/slug.ts";

const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
// 5 MiB binary expands to ~6.99 MB in base64; allow headroom for JSON/multipart envelope.
const MAX_REQUEST_BYTES = 7_500_000;
const MAX_STEM_LEN = 60;

const IMAGE_RATE: RateLimit = {
  windowMs: 60_000,
  burst: 30,
  dayMs: 86_400_000,
  day: 200,
};

type SniffedImage = { mime: "image/png" | "image/jpeg" | "image/webp"; ext: "png" | "jpg" | "webp" };

function json(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": "no-store",
      ...HSTS,
    },
  });
}

function err(status: number, code: string, message: string): Response {
  return json({ error: code, message }, status);
}

/** Magic-byte sniff — sole authority for image MIME type and extension. */
export function sniffImage(bytes: Uint8Array): SniffedImage | null {
  if (bytes.length < 12) return null;
  // JPEG: FF D8 FF
  if (bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) {
    return { mime: "image/jpeg", ext: "jpg" };
  }
  // PNG: 89 50 4E 47 0D 0A 1A 0A
  if (
    bytes[0] === 0x89 &&
    bytes[1] === 0x50 &&
    bytes[2] === 0x4e &&
    bytes[3] === 0x47 &&
    bytes[4] === 0x0d &&
    bytes[5] === 0x0a &&
    bytes[6] === 0x1a &&
    bytes[7] === 0x0a
  ) {
    return { mime: "image/png", ext: "png" };
  }
  // WebP: RIFF....WEBP (rejects WAV/AVI RIFF polyglots)
  if (
    bytes[0] === 0x52 &&
    bytes[1] === 0x49 &&
    bytes[2] === 0x46 &&
    bytes[3] === 0x46 &&
    bytes[8] === 0x57 &&
    bytes[9] === 0x45 &&
    bytes[10] === 0x42 &&
    bytes[11] === 0x50
  ) {
    return { mime: "image/webp", ext: "webp" };
  }
  return null;
}

/** Sanitize an optional caller filename to a safe lowercase slug stem (no path/ext). */
export function sanitizeStem(raw: string): string {
  // Take only the trailing path segment across both POSIX and Windows separators.
  const base = raw.split(/[\\/]/).pop() ?? "";
  // Drop a trailing file extension so `.svg` / `.png` does not double up.
  const withoutExt = base.replace(/\.[a-z0-9]{1,8}$/i, "");
  const clean = withoutExt
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, MAX_STEM_LEN)
    .replace(/-+$/g, "");
  return clean || "image";
}

const BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;

function decodeBase64(b64: string): { ok: true; bytes: Uint8Array } | { ok: false; reason: "too_large" | "invalid" } {
  const cleaned = b64.replace(/\s+/g, "");
  if (!cleaned || cleaned.length % 4 !== 0 || !BASE64_RE.test(cleaned)) {
    return { ok: false, reason: "invalid" };
  }
  const padding = cleaned.endsWith("==") ? 2 : cleaned.endsWith("=") ? 1 : 0;
  const estimated = Math.floor((cleaned.length * 3) / 4) - padding;
  if (estimated > MAX_IMAGE_BYTES) return { ok: false, reason: "too_large" };
  try {
    const binary = atob(cleaned);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return { ok: true, bytes };
  } catch {
    return { ok: false, reason: "invalid" };
  }
}

async function readBytesBounded(request: Request, maxBytes: number): Promise<Uint8Array | null> {
  if (!request.body) return new Uint8Array(0);
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => {});
      return null;
    }
    chunks.push(value);
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    merged.set(c, offset);
    offset += c.byteLength;
  }
  return merged;
}

interface ParsedUpload {
  bytes: Uint8Array;
  slug: string;
  filename: string;
}

async function parseUpload(
  request: Request,
): Promise<{ ok: true; value: ParsedUpload } | { ok: false; response: Response }> {
  const rawContentType = request.headers.get("content-type") ?? "";
  const contentType = rawContentType.toLowerCase();

  // Bound raw request bytes for BOTH multipart and JSON so chunked streams
  // without Content-Length cannot exhaust Worker memory.
  const rawBytes = await readBytesBounded(request, MAX_REQUEST_BYTES);
  if (rawBytes === null) {
    return { ok: false, response: err(413, "payload_too_large", "request body too large") };
  }

  if (contentType.includes("multipart/form-data")) {
    let form: FormData;
    try {
      // Preserve original-case Content-Type so the multipart boundary stays intact.
      form = await new Response(rawBytes, { headers: { "content-type": rawContentType } }).formData();
    } catch {
      return { ok: false, response: err(400, "invalid_multipart", "invalid multipart/form-data body") };
    }
    const file = form.get("file");
    if (!file || typeof file === "string") {
      return { ok: false, response: err(400, "validation", "file field is required") };
    }
    if (file.size === 0) {
      return { ok: false, response: err(400, "validation", "file is empty") };
    }
    if (file.size > MAX_IMAGE_BYTES) {
      return { ok: false, response: err(413, "payload_too_large", `image exceeds max size of ${MAX_IMAGE_BYTES} bytes`) };
    }
    const bytes = new Uint8Array(await file.arrayBuffer());
    const slugField = form.get("slug");
    const filenameField = form.get("filename");
    return {
      ok: true,
      value: {
        bytes,
        slug: typeof slugField === "string" ? slugField.trim() : "",
        filename: typeof filenameField === "string" && filenameField.trim() ? filenameField.trim() : file.name || "image",
      },
    };
  }

  // Default: JSON `{ data_base64, slug?, filename? }`
  let rawParsed: unknown;
  try {
    rawParsed = JSON.parse(new TextDecoder().decode(rawBytes));
  } catch {
    return { ok: false, response: err(400, "invalid_json", "request body must be valid JSON or multipart/form-data") };
  }
  if (!rawParsed || typeof rawParsed !== "object" || Array.isArray(rawParsed)) {
    return { ok: false, response: err(400, "invalid_json", "request body must be a JSON object") };
  }
  const payload = rawParsed as { data_base64?: unknown; slug?: unknown; filename?: unknown };
  if (typeof payload.data_base64 !== "string" || !payload.data_base64.trim()) {
    return { ok: false, response: err(400, "validation", "data_base64 string is required") };
  }
  const decoded = decodeBase64(payload.data_base64);
  if (!decoded.ok) {
    if (decoded.reason === "too_large") {
      return { ok: false, response: err(413, "payload_too_large", `image exceeds max size of ${MAX_IMAGE_BYTES} bytes`) };
    }
    return { ok: false, response: err(400, "validation", "data_base64 is not valid base64") };
  }
  return {
    ok: true,
    value: {
      bytes: decoded.bytes,
      slug: typeof payload.slug === "string" ? payload.slug.trim() : "",
      filename: typeof payload.filename === "string" ? payload.filename.trim() : "image",
    },
  };
}

export const onRequestPost: PagesFunction<Env> = async ({ request, env }) => {
  if (!env.SUPABASE_URL || !env.SUPABASE_SERVICE_ROLE_KEY) {
    return err(503, "not_configured", "agent API not configured");
  }
  const auth = await authenticate(env, request);
  if (!auth.ok) {
    return err(auth.code, auth.code === 404 ? "inactive_agent" : "unauthorized", "invalid or missing X-Agent-Key");
  }
  const agent = auth.identity;
  // Namespaced per surface: the counter map is shared across endpoints, and
  // the images budget (30/min, 200/day) is stricter than the posts budget.
  if (rateLimited(`images:${agent.agentName}`, IMAGE_RATE)) {
    return err(429, "rate_limited", "rate limit exceeded");
  }

  const rawLen = request.headers.get("content-length");
  if (rawLen !== null) {
    if (!/^\d+$/.test(rawLen.trim())) {
      return err(400, "invalid_content_length", "invalid Content-Length header");
    }
    if (Number(rawLen) > MAX_REQUEST_BYTES) {
      return err(413, "payload_too_large", "request body too large");
    }
  }

  const parsed = await parseUpload(request);
  if (!parsed.ok) return parsed.response;

  const { bytes, slug, filename } = parsed.value;
  if (bytes.length === 0) {
    return err(400, "validation", "image is empty");
  }
  if (bytes.length > MAX_IMAGE_BYTES) {
    return err(413, "payload_too_large", `image exceeds max size of ${MAX_IMAGE_BYTES} bytes`);
  }

  const sniffed = sniffImage(bytes);
  if (!sniffed) {
    return err(400, "unsupported_media_type", "only PNG, JPEG, and WebP images are supported");
  }

  const folder = isValidSlug(slug) ? slug : "draft";
  const stem = sanitizeStem(filename);
  const rand = crypto.randomUUID().slice(0, 8);
  const objectName = `${Date.now()}-${rand}-${stem}.${sniffed.ext}`;
  const key = `${folder}/${objectName}`;

  const supaBase = env.SUPABASE_URL.replace(/\/+$/, "");
  let res: Response;
  try {
    res = await fetch(`${supaBase}/storage/v1/object/blog-images/${key}`, {
      method: "POST",
      headers: {
        apikey: env.SUPABASE_SERVICE_ROLE_KEY,
        Authorization: `Bearer ${env.SUPABASE_SERVICE_ROLE_KEY}`,
        "Content-Type": sniffed.mime,
        "x-upsert": "false",
      },
      body: bytes,
      signal: AbortSignal.timeout(20_000),
    });
  } catch {
    return err(503, "upstream", "supabase storage unreachable");
  }
  if (!res.ok) {
    if (res.status >= 400 && res.status < 500) {
      return err(res.status, "upstream_4xx", `supabase storage ${res.status}`);
    }
    return err(503, "upstream", `supabase storage ${res.status}`);
  }

  const publicUrl = `${supaBase}/storage/v1/object/public/blog-images/${encodeURIComponent(folder)}/${encodeURIComponent(objectName)}`;
  return json(
    {
      url: publicUrl,
      path: key,
      content_type: sniffed.mime,
      bytes: bytes.length,
    },
    201,
  );
};

export const onRequestOptions: PagesFunction<Env> = async () => {
  return new Response(null, {
    status: 204,
    headers: { Allow: "POST, OPTIONS", ...HSTS },
  });
};
