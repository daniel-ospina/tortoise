# Security Policy

Tortoise is a graph engine that stores agent memory, and parts of it run as a hosted
service that holds customer API keys and session data. We take reports about it seriously.

## Reporting a vulnerability

**Please do not open a public issue, PR, or discussion for a security problem.**

Report privately through GitHub Security Advisories:

> <https://github.com/daniel-ospina/tortoise/security/advisories/new>

That channel is private between you and the maintainers, it gives us a place to develop and
review a fix with you, and it lets us publish a coordinated advisory with credit afterwards.

If you cannot use the advisory form, email <security@premiselabs.co> with the same content.
Encrypting is not required; if you prefer it, say so in a first plain-text message and we will
exchange keys.

### What to include

A useful report has: the affected surface (hosted API, MCP endpoint, SDK, CLI, self-host image),
the version or commit, what an attacker gains, and the shortest reproduction you have. A proof of
concept is ideal but a precise description is enough to start.

## What is in scope

- The hosted API and dashboard (`app.premiselabs.co`, `tortoise/hosted_api.py`)
- The MCP server and its transports (`tortoise/mcp_server.py`, `tortoise/mcp_auth.py`)
- The Python SDK surface (`TortoiseSDK`) and the shipped `tortoise` package
- The self-host images (`Dockerfile.hosted`, `Dockerfile.selfhost`) and the compose topology
- Authentication and session handling: API keys, OAuth, consent tokens, tenant isolation
- Injection into the graph query path (Cypher identifier/value construction)
- Path containment, SSRF in webhook registration, and credential redaction

## What is not in scope

- Findings that require a compromised maintainer machine or a leaked maintainer credential
- Missing hardening headers on non-application hosts, or on responses with no session or data
- Denial of service from a deliberately abusive client against your own tenant's quota
- Reports produced solely by an automated scanner with no demonstrated impact
- Secrets that are documentation-shaped test fixtures (for example the redaction fixtures under
  `tests/`) — tell us anyway if one is **live**, and we will rotate it. Fixtures should be
  assembled so they do not match a scanner rule at all (our own one is split across two string
  halves). The inline `gitleaks:allow` comment is **not** a remedy here: the scan runs with
  `--ignore-gitleaks-allow`, so the marker carries no weight, and the sanctioned remedy is a
  `.gitleaksignore` entry merged into the protected branch — the scan honours the base's copy of
  that file and never the one carried by the change under review. Note what an entry covers: a
  three-part `file:rule:line` entry is honoured **only for a path the change does not touch**
  (otherwise it could silence a secret that change introduces at that same line — a fingerprint is
  not commit-scoped), so a pull request that edits the fixture file itself needs a commit-scoped
  four-part `commit:file:rule:line` entry, or the fixture reshaped so no entry is needed. Please
  don't report deliberate fixtures as exposures.
- Social engineering, physical access, and third-party services we merely use

## How we respond

| Stage | Target |
|---|---|
| Acknowledge the report | 3 business days |
| Initial assessment (in scope? severity?) | 10 business days |
| Fix or mitigation for high/critical | 30 days |
| Public advisory | after a fix ships, or 90 days after the report, whichever comes first |

We are a small team and these are targets, not a contract. If a deadline is going to slip we will
tell you rather than go quiet.

We do not run a paid bounty programme today. We will credit you in the advisory and in the release
notes unless you ask us not to.

## Supported versions

Tortoise is pre-1.0 and ships from `main`. Security fixes land on `main` and in the next release;
we do not maintain backport branches for older minor versions. If you are self-hosting, track the
published image tags rather than a pinned older digest.
