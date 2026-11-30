# Hosted Platform E2E Suite (#303 — 12 detailed test cases)

Automated end-to-end tests for the Tortoise Hosted Platform, driving the
**real deployment artifact** — `uvicorn tortoise.hosted_api:app` booted as a
subprocess on embedded FalkorDBLite — over real HTTP with pytest-playwright
`APIRequestContext`. CI job: `hosted-e2e` in `.github/workflows/ci.yml`.

## Reconstruction note

The epic's design docs (`docs/epics/2026-08-03-tortoise-hosted-platform/04-plan.md`
and `05-test-design.md`) were **lost in the eldato→tortoise migration**. The
12-case design here is reconstructed from the #303 issue body, capstone #291's
journey, the surviving `-D` markers in code (E2E-3-D billing, E2E-6-D
export/delete, E2E-7-D security, E2E-4-D/8-D data-model plan), and the
surviving user-journeys E2E designs. Full reconstruction record:
`docs/plans/2026-08-12-303-hosted-e2e-suite.md`.

## Run

```bash
# Local hermetic mode (CI default): boots the server, zero secrets, ~1-3 min
RUN_HOSTED_E2E=1 python -m pytest tests/e2e/hosted/ -q -rs

# Remote mode against a staging deployment (no server boot):
E2E_BASE_URL=https://staging.example.co RUN_HOSTED_E2E=1 ALLOW_PROD=1 \
  python -m pytest tests/e2e/hosted/ -q -rs
# ALLOW_PROD=1 is required for ANY non-loopback target, regardless of scheme
# (signup-safety precedent — an http:// tunnel fronting prod is still prod).
```

Without `RUN_HOSTED_E2E` / `E2E_BASE_URL` the suite skips gracefully with a
clear message (RUN_LEGAL_E2E pattern).

### Remote mode is a subset

Remote targets run real rate limiting and do not share the local seams, so
the suite skips the cases that cannot pass against an arbitrary deployment:

- **E2E-1-D direct register tests** — the server-side register limiter
  counts every `/v1/register` POST (3/hr/IP, consumed before validation);
  the shared tenant pool needs the whole budget.
- **E2E-2-D / E2E-3-D** — webhook legs are signed with the fixture
  `STRIPE_WEBHOOK_SECRET` and resolve prices via the fixture
  `STRIPE_PRICE_IDS` catalog; caps are asserted against the fixture pricing
  file.
- **E2E-5-D / E2E-12-D / bare-server legs** — local-only seams.

Remaining request volume is modest, but the target's global request limiter
(100/min by default) still applies — point remote mode at a deployment with
headroom (or `RATE_LIMIT_DISABLED=1`).

## The 12 cases

| File | Case | Journey stage |
|---|---|---|
| test_01_signup_provision.py | E2E-1-D | signup → provisioning → API key → first Point |
| test_02_free_tier_limits.py | E2E-2-D | free tier limits (fail-closed 402) |
| test_03_billing_upgrade.py | E2E-3-D | Pro upgrade/billing (hermetic signed webhooks) |
| test_04_tenant_isolation.py | E2E-4-D | tenant isolation + revocation |
| test_05_backup_restore.py | E2E-5-D | backup → restore round-trip |
| test_06_export_delete.py | E2E-6-D | owner-only export + team deletion |
| test_07_security_baseline.py | E2E-7-D | security baseline (auth matrix, HSTS, posture) |
| test_08_multi_team.py | E2E-8-D | multi-team membership, invites, RBAC |
| test_09_github_integration.py | E2E-9-D | GitHub connect/status/callback/index |
| test_10_session_capture.py | E2E-10-D | agent session capture (regex extraction) |
| test_11_mcp_connect.py | E2E-11-D | MCP initialize → tools/list → tools/call |
| test_12_selfhost_migration.py | E2E-12-D | self-hoster migration (parity journey) |

Every case carries ≥2 negative tests.

## Hermetic seams (local mode only)

- `TORTOISE_BACKUP_STORAGE=memory` (#303 seam in `hosted_api._backup_storage`)
  + `fixtures/pricing-e2e.json` via `TORTOISE_PRICING_PATH` (pro/team
  `hourly_backups: true`, `e2e_small` cap tier) → E2E-5-D.
- Self-signed Stripe webhooks against a local `STRIPE_WEBHOOK_SECRET` with a
  local `STRIPE_PRICE_IDS` catalog → hermetic tier bump, zero Stripe network
  (E2E-3-D; the real-checkout live leg stays with the precedent suite
  `tests/e2e/test_billing_upgrade.py`, gated on `STRIPE_TEST_*`).
- Local JWKS mock + minted ES256 JWTs for the session-auth plane
  (E2E-6-D/8-D).
- Second subprocesses: a minimal-env "bare" server (unconfigured negatives)
  and the selfhost daemon (E2E-12-D).

Remote mode skips the cases whose seams are local-only (E2E-5-D, E2E-12-D,
bare-server legs) and shares ≤3 tenants (server-side register limit 3/hr/IP).

## Embedded daemon hygiene (shared dev machines)

Hermetic runs boot embedded FalkorDBLite/redislite daemons under `~/.tortoise`.
On shared dev boxes these can accumulate between sessions — the #176/#1003§4
leak class (hundreds of orphaned `redis-server` daemons pinning temp sockets,
~10 GB RSS, plus stale `~/.tortoise/index-*.pid` files).

- **Boot-timeout flakes are environmental.** The 60s boot budget (30s request
timeouts mid-suite) fails under CPU contention from orphaned daemons. Before
blaming the suite, check `pgrep -fc 'redislite/bin/redis-server'` — a clean
machine should show 0–2 daemons, not dozens.
- **Ops sweep** (prefer the reaper, not pkill). The reaper classifies orphans
  (liveness, ppid/detach, socket ownership) before killing — `pkill -f` also
  matches LIVE same-user suites mid-run, so only use it when no suite can be
  running (shared dev box: check other terminals/CI agents first):

  ```bash
  python -m tortoise.embedded_reaper --no-dry-run   # classified orphan sweep (default dry-run)
  # Last resort only (kills live same-user suites too):
  pkill -f 'redislite/bin/redis-server'
  ```

  Do NOT `rm -f ~/.tortoise/index-*.pid` — those are SessionIndexLock files
  (flock+PID, `tortoise/index_lock.py`), not daemon pidfiles, and a bare rm
  unlinks a live holder's lock inode (double-writer hazard the lock's
  `force_release()` guards against). Stale locks self-heal on acquire
  (kill-0 probe + 10-min age fallback); the reaper removes whole stale
  redislite dirs (sockets AND pidfiles).

- **Fixture-scoping/teardown:** session-shared embedded DB audit is #1012
(closed via PR #1108, orphans ~46 → 1); the per-session atexit/lifecycle bound
for test-spawned daemons remains open (beyond #1003 §4's ops-doc scope) —
tracked as #1231.

- **Org teardown (#14858):** every org `tenant_factory` registers is DELETED in
that fixture's finalisation (so it runs on failed tests too) via the product's
own door, `DELETE /v1/organizations/{org_id}` — owner-session-only. ⛔ That door
is a **soft** delete: it revokes keys, removes memberships and stamps
`deleted_at`; the org's graphs are dropped later by the retention sweep
(`_purge_deleted_orgs`, boot + hourly, after the grace) — it does not make them
gone now, and nothing here claims it does. The owner
credential is the deterministic `reg-<sha256(email.lower())[:12]>` identity the
product seeds the membership with; the harness mints that session from its own
JWKS in local mode. A run's log carries one `teardown: org <id> delete
scheduled (202); export -> 410` line per tenant as positive evidence, and any
refused delete or still-live org FAILS the test — a teardown that silently does
nothing is the defect this closes. On a REMOTE target the harness cannot sign
that session, so `tenant_factory` **refuses to create the org at all**
(`pytest.skip`) rather than sign one up and leak it: red *and* leaking is worse
than skipping. `E2E_REMOTE_LEAK_ACK=1` is the explicit opt-in that runs anyway
and declares the leak in the log.

> That positive evidence goes through `_live()` to **fd 2**, which reaches the
> job log only under CI's `--capture=sys` pairing (#2108). A locally captured
> passing run therefore shows no `teardown:` line — absence there is capture,
> not a skipped teardown; `tests/test_14858_hosted_teardown.py` is what proves
> the body runs.

  ⛔ **That door is a SOFT delete** — it revokes keys, removes memberships and
  stamps `deleted_at`; the org's rows and graphs are hard-deleted by the
  retention sweep (boot + hourly). The fixture therefore asserts what the door
  can promise (deleted-and-not-live), never "the graph is gone this second":
  on the CI/local lane the harness's own `tempfile.mkdtemp` DB is removed at
  session end, so nothing outlives the run, and `TORTOISE_TEAM_DELETE_GRACE_HOURS=0`
  means a harness-booted store that outlives the session waits out no restore
  window either. The drift reaper (`tools/reap_empty_test_graphs.py`, #14565)
  is NOT this suite's janitor and is never invoked here.

⛔ **Every org-minting call goes through a fixture.** `tenant_factory` for the
shared tenants, and `leased_org` (plus its `.provision(user_id)`) for legs that
must register inside a test body. FIVE doors create an org —
`POST /v1/register`, `POST /internal/provision`, `POST /v1/organizations`,
`POST /v1/agent/signup` and `POST /v1/onboarding/team` (a sub-org: Team + owner
Membership + its graph, keyless by #1716) — and the pin in `tests/test_14858_hosted_teardown.py`
counts the path TEXT across the whole directory (a superset of every spelling,
including a `urllib.request.Request(f"{base_url}/v1/register")`), failing when a
file exceeds its `KNOWN_UNLEASED` allowance. That inventory is not zero —
`test_01`, `test_03`, `test_06`, `test_08`, `test_09` and `test_13` still mint
orgs with no fixture teardown, tracked in **#14896**; the pin fails if a *new*
one appears or an inventoried one grows. (`test_12` appears in the inventory for
its six door *mentions* — a comment, its leased 409 re-submit, a docstring and
the import/export paths — and mints nothing unleased: `tenant_factory` makes two of its
four orgs and `leased_org` the other two, so every one of them is finalised.)

The ledger also records the **intent before the call**: `/v1/register` sits
inside `WaitBoundMiddleware`, whose handler keeps running when the response is
withheld ("the work may still complete on the server"), so a 504 can leave a
committed org behind. The email (or the locally generated provisioned org id)
is appended first, and the teardown reconciles an unanswered lease by minting
the `reg-<sha256(email.lower())>` session and deleting the org it finds — absence is
success.
