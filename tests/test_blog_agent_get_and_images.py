"""#17057 + #17059 — blog agent API GET, optimistic-lock PATCH, and image upload.

Drives the REAL exported Cloudflare Pages handlers under Node's type-stripping
loader (`--experimental-strip-types`) with `globalThis.fetch` stubbed, matching
the convention of `tests/test_blog_agent_delete_guard.py`.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests._verdict import NODE_FLOOR_STRIP_TYPES, require_node_floor

REPO_ROOT = Path(__file__).resolve().parent.parent
POSTS_FUNCTION = REPO_ROOT / "website" / "functions" / "blog" / "api" / "posts" / "[[path]].ts"
IMAGES_FUNCTION = REPO_ROOT / "website" / "functions" / "blog" / "api" / "images.ts"

AGENT = "blog-agent-1"
TS_OLD = "2026-12-21T15:00:00.123000+00:00"
TS_OLD_Z = "2026-12-21T15:00:00.123Z"
TS_OLD_DIFF_MICRO = "2026-12-21T15:00:00.123456Z"
TS_NEW = "2026-12-21T19:00:00.000000+00:00"

# Minimal valid magic-byte payloads (>= 12 bytes)
PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR").decode()
JPG_B64 = base64.b64encode(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01").decode()
WEBP_B64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WEBPVP8 ").decode()
WAV_POLYGLOT_B64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WAVEfmt ").decode()
SVG_B64 = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>").decode()

_POSTS_DRIVER = """
const mod = await import(process.argv[2]);
const cases = JSON.parse(process.argv[3]);
const out = [];
for (const c of cases) {
  const calls = [];
  const pathSegs = c.path ?? (c.method === 'POST' ? [] : [c.slug || 'test-slug']);
  globalThis.fetch = async (url, init) => {
    const u = String(url);
    const method = String((init && init.method) || 'GET').toUpperCase();
    calls.push({ url: u, method, body: (init && init.body) || null });
    if (u.includes('/rest/v1/blog_agent_keys')) {
      if (c.auth === 'unknown') return Response.json([]);
      if (c.auth === 'inactive') return Response.json([{ agent_name: c.agent || 'blog-agent-1', active: false }]);
      return Response.json([{ agent_name: c.agent || 'blog-agent-1', active: true }]);
    }
    if (u.includes('/rest/v1/blog_posts')) {
      if (method === 'GET') return Response.json(c.row ? [c.row] : []);
      if (method === 'POST') {
        const parsed = JSON.parse(String(init.body));
        return Response.json([{ id: 'post-new', slug: parsed.slug, updated_at: c.new_updated_at || '2026-12-21T20:00:00+00:00' }]);
      }
      if (method === 'PATCH') {
        if (c.empty_write) return Response.json([]);
        return Response.json([{ id: c.row.id, slug: pathSegs[0], updated_at: c.new_updated_at || '2026-12-21T20:00:00+00:00' }]);
      }
    }
    return Response.json({ success: true });
  };
  const method = c.method || 'GET';
  const handler =
    method === 'PATCH'
      ? mod.onRequestPatch
      : method === 'POST'
        ? mod.onRequestPost
        : method === 'OPTIONS'
          ? mod.onRequestOptions
          : mod.onRequestGet;
  const headers = { 'Content-Type': 'application/json' };
  if (c.auth !== 'missing') headers['X-Agent-Key'] = 'test-key';
  if (c.content_length !== undefined) headers['Content-Length'] = String(c.content_length);
  const rawBody = c.raw_body !== undefined ? c.raw_body : (c.body !== undefined ? JSON.stringify(c.body) : undefined);
  const req = new Request('https://tortoise.premiselabs.co/blog/api/posts' + (pathSegs.length ? '/' + pathSegs.join('/') : ''), {
    method,
    headers,
    body: method === 'GET' || method === 'OPTIONS' ? undefined : rawBody,
  });
  const res = await handler({
    request: req,
    env: { SUPABASE_URL: 'https://db.test', SUPABASE_SERVICE_ROLE_KEY: 'svc' },
    params: { path: pathSegs },
    waitUntil: () => {},
  });
  let body = null;
  try { body = await res.json(); } catch { body = null; }
  out.push({
    status: res.status,
    cacheControl: res.headers.get('cache-control'),
    allow: res.headers.get('allow'),
    body,
    calls,
  });
}
console.log(JSON.stringify(out));
"""

_IMAGES_DRIVER = """
const mod = await import(process.argv[2]);
const cases = JSON.parse(process.argv[3]);
const out = [];
for (const c of cases) {
  const uploads = [];
  globalThis.fetch = async (url, init) => {
    const u = String(url);
    const method = String((init && init.method) || 'GET').toUpperCase();
    if (u.includes('/rest/v1/blog_agent_keys')) {
      if (c.auth === 'unknown') return Response.json([]);
      if (c.auth === 'inactive') return Response.json([{ agent_name: 'img-agent', active: false }]);
      return Response.json([{ agent_name: 'img-agent', active: true }]);
    }
    if (u.includes('/storage/v1/object/blog-images/')) {
      const hdrs = init && init.headers ? Object.fromEntries(new Headers(init.headers).entries()) : {};
      uploads.push({
        url: u,
        method,
        contentType: hdrs['content-type'] || null,
        upsert: hdrs['x-upsert'] || null,
        byteLen: init && init.body ? init.body.byteLength : 0,
      });
      if (c.upstream_status) {
        return new Response(JSON.stringify({ error: 'upstream' }), { status: c.upstream_status });
      }
      return new Response(JSON.stringify({ Key: 'ok' }), { status: 200 });
    }
    return Response.json({ success: true });
  };

  let req;
  if (c.multipart) {
    const form = new FormData();
    if (c.oversized_multipart) {
      const big = Buffer.concat([Buffer.from('89504e470d0a1a0a', 'hex'), Buffer.alloc(7_600_000)]);
      form.append('file', new File([big], 'huge.png', { type: 'image/png' }));
    } else if (c.file_b64 !== undefined) {
      const bin = Buffer.from(c.file_b64, 'base64');
      const file = new File([bin], c.file_name || 'upload.bin', { type: c.client_mime || 'application/octet-stream' });
      form.append('file', file);
    }
    if (c.slug !== undefined) form.append('slug', c.slug);
    if (c.filename !== undefined) form.append('filename', c.filename);
    const headers = {};
    if (c.auth !== 'missing') headers['X-Agent-Key'] = 'test-key';
    req = new Request('https://tortoise.premiselabs.co/blog/api/images', {
      method: 'POST',
      headers,
      body: form,
    });
  } else {
    const headers = { 'Content-Type': 'application/json' };
    if (c.auth !== 'missing') headers['X-Agent-Key'] = 'test-key';
    if (c.content_length !== undefined) headers['Content-Length'] = String(c.content_length);
    let payload;
    if (c.oversized_json) {
      const big = Buffer.concat([Buffer.from('89504e470d0a1a0a', 'hex'), Buffer.alloc(5 * 1024 * 1024 + 64)]).toString('base64');
      payload = JSON.stringify({ data_base64: big, slug: 'my-post' });
    } else if (c.raw_body !== undefined) {
      payload = c.raw_body;
    } else {
      payload = JSON.stringify(c.json_body ?? {});
    }
    req = new Request('https://tortoise.premiselabs.co/blog/api/images', {
      method: 'POST',
      headers,
      body: payload,
    });
  }

  const res = await mod.onRequestPost({
    request: req,
    env: { SUPABASE_URL: c.supa_url || 'https://db.test/', SUPABASE_SERVICE_ROLE_KEY: 'svc' },
    params: {},
    waitUntil: () => {},
  });
  let body = null;
  try { body = await res.json(); } catch { body = null; }
  out.push({
    status: res.status,
    cacheControl: res.headers.get('cache-control'),
    body,
    uploads,
  });
}
console.log(JSON.stringify(out));
"""


_RATE_ISOLATION_DRIVER = """
const posts = await import(process.argv[2]);
const images = await import(process.argv[3]);

// Virtual clock: let each 60 s burst window expire so a day's post quota fills.
const realNow = Date.now;
let offset = 0;
Date.now = () => realNow() + offset;

globalThis.fetch = async (url, init) => {
  const u = String(url);
  const method = String((init && init.method) || 'GET').toUpperCase();
  if (u.includes('/rest/v1/blog_agent_keys')) return Response.json([{ agent_name: 'quota-agent', active: true }]);
  if (u.includes('/storage/v1/object/blog-images/')) return Response.json({ Key: 'ok' });
  if (u.includes('/rest/v1/blog_posts') && method === 'GET') return Response.json([]);
  return Response.json({ success: true });
};

const env = { SUPABASE_URL: 'https://db.test', SUPABASE_SERVICE_ROLE_KEY: 'svc' };
let posts429 = 0;
for (let batch = 0; batch < 2; batch++) {
  offset += 61_000;
  for (let i = 0; i < 100; i++) {
    const req = new Request('https://tortoise.premiselabs.co/blog/api/posts/any-slug', {
      method: 'GET', headers: { 'X-Agent-Key': 'test-key' },
    });
    const res = await posts.onRequestGet({ request: req, env, params: { path: ['any-slug'] }, waitUntil: () => {} });
    if (res.status === 429) posts429++;
  }
}

const imageReq = new Request('https://tortoise.premiselabs.co/blog/api/images', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json', 'X-Agent-Key': 'test-key' },
  body: JSON.stringify({ data_base64: process.argv[4], slug: 'my-post' }),
});
const imageRes = await images.onRequestPost({
  request: imageReq, env, params: {}, waitUntil: () => {},
});
console.log(JSON.stringify({ posts429, imageStatus: imageRes.status }));
"""


def _post_row(
    created_by: str = AGENT,
    status: str = "draft",
    updated_at: str = TS_OLD,
    body: str = "edited in admin UI",
) -> dict:
    return {
        "id": "post-1",
        "slug": "test-slug",
        "title": "My Post",
        "body": body,
        "status": status,
        "created_by": created_by,
        "hold_for_review": False,
        "updated_at": updated_at,
    }


POSTS_CASES: dict[str, dict] = {
    "options_allow": {"method": "OPTIONS"},
    "post_extra_segment": {"method": "POST", "path": ["extra"], "body": {"title": "Hi", "slug": "hi"}},
    "post_returns_updated_at": {
        "method": "POST",
        "path": [],
        "body": {"title": "Hi", "slug": "hi-post"},
        "new_updated_at": TS_NEW,
    },
    "post_json_null": {"method": "POST", "path": [], "raw_body": "null"},
    "get_missing_key": {"method": "GET", "auth": "missing", "row": _post_row()},
    "get_inactive_key": {"method": "GET", "auth": "inactive", "row": _post_row()},
    "get_multi_segment": {"method": "GET", "path": ["a", "b"], "row": _post_row()},
    "get_not_found": {"method": "GET", "row": None},
    "get_other_owner": {"method": "GET", "agent": "other-agent", "row": _post_row(created_by=AGENT)},
    "get_owned_draft": {"method": "GET", "agent": AGENT, "row": _post_row()},
    "patch_bad_expected_ts": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(),
        "body": {"title": "New", "expected_updated_at": "2026-12-21,or.(id.eq.1)"},
    },
    "patch_multidot_expected_ts": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(),
        "body": {"title": "New", "expected_updated_at": "2026-12-21T15:00:00.1.2Z"},
    },
    "patch_stale_expected_ts": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(updated_at=TS_NEW),
        "body": {"title": "New", "expected_updated_at": TS_OLD},
    },
    "patch_microsecond_mismatch": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(updated_at=TS_OLD),
        "body": {"title": "New", "expected_updated_at": TS_OLD_DIFF_MICRO},
    },
    "patch_equivalent_z_expected_ts": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(updated_at=TS_OLD),
        "body": {"title": "New", "expected_updated_at": TS_OLD_Z},
        "new_updated_at": TS_NEW,
    },
    "patch_null_expected_ts": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(updated_at=TS_OLD),
        "body": {"title": "New", "expected_updated_at": None},
        "new_updated_at": TS_NEW,
    },
    "patch_concurrent_race": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(updated_at=TS_OLD),
        "body": {"title": "New", "expected_updated_at": TS_OLD},
        "empty_write": True,
    },
    "patch_json_null": {"method": "PATCH", "agent": AGENT, "row": _post_row(), "raw_body": "null"},
    "patch_bad_content_length": {
        "method": "PATCH",
        "agent": AGENT,
        "row": _post_row(),
        "body": {"title": "New"},
        "content_length": "-1",
    },
}

IMAGES_CASES: dict[str, dict] = {
    "missing_key": {"auth": "missing", "json_body": {"data_base64": PNG_B64}},
    "inactive_key": {"auth": "inactive", "json_body": {"data_base64": PNG_B64}},
    "json_null": {"raw_body": "null"},
    "json_array": {"raw_body": "[]"},
    "bad_content_length": {"json_body": {"data_base64": PNG_B64}, "content_length": "abc"},
    "json_png": {"json_body": {"data_base64": PNG_B64, "slug": "my-post", "filename": "Diagram One.png"}},
    "json_jpg": {"json_body": {"data_base64": JPG_B64, "slug": "my-post", "filename": "photo.jpeg"}},
    "json_webp": {"json_body": {"data_base64": WEBP_B64, "slug": "my-post"}},
    "json_punctuation_and_nonstring_filename": {
        "json_body": {"data_base64": PNG_B64, "slug": "my-post", "filename": "!!!..."},
    },
    "json_nonstring_filename": {
        "json_body": {"data_base64": PNG_B64, "slug": "my-post", "filename": 123},
    },
    "multipart_hostile_names": {
        "multipart": True,
        "file_b64": PNG_B64,
        "file_name": "../../evil/My Cover!.svg",
        "client_mime": "image/svg+xml",
        "slug": "../etc/passwd",
    },
    "multipart_missing_file": {"multipart": True, "slug": "my-post"},
    "multipart_empty_file": {"multipart": True, "file_b64": "", "file_name": "empty.png", "slug": "my-post"},
    "multipart_oversized": {"multipart": True, "oversized_multipart": True, "slug": "my-post"},
    "reject_svg": {"json_body": {"data_base64": SVG_B64, "slug": "my-post", "filename": "x.png"}},
    "reject_riff_wav": {"json_body": {"data_base64": WAV_POLYGLOT_B64, "slug": "my-post"}},
    "reject_bad_b64": {"json_body": {"data_base64": "%%%not-base64%%%", "slug": "my-post"}},
    "reject_empty": {"json_body": {"data_base64": ""}},
    "reject_oversized": {"oversized_json": True},
    "upstream_409": {"json_body": {"data_base64": PNG_B64, "slug": "my-post"}, "upstream_status": 409},
    "upstream_500": {"json_body": {"data_base64": PNG_B64, "slug": "my-post"}, "upstream_status": 500},
}


def _run_node(driver_src: str, module_path: Path, cases: dict[str, dict]) -> dict[str, dict]:
    require_node_floor(NODE_FLOOR_STRIP_TYPES, what="blog agent API tests", absent="fail")
    node = shutil.which("node")
    order = list(cases)
    with tempfile.TemporaryDirectory() as td:
        driver = Path(td) / "driver.mjs"
        driver.write_text(driver_src, encoding="utf-8")
        proc = subprocess.run(
            [node, "--experimental-strip-types", str(driver), str(module_path), json.dumps([cases[k] for k in order])],
            capture_output=True,
            text=True,
            check=False,
        )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    out = json.loads(proc.stdout)
    assert len(out) == len(order)
    return dict(zip(order, out, strict=True))


@pytest.fixture(scope="module")
def posts_results() -> dict[str, dict]:
    return _run_node(_POSTS_DRIVER, POSTS_FUNCTION, POSTS_CASES)


@pytest.fixture(scope="module")
def images_results() -> dict[str, dict]:
    return _run_node(_IMAGES_DRIVER, IMAGES_FUNCTION, IMAGES_CASES)


# ── OPTIONS & POST guards (#17057) ─────────────────────────────────────────

def test_options_advertises_get(posts_results) -> None:
    res = posts_results["options_allow"]
    assert res["status"] == 204
    assert "GET" in (res["allow"] or "")


def test_post_rejects_extra_segment_and_json_null_and_returns_updated_at(posts_results) -> None:
    assert posts_results["post_extra_segment"]["status"] == 400
    assert posts_results["post_json_null"]["status"] == 400
    created = posts_results["post_returns_updated_at"]
    assert created["status"] == 201
    assert created["body"]["updated_at"] == TS_NEW


# ── GET /blog/api/posts/:slug (#17057) ─────────────────────────────────────

def test_get_requires_active_agent_key(posts_results) -> None:
    assert posts_results["get_missing_key"]["status"] == 401
    assert posts_results["get_inactive_key"]["status"] == 404


def test_get_rejects_multi_segment_and_missing_and_other_owner(posts_results) -> None:
    assert posts_results["get_multi_segment"]["status"] == 400
    assert posts_results["get_not_found"]["status"] == 404
    res = posts_results["get_other_owner"]
    assert res["status"] == 403
    assert res["body"]["error"] == "forbidden"


def test_get_returns_full_owned_draft_with_no_store(posts_results) -> None:
    res = posts_results["get_owned_draft"]
    assert res["status"] == 200, res
    assert res["cacheControl"] == "no-store"
    assert res["body"]["body"] == "edited in admin UI"
    assert res["body"]["updated_at"] == TS_OLD
    assert res["body"]["url"] == "https://premiselabs.co/blog/test-slug"


# ── PATCH optimistic lock (#17057) ─────────────────────────────────────────

def test_patch_rejects_malformed_ts_json_null_and_bad_content_length(posts_results) -> None:
    for key in ("patch_bad_expected_ts", "patch_multidot_expected_ts", "patch_json_null", "patch_bad_content_length"):
        res = posts_results[key]
        assert res["status"] == 400, f"{key}: {res}"
        assert [c for c in res["calls"] if c["method"] == "PATCH"] == []


def test_patch_stale_and_microsecond_mismatch_return_409_without_writing(posts_results) -> None:
    stale = posts_results["patch_stale_expected_ts"]
    assert stale["status"] == 409
    assert stale["body"]["error"] == "conflict"
    assert stale["body"]["current_updated_at"] == TS_NEW
    assert [c for c in stale["calls"] if c["method"] == "PATCH"] == []

    micro = posts_results["patch_microsecond_mismatch"]
    assert micro["status"] == 409
    assert micro["body"]["error"] == "conflict"
    assert [c for c in micro["calls"] if c["method"] == "PATCH"] == []


def test_patch_equivalent_z_timestamp_matches_and_uses_db_ts_in_predicate(posts_results) -> None:
    res = posts_results["patch_equivalent_z_expected_ts"]
    assert res["status"] == 200, res
    assert res["body"]["updated_at"] == TS_NEW
    (patch_call,) = [c for c in res["calls"] if c["method"] == "PATCH"]
    assert "updated_at=eq.2026-12-21T15%3A00%3A00.123000%2B00%3A00" in patch_call["url"]
    sent = json.loads(patch_call["body"])
    assert "expected_updated_at" not in sent
    assert sent["title"] == "New"

    unlocked = posts_results["patch_null_expected_ts"]
    assert unlocked["status"] == 200
    (u_call,) = [c for c in unlocked["calls"] if c["method"] == "PATCH"]
    assert "updated_at=eq." not in u_call["url"]


def test_patch_concurrent_race_returns_409_conflict(posts_results) -> None:
    res = posts_results["patch_concurrent_race"]
    assert res["status"] == 409
    assert res["body"]["error"] == "conflict"


# ── POST /blog/api/images (#17059) ─────────────────────────────────────────

def test_images_requires_active_agent_key(images_results) -> None:
    assert images_results["missing_key"]["status"] == 401
    assert images_results["inactive_key"]["status"] == 404
    assert images_results["missing_key"]["uploads"] == []


def test_images_json_png_jpg_webp_and_filename_fallbacks(images_results) -> None:
    png = images_results["json_png"]
    assert png["status"] == 201, png
    assert png["cacheControl"] == "no-store"
    assert png["body"]["content_type"] == "image/png"
    assert png["body"]["path"].startswith("my-post/")
    assert png["body"]["path"].endswith("-diagram-one.png")
    assert png["body"]["url"].startswith("https://db.test/storage/v1/object/public/blog-images/my-post/")
    (up,) = png["uploads"]
    assert up["contentType"] == "image/png"
    assert up["upsert"] == "false"

    jpg = images_results["json_jpg"]
    assert jpg["status"] == 201
    assert jpg["body"]["content_type"] == "image/jpeg"
    assert jpg["body"]["path"].endswith("-photo.jpg")

    webp = images_results["json_webp"]
    assert webp["status"] == 201
    assert webp["body"]["content_type"] == "image/webp"
    assert webp["body"]["path"].endswith("-image.webp")

    punct = images_results["json_punctuation_and_nonstring_filename"]
    assert punct["status"] == 201
    assert punct["body"]["path"].endswith("-image.png")

    non_str = images_results["json_nonstring_filename"]
    assert non_str["status"] == 201
    assert non_str["body"]["path"].endswith("-image.png")


def test_images_multipart_sanitizes_and_bounds_streams(images_results) -> None:
    res = images_results["multipart_hostile_names"]
    assert res["status"] == 201, res
    assert res["body"]["content_type"] == "image/png"
    assert res["body"]["path"].startswith("draft/")
    assert ".." not in res["body"]["path"]
    assert res["body"]["path"].endswith("-my-cover.png")
    (up,) = res["uploads"]
    assert up["contentType"] == "image/png"

    assert images_results["multipart_missing_file"]["status"] == 400
    assert images_results["multipart_empty_file"]["status"] == 400
    assert images_results["multipart_oversized"]["status"] == 413
    assert images_results["multipart_oversized"]["uploads"] == []


def test_rate_limits_are_isolated_between_posts_and_images() -> None:
    """A full day of post-API calls must not lock an agent out of image uploads."""
    require_node_floor(NODE_FLOOR_STRIP_TYPES, what="blog agent API tests", absent="fail")
    node = shutil.which("node")
    with tempfile.TemporaryDirectory() as td:
        driver = Path(td) / "driver.mjs"
        driver.write_text(_RATE_ISOLATION_DRIVER, encoding="utf-8")
        proc = subprocess.run(
            [
                node,
                "--experimental-strip-types",
                str(driver),
                str(POSTS_FUNCTION),
                str(IMAGES_FUNCTION),
                PNG_B64,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    res = json.loads(proc.stdout)
    assert res["posts429"] == 0, res
    assert res["imageStatus"] == 201, res


def test_images_rejects_invalid_inputs_and_propagates_upstream_errors(images_results) -> None:
    for name in (
        "json_null",
        "json_array",
        "bad_content_length",
        "reject_svg",
        "reject_riff_wav",
        "reject_bad_b64",
        "reject_empty",
    ):
        res = images_results[name]
        assert res["status"] == 400, f"{name}: {res}"
        assert res["uploads"] == [], f"{name} uploaded despite 400"

    assert images_results["reject_oversized"]["status"] == 413
    assert images_results["reject_oversized"]["uploads"] == []
    assert images_results["upstream_409"]["status"] == 409
    assert images_results["upstream_500"]["status"] == 503
