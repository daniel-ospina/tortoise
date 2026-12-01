import os, re
os.environ.setdefault("TORTOISE_TEST_CARVE_OUT", "1")
from playwright.sync_api import sync_playwright
from tests.e2e.test_dashboard_onboarding import (
    _seed_cookie, _wire, _walk_to_connect, _walk_to_fork, GRID_PROJECTION, DURABLE_ROW,
)

def dump(page, label):
    print(f"--- {label} ---")
    print("  blocks:", page.locator(".wizard-block-title").all_inner_texts())
    print("  prompt cards:", page.locator(".wizard-prompt-card").count())
    print("  key rows:", page.locator("#wizard-paste-row").count())
    t = page.locator(".welcome-title")
    print("  title:", t.first.inner_text() if t.count() else None)

with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context()
    page = ctx.new_page()
    _seed_cookie(page, "u-dbg-a")
    _wire(page, role="owner", key_rows=[])
    _walk_to_connect(page)
    dump(page, "no key, claude code picked")
    b.close()
