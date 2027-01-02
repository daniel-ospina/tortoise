---
title: "Provision a graph per end-user (hosted API)"
type: how-to
domain: platform
doc_status: live
created: 2026-11-13
ownedBy: epistemic-team
aboutSubjects: Tortoise hosted credential model
aboutObjects: hosted-api, graph-provisioning, api-keys
---

# Provision a graph per end-user (hosted API)

When building an application where each end-user needs private agent memory, you can use one account-level API key on your backend to create **one isolated memory graph per end-user** and receive a **single-graph API key (`tk_...`)** in the same request.

> **Terminology:** Your **organisation account** owns billing, plan limits, and one or more **memory graphs**. An **account-level key (`tt_...`)** authenticates to your account; a **graph-scoped key (`tk_...`)** authenticates to a single graph only. The mid-tier plan is called **Builder** in the Dashboard and `pro` in API responses.

## Overview

```text
account-level key  ──►  POST https://api.premiselabs.co/v1/organizations/{org_id}/graphs
                          └─► 201 { graph: {...}, key: {...}, key_plaintext, revealed_once }
                                │
                                └─► pass `key_plaintext` to the end-user's runtime
                                      reaches THAT graph only; cannot provision or delete
```

Creating the graph and minting its scoped key happen atomically in one request—if key minting fails, the graph is rolled back so you never end up with a keyless graph.

## 1. Check plan limits and credentials

### Plan limits

Custom graph provisioning is available on **`solo`**, **Builder (`pro`)**, and **`team`** plans:

| Plan tier | Custom graphs | `max_api_keys` |
|---|---|---|
| `free` / `anon` | Not available (`402`, header `X-Upgrade-CTA: solo`) | 2 / 1 |
| `solo` | 1 (in addition to the default graph) | 5 |
| `pro` (Builder) | Unlimited (`max_graphs: null`) | Unlimited |
| `team` | Unlimited (`max_graphs: null`) | Unlimited |

Inspect your account ID (`org_id`) and live limits with your account-level key:

```bash
curl -s https://api.premiselabs.co/v1/team \
  -H "Authorization: Bearer $TORTOISE_API_KEY"
# → {"org_id": "...", "tier": "solo", "max_graphs": 2, "max_api_keys": 5, ...}
```

> **Watch `max_api_keys`:** Every provisioned graph consumes one key from your account's `max_api_keys` allowance. If you hit the key cap, the request returns `409` and rolls back the graph creation. Delete unused graphs (Step 5) or upgrade your plan to expand capacity.

### Required credential scope

Provisioning requires an account-level key holding the **`graphs:create`** scope:

- Your account's full-access signup key (`tt_...`), or
- An owner/admin API key created via `POST /v1/team/keys` with `graphs:create` (and optionally `graphs:delete` for cleanup).

## 2. Provision a graph and its key

```bash
curl -s -X POST "https://api.premiselabs.co/v1/organizations/$ORG_ID/graphs" \
  -H "Authorization: Bearer $TORTOISE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"name": "enduser-42", "scopes": ["graphs:read", "graphs:write"]}'
```

- `name` — required, unique among your account's active graphs (`409` if already in use).
- `scopes` — optional scopes for the minted key. Only data-plane scopes (`graphs:read`, `graphs:write`) are allowed; any management scopes are stripped, and omitting `scopes` defaults to `["graphs:read"]`.

Response (`201 Created`):

```json
{
  "graph": {
    "id": "g_...",
    "name": "enduser-42",
    "kind": "custom",
    "namespace": "org_<org>_g_...",
    "status": "active",
    "created_at": "..."
  },
  "key": {
    "id": "...",
    "graph_id": "g_...",
    "scopes": ["graphs:read", "graphs:write"],
    "created_at": "..."
  },
  "key_plaintext": "tk_...",
  "revealed_once": true
}
```

Store both **`key_plaintext`** (shown once and never retrievable again) and **`graph.id`** in your application database or secret store.

If you need to look up a graph ID later from your backend:

- **`GET /v1/team/keys`** returns every key's `graph_id`, `scopes`, and status (requires your full-access key or a key with `keys:manage`).
- The MCP tool **`tortoise_read_tool(name="graph_overview", arguments={"section": "graph_metadata"})`** lists the display names, IDs, and namespaces of graphs your credential can access. Pass `{"section": "graphs"}` instead for namespaces alone.

> **Use `POST /v1/organizations/{org_id}/graphs`, not `POST /v1/graphs`.** `POST /v1/graphs` is for Dashboard browser sessions; calling it with an API key returns `403 PROVISION_VIA_ORG_ENDPOINT`.

## 3. Connect the end-user's runtime

Hand the minted `tk_...` key to your end-user's agent or service:

```bash
curl -s https://api.premiselabs.co/v1/points \
  -H "Authorization: Bearer tk_..."
```

A minted `tk_...` key:

- Reads and writes **only** its bound graph (never other graphs or your default graph).
- Carries only `graphs:read` / `graphs:write`.
- Cannot access account or team endpoints (`GET /v1/team` returns `403 GRAPH_SCOPED_TEAM_SURFACE`).

## 4. Security guarantee: one-level-deep keys

A key minted by provisioning **can never provision additional graphs, delete graphs, or manage keys**. This is enforced at key creation, in the database schema, and at the provisioning endpoint (`403 PROVISION_REQUIRES_ORG_KEY`).

If an end-user's runtime is compromised, the blast radius is strictly isolated to that single graph. Always keep your account-level key on your backend server and only distribute minted `tk_...` keys to end-user runtimes.

## 5. Delete a graph when an end-user leaves

```bash
curl -s -X DELETE "https://api.premiselabs.co/v1/graphs/$GRAPH_ID?org_id=$ORG_ID" \
  -H "Authorization: Bearer $TORTOISE_API_KEY"
```

Deleting a graph requires an account-level key with `graphs:delete`. Deletion immediately revokes every key bound to that graph, frees the graph name and quota slot, and starts the **7-day soft-delete grace window** (see [`docs/retention-and-deletion.md`](../retention-and-deletion.md)):

- During the grace window, an account owner or admin can restore the graph from the Dashboard (`POST /v1/graphs/trash/{graph_id}/restore?org_id={org_id}` requires a browser session). Restored graphs have no active keys—mint a fresh key before reconnecting.
- Once the grace window expires (see [`docs/retention-and-deletion.md`](../retention-and-deletion.md)), graph data and backups are permanently purged.

## 6. Error reference

Credential-scope errors on the provisioning endpoints return HTTP `403` with `{"detail": {"error_code": "...", "message": "..."}}`. The `402` plan refusal returns a structured `detail` object (`code`, `message`, `feature`, `current_tier`, and `billing_url` on a confirmed Free plan), plus headers where noted; the `409` graph-quota and API-key refusals below return a string `detail`.

| Error / status | Cause | Remedy |
|---|---|---|
| `403 PROVISION_VIA_ORG_ENDPOINT` | Called `POST /v1/graphs` with an API key | Call `POST /v1/organizations/{org_id}/graphs` |
| `403 PROVISION_REQUIRES_ORG_KEY` | Called provisioning with a graph-scoped `tk_` key | Provision from your backend using an account-level key |
| `403 PROVISION_SCOPE_REQUIRED` | Account key lacks `graphs:create` | Use a full-access key or mint one with `graphs:create` |
| `403 GRAPH_LISTING_VIA_SESSION` | Called `GET /v1/graphs` with an API key | Save `graph.id` from the `201` response, read `GET /v1/team/keys`, or call MCP `tortoise_read_tool(name="graph_overview", arguments={"section": "graph_metadata"})` |
| `403 GRAPH_SCOPED_TEAM_SURFACE` | Graph-scoped key called a team/account route | Expected isolation boundary; call graph data routes instead |
| `402` + `X-Upgrade-CTA: solo` | Account is on `free` / `anon` | Solo includes a second graph. On Free (not `anon`), open `detail.billing_url` to upgrade or see other plans. |
| `409` + `X-Graph-Quota` | Custom graph quota reached | Upgrade plan or delete an unused graph |
| `409` (`API key limit reached`) | Account `max_api_keys` limit reached | Delete an unused graph (frees its key) or upgrade plan |

## Scope of this model

This pattern provisions **one isolated graph and one graph-scoped key per end-user inside your organisation account**—end-users do not have their own Tortoise accounts, billing, or team memberships.

## See also

- [`docs/authorization-architecture.md`](../authorization-architecture.md) — Tenancy boundaries and scope enforcement
- [`docs/registry-graph-schema.md`](../registry-graph-schema.md) — `Graph`, `APIKey`, and quota schema
- [`docs/retention-and-deletion.md`](../retention-and-deletion.md) — Soft-delete and purge windows
