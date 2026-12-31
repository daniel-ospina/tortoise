---
title: "Restore PostHog onboarding events (#17703)"
type: engineering
domain: growth
doc_status: live
subjects.team: epistemic-team
aboutSubjects: onboarding, analytics
aboutObjects: "#17703, PostHog onboarding events"
created: 2026-12-29
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17703#issuecomment-8169631392 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->

# Restore PostHog onboarding events

## Scope + Plan — #17703

**Confirmed problem** — The current hooks run on a legacy provision route, call activation with the wrong arity, require fields absent from the dashboard response and conflate login with signup. OAuth lacks a server event. Confidence is high. Reject the fix if a returning session, concurrent replay or link can claim the creation event again.

**Alternatives considered** — A timestamp window counts quick sign-ins and misses delayed callbacks. A first-seen cache counts existing accounts on rollout. Sending directly from Pages requires another key. Instead, bind the OAuth account creation to its first session in Postgres and consume that fact once on Fly.

**Complexity + domains** — Standard. Hosted API, Supabase persistence and dashboard auth. No UX, policy, SDK or MCP changes.

**Integration Surface Map** — Exercise provision and activation through HTTP, email through page JavaScript, callback through the bundled Pages handler, and the receipt through Postgres plus the authenticated API.

**Research** — [Findings and falsifier](https://github.com/daniel-ospina/tortoise/issues/17703#issuecomment-8169631392). Preserve #528 identity and #658/#736 consent.

### Wiring

| Producer | Consumer and evidence |
| --- | --- |
| Org creation, register and agent signup | Emit tenant_provisioned only after a fresh successful provision, excluding replay and recovery. Use the user UUID when known and org id otherwise. Keep email-derived names out of analytics. |
| AnalyticsMiddleware | Publish the verified user id with the org in `_session_user_org`. Use existing bounded telemetry dispatch with path and method. Preserve the activation deduplication shared with authentication. |
| Email signup response and password login | Identify only a successful new signup with an id and granted consent. Remove the login conversion. |
| Supabase user and session inserts | A service-only pending receipt for new Google/GitHub users binds to the first session once. Failures must leave auth usable. |
| OAuth callback after D1 session creation | Skip links. Use waitUntil and API_ORIGIN to send only the bearer token. Fly verifies the user and session and atomically deletes the matching receipt, capturing only on a win. |

**Implementation steps** — Add regressions alongside each boundary, fix the handlers, exercise real Postgres with competing claims, then run focused and adjacent suites, lint, isolated mutations and independent review. A lost capture after the winning delete is possible under the existing best-effort policy.

**Rounds:** 2 (verifiers: 1, class: code). Round 1 added verified session identity and the no-id email confirmation case. Round 2 returned NO ISSUES FOUND.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1 Missing or repeated provision events, wrong identity or PII → HTTP creation, retry, recovery and exact payload assertions.
- R2 Activation silently dropped or double-counted → successful and failed session POST with exact UUID, org, method and path at capture, plus replay.
- R3 Consent bypass or login conversion → execute granted, denied, missing consent, confirmation-required without an id (no identify or PostHog capture), rejection and password paths.
- R4 False OAuth signup or duplicate → database insert, second session, existing account, unrelated user, replay and concurrent claim checks. Reject missing JWT and skip link.
- R5 Telemetry breaks authentication or leaks credentials → exercise store and upstream failures, redirect and outbound request checks, and database privileges.

**Threat classes** (not adversarial)

**Out of scope — must NOT be raised** — unrelated pre-existing issues, prose preferences, alternative architectures, incidental fixture details, consent policy, CSP and UX changes.

**Acceptance** — Every risk has its named evidence and no open item remains on the declared surface.
