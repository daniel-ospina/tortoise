#!/usr/bin/env python3
"""External integration monitors (#4377) — scheduled probes for the integrations CI cannot test.

The other half of #4367: drift with no code change is a monitor's job. Two of
the integrations that no CI lane observes get a small, side-effect-free probe
here:

  ``email-key``
      ``GET https://api.resend.com/domains`` with the hosted ``RESEND_API_KEY``.
      A revoked/deleted key is today only noticed when a real send fails, and
      that failure is logged as a warning inside the app (``tortoise/email_notify.py``).
      This probe asserts the key still authenticates — it sends NO email and
      prints no key material (the repo is public, the Actions log is a
      publication). The hosted key is recorded as sending-restricted
      (``docs/scoping-310-stripe-billing.md`` 2026-08-08 decision), and Resend
      answers 401 ``restricted_api_key`` for a VALID sending key on a
      management endpoint, so that response is the key-authenticates answer —
      an invalid/deleted/inactive key answers ``validation_error`` or a 403
      instead. The LLM provider key is NOT probed: the
      no-provider 200 is a deliberate owner ruling (#3892) and its failure path
      is a chosen 200.

  ``blog``
      The deployed public blog contract, outside a deploy: the site root, the
      blog index (SSR), an article from the index (JSON-LD), the RSS feed, the
      blog sitemap and ``robots.txt``'s advertised sitemap, on the canonical
      host. ``verify-blog`` in ``deploy-pages.yml`` runs only on a deploy and is
      ``continue-on-error: true``, so cert/DNS/purge/SSR drift between deploys
      was unnoticed. This is a probe (the shape #4367 moves drift to), not a
      scheduled run of the e2e test suite.

Exit code 0 = every check passed, 1 = at least one failed (the caller's failure
arm files/resolves ONE deduped issue through ``auto-file-issue.sh``). Output is
metadata-only: no response bodies, no key, no recipient.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

#: Cloudflare sits in front of the Resend API and rejects the default
#: ``Python-urllib/x.y`` agent (403 / error 1010); this is the same identity the
#: app's Resend sender uses (``tortoise/telegram_push.py::USER_AGENT``).
USER_AGENT = "tortoise-api/0.1"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return 3xx as HTTPError instead of following it: a redirect on a canonical
    URL is drift, not a pass (mirrors tests/e2e/test_blog.py)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)

DEFAULT_RESEND_URL = "https://api.resend.com/domains?limit=1"
DEFAULT_BLOG_BASE_URL = "https://premiselabs.co"

_SLUG_RE = re.compile(r'href="/blog/([a-z0-9]+(?:-[a-z0-9]+)*)"')


class _Result:
    """Accumulated check outcomes for one probe run."""

    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.failures: list[str] = []

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append({"check": name, "ok": ok, "detail": detail})
        if not ok:
            self.failures.append(f"{name} — {detail}" if detail else name)


def _fetch(
    url: str, timeout: float, headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """GET ``url`` -> (status, lower-cased headers, body). Raises on transport error."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return (
                int(getattr(resp, "status", 200)),
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as exc:
        # An HTTP error is an ANSWER, not a transport failure: the status is the
        # datum a check grades.
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read()


# ── email-key ────────────────────────────────────────────────────────────────


def _error_field(body: bytes) -> dict[str, str]:
    """The Resend error envelope (`name`, `message`) when the body is JSON."""
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {k: str(payload.get(k) or "") for k in ("name", "message")}


def _is_sending_only_refusal(status: int, body: bytes) -> bool:
    """Resend answers 401 `restricted_api_key` for a VALID sending-access key.
    Status is part of the test: the same name on 403 means the key is inactive."""
    if status != 401:
        return False
    fields = _error_field(body)
    if fields.get("name") == "restricted_api_key":
        return True
    return "restricted to only send" in fields.get("message", "").lower()


def probe_email_key(
    api_key: str, url: str = DEFAULT_RESEND_URL, timeout: float = 20.0,
) -> _Result:
    """Assert the hosted Resend key still authenticates. Sends no email."""
    r = _Result()
    if not api_key.strip():
        r.add("resend-key-present", False, "RESEND_API_KEY is not set")
        return r
    headers = {"Authorization": f"Bearer {api_key.strip()}"}
    try:
        status, _hdr, body = _fetch(url, timeout, headers)
    except Exception as exc:
        # Only the exception CLASS, never its text: http.client echoes the header
        # value (the key) for a malformed secret, and the workflow posts this
        # detail in a PUBLIC issue.
        r.add("resend-key-valid", False, f"transport error: {type(exc).__name__}")
        return r
    if 200 <= status < 300:
        count = None
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
            data = payload.get("data")
            if isinstance(data, list):
                count = len(data)
        except (ValueError, AttributeError):
            pass
        r.add("resend-key-valid", True, f"HTTP {status}; domains={count}")
    elif _is_sending_only_refusal(status, body):
        r.add("resend-key-valid", True,
              "key authenticates (sending-access key: HTTP 401 restricted_api_key "
              "on a management endpoint)")
    elif status in (401, 403):
        name = _error_field(body).get("name") or "unknown"
        r.add("resend-key-valid", False,
              f"the Resend API refused the key (HTTP {status}, {name})")
    else:
        r.add("resend-key-valid", False, f"unexpected answer HTTP {status} (expected 2xx)")
    return r


# ── blog ─────────────────────────────────────────────────────────────────────


def _rebase_for_test(base_url: str, advertised: str) -> str:
    """Rebase an advertised absolute sitemap URL onto ``base_url`` when probing a
    non-production origin (``robots.txt`` names production URLs that a local
    server does not serve — the same intent as ``tests/e2e/test_blog.py``)."""
    parsed_base = urllib.parse.urlparse(base_url)
    if parsed_base.hostname in ("premiselabs.co", "www.premiselabs.co"):
        return advertised
    parsed_adv = urllib.parse.urlparse(advertised)
    if not parsed_adv.scheme or not parsed_adv.netloc:
        return urllib.parse.urljoin(base_url + "/", advertised)
    return urllib.parse.urlunparse(
        (parsed_base.scheme, parsed_base.netloc, parsed_adv.path,
         parsed_adv.params, parsed_adv.query, parsed_adv.fragment)
    )


def probe_blog(base_url: str = DEFAULT_BLOG_BASE_URL, timeout: float = 20.0) -> _Result:
    """Probe the deployed public site + blog contract on ``base_url``."""
    base = base_url.rstrip("/")
    r = _Result()

    def _get(name: str, url: str, want: int = 200):
        try:
            status, hdr, body = _fetch(url, timeout)
        except Exception as exc:
            r.add(name, False, f"{url} transport error: {type(exc).__name__}: {exc}")
            return None
        if status != want:
            r.add(name, False, f"{url} answered HTTP {status} (expected {want})")
            return None
        return hdr, body

    # 1. the marketing site itself answers
    got = _get("site-root", f"{base}/")
    if got is not None:
        hdr, _body = got
        r.add("site-root", "text/html" in hdr.get("content-type", ""),
              f"content-type={hdr.get('content-type', '').split(';')[0]!r}")

    # 2. blog index (SSR)
    index_body: bytes | None = None
    got = _get("blog-index", f"{base}/blog")
    if got is not None:
        hdr, index_body = got
        text = index_body.decode("utf-8", "replace")
        ok = (
            "text/html" in hdr.get("content-type", "")
            and "<title>Blog" in text
            and 'rel="canonical"' in text
        )
        r.add("blog-index", ok,
              "SSR document markers present" if ok else "missing blog SSG markers (title/canonical)")

    # 3. a published article from the index (skipped when the index fetch failed;
    # a real empty index passes, any other no-link index is markup drift)
    if index_body is not None:
        index_text = index_body.decode("utf-8", "replace")
        slugs = [s for s in _SLUG_RE.findall(index_text)
                 if s not in ("feed.xml", "sitemap.xml")]
        if slugs:
            slug = slugs[0]
            got = _get("blog-article", f"{base}/blog/{slug}")
            if got is not None:
                _hdr, body = got
                ok = "application/ld+json" in body.decode("utf-8", "replace")
                r.add("blog-article", ok,
                      f"/blog/{slug}: " + ("JSON-LD present" if ok else "missing application/ld+json"))
        elif "No posts yet" in index_text:
            r.add("blog-article", True, "no published post in the index (nothing to fetch)")
        else:
            r.add("blog-article", False,
                  "blog index lists no article link and is not the empty state")

    # 4. feed and sitemap parse as XML; the sitemap also stays on the canonical host
    got = _get("blog-feed", f"{base}/blog/feed.xml")
    if got is not None:
        _hdr, body = got
        try:
            ET.fromstring(body)
            r.add("blog-feed", True, "XML parsed")
        except ET.ParseError as exc:
            r.add("blog-feed", False, f"malformed XML: {exc}")

    got = _get("blog-sitemap", f"{base}/blog/sitemap.xml")
    if got is not None:
        _hdr, body = got
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            r.add("blog-sitemap", False, f"malformed XML: {exc}")
        else:
            ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
            urls = [(u.findtext(f"{ns}loc") or "") for u in root.findall(f"{ns}url")]
            bad = [u for u in urls if not u.startswith(f"{base}/blog")]
            ok = bool(urls) and not bad
            r.add("blog-sitemap", ok,
                  f"{len(urls)} URL(s)" if ok else
                  ("sitemap lists no URLs" if not urls else
                   f"{len(bad)} URL(s) off the canonical host, e.g. {bad[0]!r}"))

    # 5. robots.txt names a sitemap that actually resolves
    got = _get("robots", f"{base}/robots.txt")
    if got is not None:
        _hdr, body = got
        named = [
            line.strip().split(":", 1)[1].strip()
            for line in body.decode("utf-8", "replace").splitlines()
            if line.lower().startswith("sitemap:")
        ]
        if not named:
            r.add("robots", False, "robots.txt advertises no sitemap")
        else:
            for advertised in named:
                target = _rebase_for_test(base, advertised)
                got = _get("robots", target)
                if got is None:
                    break
                _hdr, sm_body = got
                try:
                    ET.fromstring(sm_body)
                except ET.ParseError as exc:
                    r.add("robots", False, f"advertised sitemap {target} is not XML: {exc}")
                    break
            else:
                r.add("robots", True, f"{len(named)} advertised sitemap(s) resolve")
    return r


def _run_with_attempts(
    fn: Callable[[], _Result], attempts: int, sleep_s: float,
) -> _Result:
    result = fn()
    for _ in range(max(1, attempts) - 1):
        if not result.failures:
            return result
        if sleep_s > 0:
            time.sleep(sleep_s)
        result = fn()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="External integration monitors (#4377)")
    parser.add_argument("verb", choices=["email-key", "blog"])
    parser.add_argument("--resend-url", default=DEFAULT_RESEND_URL)
    parser.add_argument("--base-url", default=DEFAULT_BLOG_BASE_URL)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument("--sleep", type=float, default=10.0)
    args = parser.parse_args(argv)

    if args.verb == "email-key":
        key = os.environ.get("RESEND_API_KEY", "")
        result = _run_with_attempts(
            lambda: probe_email_key(key, args.resend_url, args.timeout),
            args.attempts, args.sleep)
        meta: dict[str, Any] = {"verb": "email-key"}
    else:
        result = _run_with_attempts(
            lambda: probe_blog(args.base_url, args.timeout),
            args.attempts, args.sleep)
        meta = {"verb": "blog", "base": args.base_url}

    meta["ok"] = not result.failures
    meta["checks"] = len(result.checks)
    print(json.dumps(meta, sort_keys=True))
    for failure in result.failures:
        print(f"::error::{args.verb}-monitor: {failure}", file=sys.stderr)
    return 0 if not result.failures else 1


if __name__ == "__main__":
    sys.exit(main())
