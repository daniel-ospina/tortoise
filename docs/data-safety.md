---
title: "Data Safety — Encryption in Transit and at Rest"
type: operations
domain: platform
doc_status: live
created: 2026-08-13
ownedBy: epistemic-team
---

# Data Safety — Encryption in Transit and at Rest

> **Retention and deletion windows:** See [`docs/retention-and-deletion.md`](retention-and-deletion.md) for data retention, grace periods, and deletion guarantees. This page covers encryption only.

## In transit — TLS across all hosted connections

| Surface | Protection |
|---|---|
| Hosted API & MCP (`https://api.premiselabs.co`, `/mcp`) | TLS 1.2 and TLS 1.3 terminated at the Fly.io edge |
| Production graph database (FalkorDB Cloud) | Encrypted over `rediss://` (TLS) |
| Control-plane database (Supabase Postgres — registry, audit, auth) | TLS-only (`sslmode=require`) |
| Local self-hosted development | Loopback Docker sidecar (`127.0.0.1:6379`) authenticated with a generated password (`--requirepass`) |

## At rest — encrypted secrets and provider disk encryption

| Data | Protection |
|---|---|
| OAuth tokens (GitHub and other connected providers) | Symmetric **Fernet** encryption (AES-128-CBC + HMAC-SHA256) with a server-managed key (`TORTOISE_ENCRYPTION_KEY`); fails closed if the key is missing; encrypted columns are revoked from public/authenticated database roles |
| API keys | Never stored in plaintext or reversible form—hashed with PBKDF2-HMAC-SHA256 (per-key 32-byte random salt, 100,000 iterations, server-side pepper) plus a separate peppered SHA-256 lookup digest; plaintext is shown once at creation |
| Graph content (Points, entities, edges) | Encrypted at the **infrastructure level** (managed cloud storage encryption on FalkorDB Cloud and LUKS block-device encryption on Fly.io volumes). Tortoise does **not** perform application-level or client-side encryption of graph content |
| Control-plane audit events | Stored in TLS-protected Postgres (`audit_events`) with local JSONL fallback and automatic replay on recovery |
| Dashboard account passwords | Managed by Supabase Auth with salted password hashing (the Tortoise runtime itself authenticates only via API keys and OAuth tokens) |

## Summary

1. **In transit:** All traffic to, from, and inside Tortoise Cloud is encrypted with TLS (edge API/MCP, database connections, and Postgres).
2. **Secrets at rest:** OAuth tokens are Fernet-encrypted and API keys are stored only as salted, peppered hashes.
3. **Graph content at rest:** Protected by provider-managed disk encryption (LUKS / managed storage), not client-side or application-level encryption. If your workload requires keeping raw documents strictly on your own infrastructure, run Tortoise self-hosted or store raw documents locally while indexing structured claims in the graph.
