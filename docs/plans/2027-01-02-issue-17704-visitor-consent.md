---
title: Visitor consent implementation plan
type: engineering
domain: platform
subjects.team: epistemic-team
doc_status: live
created: 2027-01-02
aboutSubjects: tortoise
aboutObjects: tortoise
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17704#issuecomment-8300929877 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->

# Visitor consent implementation plan for #17704

**Team:** epistemic-team

### Scope + Plan — visitor permission on the website and at sign-up

**Objective:** Let visitors control optional analytics without making it a condition of sign-up.
**Indicator:** Optional scripts before permission, advertising details queued and pages without a reachable withdrawal control.
**Target:** Zero for all three across the six existing pages.

**Confirmed problem** — The old page loaded PostHog even after a refusal. The sign-up flow could also prepare private details for advertising. Confidence is high from tests with all outside traffic blocked. Whether the details reached a vendor is unknown.

**Alternatives considered** — A shared cookie saves a prompt but reaches other sites. Waiting preserves the existing problems. The approved design asks independently on the website and at sign-up. Each offers Decline, Allow analytics and Privacy choices for withdrawal.

**Complexity + domains** — Standard. Code and visitor experience. Medium interaction, accessibility and integration risk. No data model change.

**Research** — [Decision and evidence](https://github.com/daniel-ospina/tortoise/issues/17704#issuecomment-8300929877). The approved decision covers the five choices, so no second comparison was needed.

Path: decided-ruling (Tortoise decision `1a2c512b3f4-d8d96180cba1`)

### Integration Surface Map

| Surface | Direction and contract | Test layer and failure modes |
|---|---|---|
| Browser storage and tabs | Each site remembers its own answer | Browser and integration tests for blocked storage, withdrawal and stale grants |
| PostHog | Only load after permission, with recording off | Script and queue checks for early or repeated loading |
| Sign-up and sign-in return | Keep the destination and omit advertising | Mock sign-up and response tests for private details and lost destinations |

### Wiring

| Caller | Change | Check |
|---|---|---|
| Product, product teams, investors, design partners, sign-up and recovery pages loading `/consent.js` | Read the choice first, then start or stop measurement. Keep withdrawal outside hidden sections. | Test the buttons on all six pages and the consent notification used to count visits. |
| Email sign-up and pending confirmation | Remove advertising queue entries. Keep identification conditional on permission and a valid account. | Test each answer and completion state. |
| Return from external sign-in | Redirect directly to the validated destination. | Test normal, unsafe, claim and recovery destinations. |

### Review Scope Contract

**Class:** code

**Risk surface**
- R1 Early loading, stale permission or inaccessible withdrawal → browser and consent state tests.
- R2 Private details queued for advertising → sign-up and confirmation tests with and without permission.
- R3 A broken sign-in return → redirect and reset tests.
- R4 Unexpected tracking elsewhere → static coverage, dashboard build and checks for extra scripts and recording.

**Threat classes** (not adversarial)

**Out of scope** — Home and help pages, dashboard recording, header and privacy notice changes, server signup accounting, Google publication and Microsoft Clarity.

**Acceptance** — Every visitor can refuse and withdraw. No optional script loads before a grant. Sign-up works without an advertising handoff. Verify the live Google setup separately before requesting permission to publish anything.

**Rounds:** 1 (verifiers: 1, class: code)

### Verification Plan

Run the dashboard tests with `npm test` in `website/apps/dashboard`. Check the consent state transitions, sign-up event payloads and redirect responses. Run `tests/test_website_static.py` and `tests/test_signup_form_safety.py` for the page contracts. Use the legal suite's offline Playwright test for phone layouts, focus, withdrawal and return visits without vendor contact. No database writes or live advertising tests.
