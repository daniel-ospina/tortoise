---
title: "Privacy Policy draft — hosted Tortoise (#657)"
type: legal
domain: legal
doc_status: draft
subjects.team: epistemic-team
created: 2026-08-08
---
# Privacy Policy — Hosted Tortoise Service (premiselabs.co/tortoise)

> **STATUS: DRAFT-FOR-G-GATE — not final, not owner-approved.**
> This is Task T2's deliverable for issue daniel-ospina/tortoise#657. It goes to the owner's G-gate review (T3) before any build work. The rendered page (`website/privacy.html`) is produced at T4 from the owner-approved version of this draft.

---

## Draft metadata (for the G-gate reviewer — not part of the published policy)

| Field | Value |
|---|---|
| Issue | daniel-ospina/tortoise#657 |
| Task | **T2** — Privacy Policy content draft |
| Date | 2026-08-08 |
| Status | **draft-for-G-gate** |
| Effective date | `[effective date to be set to the actual deploy date at T8]` (G-gate ① LOCKED) |
| Controller | Daniel Ospina, individual operating as "Premise Labs" (d/b/a) — natural person, NOT a registered entity (D4 LOCKED) |
| Jurisdiction of residence | **United Kingdom** — owner clarification 2026-10-21 (`i have legal residence in the UK`), superseding the 2026-08-08 Mexico premise. Reissued through the versioned procedure (§15), which is the record of the versions — the change this header anticipated. The Delaware governing-law note in the ToS/DPA is a SEPARATE recorded decision and is NOT touched by it (#9486) |
| Host of the service | `premiselabs.co/tortoise` — **CORRECTED 2026-11-12**: this draft said `tortoise.premiselabs.co`. Epic #11762 consolidated the marketing surface onto ONE host and made that hostname a permanent 301; **#12058 reissued the rendered pages for it**, and `tests/test_website_static.py` forbids the retired host on every **marketing** page (`website/*.html`). The app-origin pages are NOT covered by that guard — `signup.html`'s `/auth` canonical is a recorded deferral (#12057) — so it is not a repo-wide prohibition. The two body sentences below (§Scope, §9) are recorded at their RENDERED wording (`website/privacy.html:159,264`, verbatim): `at tortoise.premiselabs.co` → `at premiselabs.co/tortoise`, and `<https://tortoise.premiselabs.co/dpa>` → `<https://premiselabs.co/dpa>`. Substance unchanged — same service, same DPA, one address instead of a 301 hop. **The published-record half — a version bump and a revision-history row on both documents, which §15's contract and this page's own versioning sentence promise — is #12086, NOT discharged here** |

### Step 5 — delete-account capability check (build-time, G-gate ⑧)

**RESULT: ABSENT (2026-08-08, re-verified this session).** Evidence:

- `website/welcome.html` — grep for `delete-account|account-settings|deactiv|deleteUser|account-management`: **no matches**; links only to Dashboard (`https://app.premiselabs.co`), signup, self-hosted (no account-settings surface).
- `apps/dashboard/` — **shell only** (single `index.html`; no account-management UI/content).
- `apps/graph-viz/server/main.py` — only content-level deletes: `DELETE /api/points/{point_id}` and `DELETE /api/edges/{edge_id}`; **no user/account deletion endpoint**.
- Full-tree grep for `deleteUser|auth.admin|listUsers|removeUser`: **no matches** anywhere in `website/` or `apps/`.

**CHOSEN BRANCH: SCOPED CLAIM** (matches the plan's expected outcome). The policy below does **not** promise an in-product delete button. Primary erasure path = **"request deletion via GitHub issues"** + Art. 12(3) one-month commitment + 2-month extension-with-notice + Art. 12(6) identity verification + redaction guidance. A product follow-up for the self-service delete feature is filed per scope §6.2 #5 (Supabase Auth admin `deleteUser` + dashboard account UI). If the capability lands before deploy, re-run this check and switch §16 to the in-product path (record evidence in this header).

### LFPDPPP note (SUPERSEDED 2026-10-21 — the premise was false)

The 2026-08-08 clarification recorded the operator as **Mexico-based**, and LFPDPPP was applied on that
basis: §1 asserted it, ARCO rights were routed to <hello@premiselabs.co>, and a standalone Aviso de
Privacidad in Spanish was published at `/aviso-privacidad` (#658).

**The owner corrected the premise on 2026-10-21: legal residence is the United Kingdom.** The controller
is therefore **UK-established**, and:

- §1 states **UK GDPR + the Data Protection Act 2018** and the **ICO** complaint route, and carries a
  **Mexico** paragraph that says the controller is not established there and points Mexican data subjects
  at the ordinary request path — deliberately NOT an absolute "the LFPDPPP does not apply", because the
  2025 LFPDPPP also reaches foreign controllers by other limbs (means/equipment in Mexican territory),
  which non-establishment alone does not dispose of (recorded on #9486);
- §12 names the **UK International Data Transfer Agreement / UK Addendum** as the instrument for
  UK-GDPR transfers;
- the **Aviso de Privacidad is RETIRED**: the file is deleted and `/aviso-privacidad` 301s to `/privacy`,
  which is the privacy notice. Nothing in the legal surface links it any more.

The Delaware governing-law convention (a ToS/DPA choice, not a residence fact) is untouched: it is a
recorded decision whose reopen is tracked on #9486.

### Outline coverage (16 areas per plan T2 Step 1 → sections)

① controller identity/contact + Art. 27 → §1 · ② data categories + expectation line → §2 · ③ analytics/cookies → §3 · ④ legal bases + purposes + PECR/ePrivacy → §4 · ⑤ CCPA/CPRA + Meta sharing/joint-controller + Shine the Light → §5 · ⑥ retention → §6 · ⑦ security → §7 · ⑧ user rights → §8 · ⑨ DPA → §9 · ⑩ processors → §10 · ⑪ no-AI-training → §11 · ⑫ international transfers → §12 · ⑬ no-intentional-sensitive-PII → §13 · ⑭ PostHog residency (folded into transfers) → §12 · ⑮ version/effective date + revision history → §15 · ⑯ user rights/erasure → §16.

### Canonical-sentence inventory (verbatim, count = 12)

1. no-training — "we do not use your content or usage data to train AI models" (§11)
2. no-sale (statutory headline) — "We do not sell your personal information." (§5)
3. sharing pair — "we share limited data with advertising/analytics providers as disclosed in this policy." (§5) — the **only** present-tense guard-regex match in the policy body by design (pinned expected match for the T7 guard)
4. minimal-PII — "we do not intentionally collect sensitive personal information" (§13)
5. eligibility — "you must be at least 18 years old" (§2)
6. Art. 27 — "We are not currently established in the EU/EEA. If we become subject to EU GDPR Art. 27, we will designate and disclose an EU representative here." (§1 — qualified to the EU GDPR, because the policy defines "the GDPR" as the UK GDPR; UK GDPR Art. 27 would require a UK representative, and this controller is established in the UK)
7. consent banner — "you can give or withdraw consent at any time via the consent banner" (§3, §4)
8. deployed PostHog — "PostHog is a data processor; data is stored in the United States" (§3, §12) — the former repo-state sentence ("no analytics tools are currently deployed") is REMOVED: the tree now ships consent.js + the PostHog loader (#658). GA4 is ALSO deployed — delivered via the Google Tag Manager container (GTM-WQR34GSC, owner decision #736), consent-gated at the GTM load.
9. purposes (passive) — "your email address and account information are used to deliver the service, respond to requests, and manage billing; usage data is used to improve the product" (§4)
10. expectation — "we expect users not to place sensitive data in the service" (§2)
11. Art. 12(6) — "we may request identity verification before acting on any request" (§16)
12. PostHog residency — "PostHog is a data processor; data is stored in the United States" (§12) — config resolved at the #658 region fix (US Cloud, default — owner decision 2026-08-08)

### Drafting-rule compliance (classification rule, pinned)

- Processors, data categories, retention, and transfer statements use **passive/impersonal** phrasing ("data is processed by Supabase for authentication", "account data includes your email address", "data is retained only for as long as needed") — they never match the guard regex `we (use|collect|share|sell|process|retain|store|transfer)\b`.
- The **only** present-tense guard match in this document is the pinned canonical pair sentence (inventory #3). All other present-tense claims are from the approved pinned set.
- Analytics disclosures are **per-tool**: PostHog and Google Analytics (GA4) are deployed (GA4 via the consent-gated Google Tag Manager container, GTM-WQR34GSC) and capture data only with consent via the banner; Meta Pixel, X (Twitter), and LinkedIn are conditional/future ("not deployed yet and may be activated with your consent; consent is managed via the consent banner"). No present-tense claims for the undeployed tools.
- The policy body never uses the combined "no sale or sharing" negative-phrase construction; the canonical co-occurrence pair (inventory #2 + #3) is used instead.
- **Re-check steps (process, not body text):** when the Meta Pixel, X, or LinkedIn tags activate, re-verify the §5 sharing disclosure + joint-controller wording still match reality; re-verify the §3/§12 PostHog sentences if the US Cloud residency ever changes; re-verify the GA4-via-GTM sentence if the container is ever removed or the measurement ID changes. No dedicated "Do Not Sell or Share My Personal Information" link ships this release (deferred to #658 tooling — no dead link ships).

---

<!-- Deliberate: this file is a two-part document — a drafting/G-gate preface
  with its own H1 (above), then the policy itself, which opens with its own H1.
  The config already carves out the frontmatter-title case for the same reason
  (front_matter_title: ""); this is the body-title twin of it. The sibling TOS
  draft (`2026-08-08-657-tos-draft.md`) has the identical two-H1 shape.
  Every other MD025 report in this repo is real, so the rule is left ON and
  suppressed for this one line only. -->
<!-- markdownlint-disable-next-line MD025 -->
# Privacy Policy

**Effective date:** [effective date to be set to the actual deploy date at T8]
**Version:** 1.4

## Scope of this policy

This Privacy Policy describes how personal data is processed in connection with the **hosted Tortoise service** operated by Premise Labs at `premiselabs.co/tortoise` (and its API at `api.premiselabs.co`).

This policy does **not** apply to self-hosted deployments of the Tortoise software. In a self-hosted deployment, the operator of that deployment is the data controller for any personal data processed there, and that operator's own policies apply.

This policy is written in plain English. It describes current practices truthfully and, where the service may introduce tools in the future (such as analytics instrumentation), it describes those tools now in conditional terms so this document stays accurate when they are activated ("disclose now, instrument later").

---

## 1. Controller identity and contact (outline ①)

**Data controller:** Daniel Ospina, an individual operating the hosted Tortoise service under the name "Premise Labs" (d/b/a "Premise Labs").

Premise Labs is **not a registered legal entity**. The data controller is the natural person named above, acting in their personal capacity.

**Jurisdiction of residence:** United Kingdom.

**Contact for privacy matters:** email <hello@premiselabs.co>. This is the controller's designated contact channel for all privacy inquiries and requests.

**EU/EEA representative (EU GDPR Art. 27):** "We are not currently established in the EU/EEA. If we become subject to EU GDPR Art. 27, we will designate and disclose an EU representative here."

**UK GDPR and the Data Protection Act 2018:** the controller carries on the business from the United Kingdom, so it is established here, and the UK GDPR and the Data Protection Act 2018 apply to the processing described in this policy. References to "the GDPR" below mean the UK GDPR and, where relevant, the EU GDPR; the EU GDPR articles cited throughout this policy are numbered identically.

**Transfers and complaints (UK):** the GDPR rights in §8 and the response commitment in §16 apply here as UK GDPR provisions, and in §12 the UK's International Data Transfer Agreement and the UK Addendum stand in for the SCCs — the UK Extension to the EU–US Data Privacy Framework also applies where a recipient participates. You may lodge a complaint with the UK supervisory authority, the Information Commissioner's Office (ICO), at [ico.org.uk/make-a-complaint](https://ico.org.uk/make-a-complaint/), or, where one exists, with the supervisory authority of your country of residence.

**Mexico:** the controller is not established in Mexico. This policy describes the processing for all users, including users in Mexico, and does not limit any right you may have under Mexican law. If you are in Mexico and want to exercise access, rectification, cancellation or objection rights, send the request to <hello@premiselabs.co>. A request made under Mexican law is answered within 20 Mexican business days of receipt of a complete request, and the two-month extension in §16 is not applied to it.

## 2. Data processed by the service (outline ②)

The service processes the following categories of personal data:

- **Account data.** Account data includes your email address, authentication credentials, and account identifiers. Authentication is managed through an identity and database provider (Supabase), and sign-in may be completed through the GitHub or Google OAuth identity providers. This category is required for account creation, authentication, and billing.
- **Usage data.** Usage data includes information about how the service is used — for example, API requests made, features used, and performance signals. Usage data is not tied to your identity beyond your account.
- **Analytics data.** Analytics data includes behavioral and technical signals processed by the analytics tools (PostHog and Google Analytics (GA4)) when you give consent via the consent banner, and by planned tools (Meta Pixel, X (Twitter), and LinkedIn) when those tools are activated — see §3.
- **Waitlist data.** Email addresses submitted through the waitlist form on premiselabs.co are stored in a subscription database and used solely to send launch notifications and updates related to the waitlist. Consent is given by submitting the form, and every message includes an unsubscribe option.
- **Session recordings.** Where an organization has session recording enabled, the content of AI agent sessions is captured by a recording extension that a member installs on their own machine, and is stored in the organization's memory. This category is processed as described in §4 and retained as described in §6. Session content may include third-party personal data that a member records — do not record sessions you are not entitled to share.

**Sensitive data — expectation.** "we expect users not to place sensitive data in the service" — do not place health data, biometric data, government identifiers, or other sensitive personal data in the service. See §13.

**Eligibility.** The service is intended for use by adults: you must be at least 18 years old to create an account or use the service. The service is not directed to children.

## 3. Analytics and cookies (outline ③)

**Deployed analytics tools.** The following analytics tools are deployed on the tortoise funnel pages (product, signup, sign-in, and welcome pages), and they capture data only after you give consent via the consent banner:

- **PostHog** — product analytics (PostHog Inc.). PostHog is a data processor; data is stored in the United States.
- **Google Analytics (GA4)** — audience and product analytics (Google LLC), delivered through Google Tag Manager. GA4 loads only after you give consent via the consent banner.

**Planned tools, disclosed now.** The following analytics tools are not deployed yet and may be activated with your consent; consent is managed via the consent banner:

- **Meta Pixel** — advertising measurement and conversion tracking (Meta Platforms, Inc.).
- **X (Twitter)** — advertising and conversion tracking (X Corp.).
- **LinkedIn** — advertising and conversion tracking (LinkedIn Corporation).

Cookies and similar technologies are used by these tools when activated. You can give or withdraw consent at any time via the consent banner.

Until consent is given, PostHog captures no data, the planned tools are not loaded, and no data is sent to them. Google Tag Manager itself is loaded only after consent, so GA4 and any other tags it contains cannot fire before consent is given.

## 4. Purposes of processing and legal bases (outline ④)

**Purposes of processing:** "your email address and account information are used to deliver the service, respond to requests, and manage billing; usage data is used to improve the product"

**Legal bases under the GDPR.** Processing is based on the following grounds, as applicable:

- **Performance of a contract (Art. 6(1)(b)):** account data is processed to deliver the service the user signs up for, including authentication and account administration.
- **Performance of a contract (Art. 6(1)(b)) and legitimate interests (Art. 6(1)(f)):** where an organization has session recording enabled, the session content its members contribute is processed to deliver and operate that organization's stored memory — the service the organization uses. Recording is enabled by default for an organization and is governed by the [Terms of Service](../../website/tos.html); it can be switched off for the organization at any time, which stops new captures.
- **Legitimate interests (Art. 6(1)(f)):** usage data is processed to operate, secure, and improve the product, and to prevent abuse.
- **Consent (Art. 6(1)(a)):** analytics tools are activated and process data only after consent is given, as described in §3; waitlist email addresses are processed to send the requested launch notifications, with consent recorded when the waitlist form is submitted.
- **Legal obligation (Art. 6(1)(c)):** billing and transactional records may be processed to comply with tax and accounting obligations, where applicable.

Consent, where given, may be withdrawn at any time with effect for the future. Under PECR, and the equivalent ePrivacy rules where you are in the EU/EEA, non-essential cookies and pixels are subject to the same consent: you can give or withdraw consent at any time via the consent banner.

## 5. California — CCPA/CPRA disclosures (outline ⑤)

**We do not sell your personal information.** Consistent with the California Consumer Privacy Act (CCPA), as amended by the California Privacy Rights Act (CPRA): we do not sell your personal information, and no personal information has been sold in the preceding 12 months. we share limited data with advertising/analytics providers as disclosed in this policy.

**"Sharing" disclosure for the Meta Pixel (conditional).** If the Meta Pixel is activated, data processed through the Pixel is shared with Meta as an advertising provider, and that may constitute "sharing" for cross-context behavioral advertising under the CPRA. When the Pixel is activated, Meta is a joint controller of personal data processed through the Pixel, and shared data may be used by Meta for its own purposes. Data is shared with Meta only after consent is obtained, as described in §3.

**Opt-out rights.** No dedicated "Do Not Sell or Share My Personal Information" opt-out link is offered at this time, because no sale occurs and no sharing occurs until analytics tools are activated with consent. Consent is managed via the consent banner; a dedicated opt-out control will be added if the Meta Pixel is activated. Until then, opt-out and all other California privacy requests may be submitted through the contact channel in §1.

**Shine the Light (Cal. Civ. Code § 1798.83).** California residents may request, once per calendar year, information about personal information disclosed to third parties for their own direct marketing purposes in the preceding calendar year. Requests may be submitted through the contact channel in §1.

**Non-discrimination.** You will not be denied goods or services, charged different prices, or provided a different quality of service for exercising your California privacy rights.

## 6. Retention (outline ⑥)

Personal data is retained only for as long as needed to deliver the service and to fulfill the purposes described in this policy. When data is no longer needed, it is deleted or de-identified.

Retention carve-outs, stated honestly:

- **Billing and transactional records** are retained as required by applicable law, including tax and accounting obligations (GDPR Art. 17(3) carve-out for legal compliance).
- **Analytics data** is handled in accordance with the analytics section (§3) and the retention terms of each analytics provider; analytics data is not silently claimed to be deleted.
- **Memory graphs.** Deleting a memory graph removes it from your view immediately and revokes its API keys. It stays restorable from the organization's "Trash" for 7 days. After that it is permanently erased, together with its backup copies.
- **Session recordings.** When an organization has session recording enabled, agent sessions recorded on a member's own machine are retained **until they are deleted** — there is no retention window and no automatic expiry. This is deliberate rather than an oversight: Tortoise is a memory product, and keeping what has been recorded is the service being delivered, not an incidental retention choice. The purpose of the processing (§4) requires that recorded sessions remain available to the organization for as long as the organization or the member who contributed them keeps them, so retention ends on deletion rather than on a timer. Deletion is performed by the organization's members: any member of the organization can view the organization's recorded sessions and delete them. (Deletion scoped to the member who contributed a session, and organization-wide deletion by an administrator as a separate control, are planned refinements rather than current behaviour.) Turning recording off stops new captures; it does not delete sessions already recorded. A member who leaves an organization loses access when their membership ends, and sessions they contributed before leaving remain part of that organization's stored memory until deleted.
- **Accounts.** Deleting a team account removes it from your view immediately, revoking its API keys and ending its members' access. It stays restorable for 7 days. After that the team account's live data is permanently erased. Deleting your personal account also deletes every team for which you are the only owner: those teams are removed from your view immediately, with their API keys revoked and their members' access ended. The account's live data is permanently erased after the same 7-day window, during which the deletion can be reversed by contacting the email channel in §16.
- **Backups.** Our backups cover the last four weeks. A backup taken while your data was live can therefore still contain it for up to four weeks. The two deletion paths differ in how their own backup copies end: a deleted memory graph's own backups are erased when its 7-day window ends, while deleting an account does not actively purge its copies in our backups — those age out on the same four-week cycle. A deleted session recording is likewise not actively purged from snapshots taken before its deletion; those copies age out on the same four-week cycle, so deletion of a recording is complete in the live service immediately and in backups within four weeks.

## 7. Security (outline ⑦)

Reasonable technical and organizational measures are applied to protect personal data:

- Data in transit is encrypted using TLS.
- Passwords are stored using salted hashing.
- Access to production systems is restricted to authorized personnel and protected by authentication.
- Access to personal data is limited to what is necessary to operate and support the service.

No security measures are absolute, and the security of the internet cannot be guaranteed. You are responsible for keeping your account credentials confidential.

## 8. Your rights (outline ⑧)

**GDPR rights.** The controller is established in the United Kingdom, so the UK GDPR gives you these rights wherever you are located; where the EU GDPR applies, it gives you equivalent rights. You have the right to:

- **Access** a copy of your personal data;
- **Rectify** inaccurate personal data;
- **Erasure** ("right to be forgotten");
- **Restrict** processing in certain circumstances;
- **Data portability** — receive personal data you provided in a structured, machine-readable format;
- **Object** to processing based on legitimate interests;
- **Withdraw consent** at any time, where processing is based on consent;
- **Lodge a complaint** with a supervisory authority where one exists in your country of residence — for the UK that is the Information Commissioner's Office, at [ico.org.uk/make-a-complaint](https://ico.org.uk/make-a-complaint/).

**CCPA/CPRA rights.** If you are a California resident, you have the right to:

- **Know** the categories and specific pieces of personal data processed about you;
- **Delete** personal data, subject to legal exceptions;
- **Correct** inaccurate personal data;
- **Opt out** of the "sale" or "sharing" of personal data — not applicable at this time because no sale or sharing occurs (§5), and exercisable via the contact channel in §1;
- **Non-discrimination** for exercising these rights.

Where rights under different laws overlap or conflict, the applicable law governs. All requests are subject to identity verification as described in §16.

## 9. Data Processing Agreement (outline ⑨)

A copy of the Data Processing Agreement (DPA) is available at <https://premiselabs.co/dpa>.

Under GDPR Art. 28(3), a DPA is required whenever a processor relationship exists — regardless of deal size, including for free-tier users. The DPA applies to the processor relationships described in §10 and takes effect when personal data is submitted to the service.

## 10. Processors and third-party sharing (outline ⑩)

Personal data is shared only with the processors and providers listed below, and only to the extent necessary to operate the service. Each processor is engaged under a data processing agreement that complies with GDPR Art. 28, and processors act only on documented instructions.

The table in [the Data Processing Agreement, §8](../../website/dpa.html#subprocessors) is the canonical subprocessor list, with the same providers, processing tasks, and statuses.

- **Fly.io** — the hosted API (`api.premiselabs.co`) is hosted and TLS-terminated by Fly.io. In use.
- **Cloudflare** — the website and dashboard (`premiselabs.co`, `app.premiselabs.co`) are hosted and delivered by Cloudflare, with bot protection (Turnstile), encrypted backup storage (R2), and text-embedding compute via Workers AI (no retention after request processing, no model training). In use.
- **Supabase** — authentication, account records (email/login), the primary relational database, and audit logging are processed by Supabase. In use.
- **FalkorDB Cloud** — active memory graphs are stored in the managed graph database operated by FalkorDB Cloud. In use.
- **Fireworks AI** — primary AI extraction inference is processed by Fireworks AI (US provider; Zero Data Retention, no model training). In use.
- **Together AI** — fallback AI extraction inference is processed by Together AI (US provider; Zero Data Retention, no model training). In use.
- **OpenRouter** — tertiary fallback AI extraction routing is processed by OpenRouter, restricted to Zero Data Retention Western providers. In use.
- **Resend** — transactional emails (organization invitations, sign-in verification, billing notices) are processed by Resend. In use.
- **Sentry** — hosted API error tracking and operational fault monitoring are processed by Sentry. In use.
- **Stripe** — payment processing for paid plans is processed by Stripe. In use.
- **GitHub** — sign-in may be completed through the GitHub OAuth identity provider; when you choose that option, identity data is processed by GitHub. Optional repository and issue indexing is processed by GitHub when connected, and rights-request submissions are processed there. In use.
- **Google** — sign-in may be completed through the Google OAuth identity provider; when you choose that option, identity data is processed by Google. In use.
- **PostHog** — analytics data is processed by PostHog when you give consent via the consent banner (§3). In use (loaded only after consent).
- **Google Tag Manager** — the consent-gated tag container that delivers GA4 and, when activated, the X and LinkedIn tags; it is loaded only after consent via the consent banner (§3). In use (loaded only after consent).
- **Google Analytics (GA4)** — analytics data is processed by Google when you give consent via the consent banner (§3). In use (loaded only after consent). Delivered via Google Tag Manager.
- **Meta (Meta Pixel)** — if the Meta Pixel is activated with consent, data is processed by Meta Platforms, Inc. (§3). When activated with consent.
- **X (Twitter)** — if the X advertising tag is activated with consent, data is processed by X Corp. (§3). When activated with consent.
- **LinkedIn** — if the LinkedIn Insight Tag is activated with consent, data is processed by LinkedIn Corporation (§3). When activated with consent.

No other sharing of personal data occurs, except as required by law or with your consent.

## 11. AI training (outline ⑪)

**we do not use your content or usage data to train AI models** — at any tier, free or paid, now or in the future under this policy. This is a commitment of the product, not a limitation of a plan.

## 12. International data transfers (outline ⑫, ⑭)

Personal data may be transferred to, and processed in, countries other than the country where you reside, including the United States, where the service's infrastructure and processors are located.

Where personal data is transferred from the EU/EEA, the UK, or Switzerland, appropriate safeguards are provided:

- **Data Privacy Framework (DPF):** transfers to processors that participate in the EU–US DPF, the UK Extension, or the Swiss–US DPF rely on those certifications.
- **Standard Contractual Clauses (SCCs):** where a processor does not rely on the DPF, transfers are protected by SCCs adopted by the European Commission or equivalent safeguards; for transfers from Switzerland, the Swiss Addendum to the EU SCCs. For transfers subject to the UK GDPR, the equivalent instrument is the UK's International Data Transfer Agreement, or the UK Addendum to the EU SCCs — one of the two is put in place before any transfer that needs it, and both are "equivalent safeguards" for this purpose.

**PostHog US residency.** PostHog is a data processor; data is stored in the United States. EU- and UK-origin analytics data captured with consent is stored in the United States.

## 13. Sensitive data (outline ⑬)

**we do not intentionally collect sensitive personal information.** Sensitive personal data — such as health data, biometric data, government identifiers, racial or ethnic origin, or other special-category data — is not requested, and is not needed for any feature of the service.

As stated in §2, "we expect users not to place sensitive data in the service." If you place sensitive data in the service despite this expectation, that data is processed at your direction in the same way as other content you submit, and you are responsible for ensuring you are entitled to process it.

## 15. Version, effective date, and document history (outline ⑮)

**Current version:** 1.3
**Effective date:** [effective date to be set to the actual deploy date at T8]

This policy is versioned. When this policy changes, the version number and effective date are updated, and a new entry is added to the document history below. Material changes are posted before they take effect.

### Document history / revisions

| Version | Effective date | Summary |
|---|---|---|
| 1.3 | 2026-10-21 | Corrective as to the controller — the same natural person, no right reduced, no user obligation changed — and the additions below are commitments the policy did not previously state. Corrected the controller's jurisdiction of residence to the United Kingdom (it read Mexico), replaced the Mexican LFPDPPP paragraph with the UK GDPR / Data Protection Act 2018 position, the ICO complaint route and a Mexico request path, removed the location gate from §8's GDPR rights and added the ICO to its complaint bullet, named the UK's International Data Transfer Agreement and the Swiss Addendum in §12, said there that UK-origin as well as EU-origin analytics data is stored in the United States, qualified the Art. 27 reference to the EU GDPR (§1), stated the §16 deadline for a request made under Mexican law, and cited PECR in §4. The standalone Aviso de Privacidad (Spanish LFPDPPP notice) is retired; this policy is the only privacy notice we publish. |
| 1.2 | 2026-10-08 | Added disclosure of session recordings as a processed category (§2) with its purpose and legal basis (§4); added the session-recordings retention statement to §6 (retained until deleted, no automatic expiry; who may delete; departure; recording off does not delete; the backup residual), and cross-referenced it from §16. |
| 1.1 | 2026-09-30 | Added self-service account deletion and the account-deletion retention windows to §6 and §16. |
| 1.0 | 2026-08-08 | Initial publication of the Privacy Policy for the hosted Tortoise service. |

## 16. Exercising your rights — deletion and other requests (outline ⑯)

**Primary mechanism: email.** To make a privacy request other than the in-product account deletion described below (access, correction, export, restriction, objection) — or to request deletion of your account when you cannot sign in — email your request to <hello@premiselabs.co>.

**Response commitment.** Requests are answered within **one month** of receipt, as required by GDPR Art. 12(3). If a request is complex or numerous, the response period may be extended by up to two additional months; you will be informed of any extension within one month of receipt, together with the reasons for the delay. The exception is a request made under Mexican law, which is answered within the 20 Mexican business days stated in §1, or within one month under GDPR Art. 12(3) if that is earlier.

**Identity verification.** we may request identity verification before acting on any request (GDPR Art. 12(6)). Where a request cannot be verified or is manifestly unfounded or excessive, the request may be refused or a reasonable fee may be charged, as permitted by law.

**What this channel covers.** The email channel covers: (a) account data, (b) non-account data, (c) users who cannot log in to their account, and (d) access, export, and objection requests. It is the general-purpose rights channel for this release.

**Deletion scope.** When a deletion request is fulfilled, account and associated data is deleted or de-identified, subject to the retention carve-outs in §6 (billing/transactional records retained as required by law; analytics data handled per the analytics section). Deletion does not extend to content you have already shared publicly or to data that others have lawfully obtained. A deleted memory graph, user account, or team account remains restorable for 7 days. After that, the deleted item's live data is permanently erased; for a deleted account, copies in our backups are not actively deleted and age out on the four-week cycle described in §6. §6 covers how a deleted memory graph and a deleted account are erased, and the [retention and deletion policy](https://github.com/daniel-ospina/tortoise/blob/main/docs/retention-and-deletion.md) is the single source of truth for these windows. **Session recordings are not governed by the 7-day restore window:** they are retained until deleted, as described in §6.

**Self-service account deletion.** You can delete your personal account yourself from the dashboard's Profile tab. Every team for which you are the only owner is deleted with your account, and those teams are removed from your view immediately with their API keys revoked and their members' access ended. During the recovery window described in §6, a deletion can be reversed by contacting us through the email channel above; after that window the account's live data is permanently erased and — as stated in §6 — its copies in our backups are not actively deleted but age out on the four-week cycle. No in-product restore control is offered: a deleted account is restored only through the channel above, and we do not promise a self-service restore.

---

*Questions about this policy may be submitted through the contact channel in §1.*
