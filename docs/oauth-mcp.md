---
title: "OAuth 2.1 for Remote MCP Auth (hosted)"
type: reference
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-oauth-mcp
domain: platform
doc_status: live
created: 2026-08-15
updated: 2026-12-18
---

# OAuth 2.1 for Remote MCP Auth (hosted)

The hosted MCP endpoint (`https://api.premiselabs.co/mcp`) accepts two Bearer
credential types:

| Credential | Format | Purpose |
|---|---|---|
| Tenant API key | `Bearer tt_<key>` | Static key fallback for CLI and scripted access |
| OAuth 2.1 access token | `Bearer oat_<token>` | Minted via the authorization-code + PKCE flow below |

REST `/v1/*` endpoints continue to use `tt_` API keys and session JWTs only.
OAuth 2.1 is hosted-only; in self-hosted mode, OAuth endpoints return `503`
while metadata endpoints still serve static JSON.

## Discovery

| Endpoint | Standard |
|---|---|
| `GET /.well-known/oauth-protected-resource` (and `/mcp` variant) | RFC 9728 Protected Resource Metadata |
| `GET /.well-known/oauth-authorization-server` (and `/mcp` variant) | RFC 8414 Authorization Server Metadata |

MCP clients (Claude Code, Codex, Cursor, Antigravity, Hermes, fastmcp `OAuth()`)
discover these endpoints automatically — `claude mcp add tortoise https://api.premiselabs.co/mcp`
requires no manual `client_id`.

## Scopes

- **Client-facing default (`SCOPES_SUPPORTED`):** `["mcp"]` (advertised in
  Protected Resource Metadata).
- **Accepted scopes (`SCOPES_ACCEPTED`):** `["mcp", "offline_access"]`
  (accepted by Dynamic Client Registration, Authorization Server Metadata,
  `/oauth/authorize`, `/oauth/consent`, and `/oauth/token`).
- Any scope outside `["mcp", "offline_access"]` is rejected with
  `invalid_scope`.

## Authorization Flow

1. **Discovery & client identity:** The client discovers Protected Resource and
   Authorization Server metadata, then identifies itself via either **Client ID
   Metadata Documents (CIMD)** or **Dynamic Client Registration (`POST /register`,
   RFC 7591)** — no pre-issued `client_id` is needed.
2. **Authorization request (`GET /oauth/authorize`):** The client opens
   `/oauth/authorize` with `response_type=code`, `code_challenge` (PKCE, `S256`
   only), `redirect_uri`, and an optional RFC 8707 `resource`.
   - **Allowed `redirect_uri` schemes at registration:** `https`, `http`
     loopback URIs, or the allowlisted native URI scheme `cursor://` (RFC 8252
     §7.1). Fragments (`#`), raw backslashes, and C0/DEL control characters are
     rejected at both registration and authorization time.
   - **Redirect matching:** Loopback redirect URIs ignore the ephemeral port
     when matching the registered URI (RFC 8252 §7.3); scheme, host, path,
     query, and userinfo must match exactly (`localhost` and `127.0.0.1` are
     distinct hosts). Non-loopback URIs require exact-string matching.
   - **Canonical redirect target:** The browser is always redirected to a target
     rebuilt from the matched registered URI, taking only the port digits from
     the request for loopback clients.
3. **Sign-in & consent:** The consent page signs the user in and verifies the
   session JWT server-side via JWKS (`ES256`/`RS256`).
4. **Code issuance (`POST /oauth/consent`):** Binds a single-use, PKCE-bound
   authorization code to `(user, team)`.
5. **Token exchange (`POST /oauth/token`):** With
   `grant_type=authorization_code`, verifies the PKCE `code_verifier` and exact
   `redirect_uri`, then issues an `oat_` access token and a rotating `ort_`
   refresh token.

## Token-to-Organization Mapping

The target Organization is selected either by the client's RFC 8707 `resource`
indicator or by the user on the consent page when a client does not send a
specific organization resource:

| Resource | Organization |
|---|---|
| `https://api.premiselabs.co/mcp` (or omitted, or `https://api.premiselabs.co`) | The user's sole active Organization; if the user belongs to multiple active Organizations, the consent page presents an Organization chooser; if 0 active Organizations, returns an error |
| `https://api.premiselabs.co/mcp/organizations/{org_id}` | That specific Organization (requires active, non-suspended membership) |

Suspended Organizations are excluded from the consent chooser and rejected at
preview, consent, token exchange, and MCP request time (`403 SUSPENDED`).
Undeclared resource values are rejected per RFC 8707 §2.

## Token Lifecycle, Refresh, and Revocation

- **Hash-only storage:** Access tokens, refresh tokens, and authorization codes
  are stored hashed in the control plane — plaintext credentials are never
  retained or re-issued.
- **Rotating refresh tokens:** Each `refresh_token` grant revokes the presented
  token and mints a fresh `(oat_, ort_)` pair for that `(user, team)`.
- **Suspension and membership changes:** Suspending an Organization revokes the
  user's entire refresh token family for that Organization and rejects its
  access tokens at the MCP boundary. A lapsed membership revokes the presented
  refresh token.
- **Explicit revocation:** Clients can revoke tokens via `POST /oauth/revoke`
  (RFC 7009).
- **Single-use authorization codes:** Code redemption tracks durable state
  (`unclaimed` → `claimed` → `minted` | `burned`). Claiming a code and inserting
  its token pair run in a single transaction, and delivery is gated on settling
  `minted`. A retry of an already-claimed or minted code is answered terminally
  with `invalid_grant` (never minting a second live token family), and any
  unsettled claim older than the grace window (`TORTOISE_OAUTH_REDEMPTION_GRACE_S`,
  default `60` s) is lazily reconciled and burned.
- **Retention sweep:** Expired codes and tokens are automatically pruned after
  their retention grace window.
- **Verified org discovery (`#17318`):** `/oauth/token` responses include the
  verified `org_id` and `org_name`. `GET /oauth/whoami` accepts an `oat_` Bearer
  token and returns `{org_id, org_name, scopes, expires_at, token_kind}` without
  echoing the token or any secret field. `oat_` remains MCP-only and is still
  refused on REST `/v1/*` (ADR-010).
- **CLI and project routing (`#17318`):** `tortoise login` uses RFC 8252 loopback
  PKCE + DCR and stores tokens via the local OAuth store; `tortoise logout`
  revokes both access and refresh tokens via `/oauth/revoke`; `tortoise whoami`
  reports the verified org, endpoint, credential source and active
  `.tortoise.json` routing/trust state; `tortoise trust` records the explicit
  checkout→org binding required before a `.tortoise.json` org switch or an
  org's `credential_command` is honoured.

### Token and Retention Configuration

| Environment variable | Default | Purpose |
|---|---|---|
| `TORTOISE_OAUTH_ACCESS_TTL` | `3600` s (1 h) | Access token lifetime |
| `TORTOISE_OAUTH_REFRESH_TTL` | `2592000` s (30 d) | Refresh token lifetime |
| `TORTOISE_OAUTH_CODE_TTL` | `600` s (10 m) | Authorization code lifetime |
| `TORTOISE_OAUTH_ACCESS_RETENTION_S` | `86400` s | Post-expiry retention grace for access token rows |
| `TORTOISE_OAUTH_REFRESH_RETENTION_S` | `86400` s | Post-expiry retention grace for refresh token rows |
| `TORTOISE_OAUTH_CODE_RETENTION_S` | `86400` s | Post-expiry retention grace for code rows |
| `TORTOISE_OAUTH_REDEMPTION_GRACE_S` | `60` s | Grace window before lazy reconciliation of an unsettled code claim |

## Client Identity: CIMD and SSRF Posture

The authorization server advertises **Client ID Metadata Documents (CIMD)**
(`draft-ietf-oauth-client-id-metadata-document-00`) alongside public client
authentication:

```json
{
  "client_id_metadata_document_supported": true,
  "token_endpoint_auth_methods_supported": ["none", "client_secret_post"]
}
```

With CIMD, `client_id` is an HTTPS URL that the authorization server fetches on
demand and deduplicates into a single client record per distinct URL. Because
this fetch occurs before user authentication, `tortoise/cimd.py` enforces seven
SSRF and abuse controls:

| # | Control | Behaviour |
|---|---|---|
| 1 | URL validation | HTTPS only, absolute URL with path, no userinfo, no fragment, no `.`/`..` path segments (literal or percent-encoded), length and control-character caps |
| 2 | DNS-rebinding-safe host validation | Resolves host, rejects the entire resolution if any address is non-public (private, loopback, link-local, CGNAT, multicast, reserved, unspecified, NAT64), and connects the TCP socket directly to the vetted IP while preserving TLS SNI and `Host` header; proxies and unix sockets are disabled |
| 3 | Redirects | Never followed; any `3xx` response fails closed |
| 4 | Size and timeout | 64 KiB body cap, 3 s per-read/connect timeout |
| 5 | Cache | Successful documents only: 300 s TTL, LRU cap 128; errors and invalid documents are never cached |
| 6 | Rate limits | Per-host 60/hr, aggregate 600/hr, live-store cap 256 |
| 7 | Occupancy bounds | Process-wide in-flight cap (4), 6 s per-fetch deadline across socket phases, and a 120 s / 3600 s wall-clock budget reserved at admission; fetches run on a dedicated offload pool off the main event loop |

Additional document validation rules:

- **Self-referential:** The document's `client_id` must match the fetched URL.
- **Public client auth:** `token_endpoint_auth_method` must be `none` (or a
  key-based method whose own `token_endpoint_auth_methods_supported` includes
  `none`). Shared-secret methods (`client_secret_post`, `client_secret_basic`)
  are rejected unconditionally.
- **Same-origin redirects:** Non-loopback `redirect_uris` must share the origin
  of the `client_id` URL (loopback redirect URIs are exempt for native apps).
- **Anti-phishing display:** The consent screen displays the ASCII/punycode
  `client_id` host (never an unverified self-asserted `client_name`).

### CIMD and Attestation Configuration

| Environment variable | Default | Notes |
|---|---|---|
| `TORTOISE_OAUTH_CIMD` | `1` | Set to `0`/`false`/`no`/`off` to disable CIMD metadata and fetching without a redeploy (empty value means unset/default) |
| `TORTOISE_OAUTH_CIMD_SAME_ORIGIN` | `1` | Set to `0` to relax the same-origin requirement for non-loopback `redirect_uris` |
| `TORTOISE_OAUTH_ATTESTED_CLIENTS` | `{}` | JSON map `{"<client_id>": "<display name>"}` of verified client display names for the consent screen; clients outside this map render as *"An unverified app (`<client_id>`)"* |

## Dynamic Client Registration (DCR) Rate Limits

`POST /register` (RFC 7591) is protected by per-client and aggregate sliding
3600-second rate limits (in addition to the general 100 req/min API rate limit):

| Dimension | Default | Environment variable |
|---|---|---|
| Per client IP (per `/64` for IPv6) | 20/hr | `TORTOISE_OAUTH_DCR_PER_HOUR` |
| Anonymous global aggregate | 600/hr | `TORTOISE_OAUTH_DCR_ANON_AGGREGATE_PER_HOUR` |
| Trusted-CIDR aggregate (per trusted network) | 1200/hr | `TORTOISE_OAUTH_DCR_TRUSTED_PER_HOUR` |
| Live-bucket store cap | 256 | `TORTOISE_OAUTH_DCR_STORE_CAP` |
| IPv6 key prefix | `/64` | `TORTOISE_OAUTH_DCR_IPV6_PREFIX` |
| Trusted CIDRs (comma-separated) | `160.79.104.0/21` | `TORTOISE_OAUTH_DCR_TRUSTED_CIDRS` |

- Requests from trusted CIDRs (defaulting to Anthropic's published MCP egress
  range) are charged against their per-CIDR aggregate only, never against the
  anonymous aggregate. Set `TORTOISE_OAUTH_DCR_TRUSTED_CIDRS=` (empty) to
  disable the trusted-CIDR exemption.
- When the 256-bucket store is full of active keys, new anonymous keys share an
  overflow bucket (20/hr) and the anonymous aggregate.
- Rate-limit and CIMD fetch stores are in-process (effective limits scale with
  running instances and reset on restart).
