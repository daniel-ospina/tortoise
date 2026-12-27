---
title: "Scope BFF comments' browser-credential claims to the BFF session (#4678)"
type: engineering
domain: product
doc_status: live
subjects.team: organisation-design-team
aboutSubjects: onboarding-dashboard
aboutObjects: "#4678, BFF comments still assert an absolute about browser session material"
created: 2026-12-27
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/4678#issuecomment-8113622671 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->

# Scope BFF comments' browser-credential claims to the BFF session

**Goal** · Every BFF comment, docstring and assertion message that describes what the browser holds
says *for the BFF session* and names the mechanism, matching `docs/auth-architecture.md` §2.1's
current record. Comments and docstrings only; no behaviour changes.

**Confirmed problem** · Measured at `c90ec74f26`. The issue's premise (filed 2026-09-22) was that
the legacy `sb-tortoise-auth-token` cookie was still issued by the MCP consent page and still
accepted by two surfaces. That premise is falsified at this head: `#3524 §9 step 4` (2026-10-30)
deleted the consent page (`grep -c sb-tortoise tortoise/oauth.py` = 0, `grep -rn
sb-tortoise-auth-token tortoise/` = 0 files) and `#4178` removed the blog-endpoint cookie arm
(`website/functions/blog/_shared/admin-auth.ts:21-25`). The narrower defect the issue asks about
still stands: the BFF comments say "the browser holds only the opaque `__Host-session` … and NO
JS-readable token", which is an absolute about the browser while a browser that visited the old
consent page can still hold the cookie as inert residue (`docs/auth-architecture.md:162`;
`tests/e2e/test_session_login_flow.py:291`). The docs' own wording scopes the claim to the BFF
session (`docs/auth-architecture.md:61-63`), and so do several newer test comments
(`tests/e2e/auth/test_provision_bff.py:10`, `tests/e2e/auth/test_admin_app_origin.py:370`,
`tests/e2e/test_welcome_page.py:838`). Confidence: high — every target line was read at this head.

**Alternatives** ·

1. *Delete the comments.* Rejected: they are the record of why each route exists; removing them
   re-opens the reader question the issue exists to close.
2. *Rewrite each comment to restate the whole auth history.* Rejected: long "what-it-does"
   commentary goes stale faster than a one-line scoped claim (AGENTS.md "Code Comments and
   Annotations").
3. *Leave the comments as they are because the live-cookie premise is gone.* Rejected: the absolute
   is still wrong for a browser carrying inert residue, and the fix is the one the docs already
   apply. Chosen: scope each claim to the BFF session in one or two sentences, matching
   `docs/auth-architecture.md` §2.1.

Standard complexity, docs/comments only, one dashboard area. No schema, SDK, MCP-surface,
deployment or ontology change.

## Integration Surface Map

| Surface | What changes | Test layer |
|---|---|---|
| Dashboard BFF Functions (`website/apps/dashboard/functions/**`) | Block/line comments in `token.ts`, `profile.ts`, `provision.ts`, `api/sb`, `api/v1`, `auth/*`, `_shared/auth/*`, `admin/[[path]].ts` | Static only — `tests/test_no_legacy_token_path.py` |
| Dashboard pages (`index.html`, `public/signup.html`, `public/welcome.html`, `src/main.jsx`, `src/sessionGate.test.js`) | HTML/JS comments and one assertion message | `tests/test_no_legacy_token_path.py`, `tests/test_website_static.py`, `tests/test_signup_form_safety.py` |
| Blog-admin (`README.md`, `src/lib/backend.ts`, `src/lib/blog-api.ts`) | Prose/docstrings | docs lint, `tests/test_no_legacy_token_path.py` |
| Guard module + its docstrings (`tests/test_no_legacy_token_path.py`) | Module docstring, three test docstrings, two assertion messages | `pytest tests/test_no_legacy_token_path.py` |

### Wiring

| Caller or consumer | Behavior | Evidence |
|---|---|---|
| `tests/test_no_legacy_token_path.py` static scans (`_code`, `_strip_comments`) | Strips comments before scanning, so comment edits cannot flip a scan | `pytest tests/test_no_legacy_token_path.py` → 21 passed |
| `tests/test_signup_form_safety.py` / `tests/test_website_static.py` / `tests/test_dashboard_client_paths_resolve.py` | Read the same dashboard sources; comments only | `470 passed` (2 pre-existing reds, #17409) |
| `website/apps/dashboard/public/welcome.html` | One parenthetical about the legacy cookie's liveness now matches `docs/auth-architecture.md` §2.1 | `tests/test_no_legacy_token_path.py` (doc-claim gate included) |
| `docs/auth-architecture.md` §2.1 | Unchanged; it is the source the comments are aligned to | read-only |

### Task 1 · Scope the BFF comments

**Intent** · Make every comment about browser session material true of the subject it is about (the
BFF session) rather than an absolute about the browser.
**Acceptance** · `R1`–`R3` below have their named evidence; `pytest tests/test_no_legacy_token_path.py`
is green and no source line changes.
**Files** · Modify the 11 files listed in #4678 plus same-class siblings in the dashboard
Functions tree (`api/sb`, `api/v1`, `blog/api`, `api/session.ts`, `_shared/auth/supabase.ts`,
`auth/update-password.ts`, `auth/api-key.ts`, `admin/[[path]].ts`,
`_shared/auth/consent-flow.ts`), the blog-admin tree (`README.md`, `src/lib/backend.ts`,
`src/lib/blog-api.ts`), `public/welcome.html`, `src/sessionGate.test.js`, and
`tests/test_no_legacy_token_path.py`. Add this plan doc.

1. Replace "the browser holds only/NO …" absolutes with "for the BFF session the browser holds /
   receives only …" and name the mechanism ("no JS-readable token is issued", "the access token
   never leaves the server").
2. Fix the inverted stale line in `public/welcome.html` ("The legacy cookie is still live on other
   surfaces") to record what `docs/auth-architecture.md` §2.1 now says: issued by nobody, accepted
   by nobody since #3524 §9 step 4.
3. Update the guard module's own docstring and three test docstrings plus two assertion messages
   that still describe the legacy token as "deleted" or "still accepted/written".

### Review Scope Contract

**Class:** docs-product

**Risk surface** — what this change can break, each with the check that would catch it:

- R1 · A comment edit changes executable code (a JS/TS/HTML file is corrupted by an edit) →
  caught by `git diff` containing only comment lines plus `pytest tests/test_no_legacy_token_path.py`
  and the static suite.
- R2 · A wording change trips the doc-claim gate or a static scan that reads the same sources →
  caught by `tests/test_no_legacy_token_path.py` (21 tests) and `tests/test_signup_form_safety.py`,
  `tests/test_website_static.py`.
- R3 · A new claim contradicts `docs/auth-architecture.md` §2.1 (e.g. says the legacy cookie is
  still live, or that a surface accepts it) → caught by the doc-claim gate in
  `tests/test_no_legacy_token_path.py` and by reading §2.1.

**Threat classes** · (not adversarial)

**Out of scope — must NOT be raised** (note, file, do not chase):

- Pre-existing defects outside the diff (e.g. the 2 reds in `tests/test_dashboard_client_paths_resolve.py`,
  tracked in #17409).
- Prose/style preference with no factual change.
- Any architecture change to auth (the docs' `OVERRIDES` ruling and the BFF topology stand).
- Tests asserting comment text or adding new gates.

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.
